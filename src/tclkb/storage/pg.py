"""
PostgreSQL 存储层。

核心设计：单向同步
----------------
    配置（YAML）是「源」  ──►  数据库是「副本」
              ↑ 同步方向永远只有这一个方向

为什么不双向？因为一旦允许"数据库里也能改参数定义"，
就会出现两个真相源，最后没人知道哪个是对的。
**配置改了 → 重跑同步 → 数据库跟着变**，这个链路是单向且可重复的。

三件事
------
1. `connect()`       连接（密码从环境变量读，不落配置文件）
2. `apply_ddl()`     建表（幂等，可重复执行）
3. `sync_config()`   把 YAML 里的品类/参数定义同步进 DB

幂等性
------
三个操作都必须可重复执行：
  · DDL 用 `CREATE ... IF NOT EXISTS`
  · 同步用 `INSERT ... ON CONFLICT DO UPDATE`（UPSERT）
因为"重跑一次"是最常见的操作，不幂等就要手工清库。
"""

from __future__ import annotations

import os
import re
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DDL_PATH = PROJECT_ROOT / "src" / "tclkb" / "storage" / "ddl.sql"


# ============================================================
# 环境变量（本地凭据）
# ============================================================

def load_env(path: Path | None = None, override: bool = False) -> int:
    """从 .env 读环境变量到 os.environ。

    为什么自己写而不装 python-dotenv？
    因为格式就是这么简单（KEY=VALUE），自己写 15 行省一个依赖。
    生产环境应该用真正的 secrets 管理（Vault / K8s Secret），不是 .env。
    """
    p = path or (PROJECT_ROOT / ".env")
    if not p.exists():
        return 0
    n = 0
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if override or k not in os.environ:
            os.environ[k] = v
            n += 1
    return n


# ============================================================
# 连接
# ============================================================

@dataclass(slots=True)
class PgInfo:
    host: str
    port: int
    database: str
    user: str

    def dsn(self, password: str) -> str:
        from urllib.parse import quote_plus
        return (f"postgresql://{self.user}:{quote_plus(password)}"
                f"@{self.host}:{self.port}/{self.database}")

    def safe(self) -> str:
        return f"{self.user}@{self.host}:{self.port}/{self.database}"


def pg_info(settings: dict | None = None) -> PgInfo:
    """从 settings.yaml 拿连接信息。"""
    if settings is None:
        from ..config.loader import load_settings
        settings = load_settings().model_dump()
    pg = (settings.get("storage") or {}).get("postgres") or {}
    return PgInfo(
        host=pg.get("host", "127.0.0.1"),
        port=int(pg.get("port", 5432)),
        database=pg.get("database", "tcl_product"),
        user=pg.get("user", "rag"),
    )


def _password(settings: dict | None = None) -> str:
    """密码从环境变量读 —— 绝不写进配置文件。"""
    if settings is None:
        from ..config.loader import load_settings
        settings = load_settings().model_dump()
    pg = (settings.get("storage") or {}).get("postgres") or {}
    env_key = pg.get("password_env") or "TCLKB_PG_PASSWORD"
    pw = os.environ.get(env_key, "")
    if not pw:
        load_env()
        pw = os.environ.get(env_key, "")
    if not pw:
        raise RuntimeError(
            f"环境变量 {env_key} 未设置。\n"
            f"本地开发：在项目根目录建 .env 写 {env_key}=<密码>（.env 已 gitignore）"
        )
    return pw


@contextmanager
def connect(settings: dict | None = None, autocommit: bool = False) -> Iterator[Any]:
    """连接上下文管理器。

    用法：
        with connect() as conn:
            with conn.cursor() as cur:
                cur.execute(...)
    """
    import psycopg

    info = pg_info(settings)
    conn = psycopg.connect(info.dsn(_password(settings)), autocommit=autocommit)
    try:
        yield conn
        if not autocommit:
            conn.commit()
    except Exception:
        if not autocommit:
            conn.rollback()
        raise
    finally:
        conn.close()


# ============================================================
# 建表
# ============================================================

def apply_ddl(ddl_path: Path | None = None, verbose: bool = True) -> list[str]:
    """执行 DDL（幂等）。返回创建/检查过的对象名列表。

    ⚠️ DDL 里用到了 pg_trgm 的 gin_trgm_ops 索引，
       必须先建扩展 —— 扩展必须在**数据库**里建，不是全局。
    """
    import psycopg

    path = ddl_path or DDL_PATH
    if not path.exists():
        raise FileNotFoundError(f"找不到 DDL: {path}")
    sql = path.read_text(encoding="utf-8")

    created: list[str] = []
    with connect() as conn:
        with conn.cursor() as cur:
            # 扩展：需要超级用户。rag 是容器默认用户，够权限。
            cur.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm;")
            created.append("extension:pg_trgm")

            # 整份 DDL 一次执行（psycopg3 支持多语句）
            try:
                cur.execute(sql)
            except psycopg.Error as e:
                # 语句出错时给出定位信息，不要只抛一个 "syntax error"
                raise RuntimeError(
                    f"DDL 执行失败：{e}\n"
                    f"提示：检查 {path.name} 里报错语句之前的部分是否已成功"
                ) from e

    # 统计
    with connect() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT table_name FROM information_schema.tables
             WHERE table_schema='public' AND table_type='BASE TABLE'
             ORDER BY 1
        """)
        created += [r[0] for r in cur.fetchall()]
        cur.execute("""
            SELECT matviewname FROM pg_matviews WHERE schemaname='public' ORDER BY 1
        """)
        created += [f"mv:{r[0]}" for r in cur.fetchall()]

    if verbose:
        for name in created:
            print(f"    ✓ {name}")
    return created


# ============================================================
# 配置同步（YAML → DB）
# ============================================================

def sync_config(verbose: bool = True) -> dict[str, int]:
    """把 config/categories/*.yaml 同步进 categories / parameters 表。

    幂等：用 UPSERT。重复跑只会更新，不会重复插入。
    """
    import json as _json

    from ..config.loader import get_registry

    reg = get_registry()
    n_cat = n_par = 0

    with connect() as conn, conn.cursor() as cur:
        for order, cat in enumerate(reg.all()):
            cur.execute("""
                INSERT INTO categories (id, name, display_name, compare_group, sort_order, synced_at)
                VALUES (%s, %s, %s, %s, %s, now())
                ON CONFLICT (id) DO UPDATE SET
                    name = EXCLUDED.name,
                    display_name = EXCLUDED.display_name,
                    compare_group = EXCLUDED.compare_group,
                    sort_order = EXCLUDED.sort_order,
                    synced_at = now()
            """, (cat.id, cat.name, cat.display_name or cat.name,
                  cat.compare_group or None, order))
            n_cat += 1

            for p in cat.parameters:
                cur.execute("""
                    INSERT INTO parameters
                        (category_id, key, name, value_type, unit, normalized_unit,
                         aliases, allowed_values, is_required, comparable)
                    VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s,%s)
                    ON CONFLICT (category_id, key) DO UPDATE SET
                        name = EXCLUDED.name,
                        value_type = EXCLUDED.value_type,
                        unit = EXCLUDED.unit,
                        normalized_unit = EXCLUDED.normalized_unit,
                        aliases = EXCLUDED.aliases,
                        allowed_values = EXCLUDED.allowed_values,
                        is_required = EXCLUDED.is_required,
                        comparable = EXCLUDED.comparable
                """, (cat.id, p.key, p.name, p.value_type.value,
                      p.unit or None, p.normalized_unit or None,
                      _json.dumps(p.aliases, ensure_ascii=False),
                      _json.dumps(p.allowed_values, ensure_ascii=False),
                      p.required, p.comparable))
                n_par += 1

    if verbose:
        print(f"    品类 {n_cat} 个 / 参数定义 {n_par} 条 已同步")
    return {"categories": n_cat, "parameters": n_par}


# ============================================================
# 物化视图刷新
# ============================================================

def refresh_materialized_views(verbose: bool = True) -> list[str]:
    """刷新 public schema 下全部物化视图（EAV → 宽表）。

    为什么必须刷：写入走 EAV（灵活），查询走宽表（快）。
    只写不刷 = 宽表永远是旧数据 —— 而且**查得到、格式对、值是旧的**，
    这正是本项目最警惕的"隐蔽错误"类型（见 docs/10 §7.2 型号塌缩同款）。

    CONCURRENTLY 需要视图上有唯一索引（mv_tv_params 有 uq_mv_tv_params）。
    没有唯一索引的视图 CONCURRENTLY 会失败，回退普通 REFRESH
    （离线流水线场景，短暂锁表可接受）。
    """
    refreshed: list[str] = []
    failed: list[str] = []
    with connect() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT matviewname FROM pg_matviews WHERE schemaname='public' ORDER BY 1
        """)
        views = [r[0] for r in cur.fetchall()]
        for v in views:
            try:
                cur.execute(f'REFRESH MATERIALIZED VIEW CONCURRENTLY "{v}"')
                refreshed.append(v)
            except Exception:  # noqa: BLE001
                # 事务内一条语句失败会进入 abort 状态，后续语句全部失败，
                # 必须先 rollback 再回退普通刷新
                conn.rollback()
                try:
                    cur.execute(f'REFRESH MATERIALIZED VIEW "{v}"')
                    refreshed.append(v)
                except Exception as e:  # noqa: BLE001
                    conn.rollback()
                    failed.append(f"{v}: {type(e).__name__}: {e}")

    if verbose:
        for v in refreshed:
            print(f"    ✓ 物化视图已刷新: {v}")
        for f in failed:
            print(f"    ❌ 刷新失败: {f}")
    return refreshed


# ============================================================
# 体检
# ============================================================

def health() -> dict[str, Any]:
    """连一次库，报告版本 + 各表行数。用于自检。"""
    out: dict[str, Any] = {}
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT current_database(), current_user, version()")
        db, user, ver = cur.fetchone()
        out["database"] = db
        out["user"] = user
        out["version"] = str(ver).split(",")[0]

        cur.execute("""
            SELECT table_name FROM information_schema.tables
             WHERE table_schema='public' AND table_type='BASE TABLE' ORDER BY 1
        """)
        tables = [r[0] for r in cur.fetchall()]
        out["tables"] = tables

        counts: dict[str, int] = {}
        for t in tables:
            # 表名来自 information_schema，不是用户输入，拼进 SQL 是安全的；
            # 但仍用标识符引用，避免保留字踩坑。
            cur.execute(f'SELECT count(*) FROM "{t}"')
            counts[t] = cur.fetchone()[0]
        out["row_counts"] = counts
    return out
