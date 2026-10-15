#!/usr/bin/env python3
"""
Step 3 · 初始化数据库（打通存储层）。

跑法：
    /Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3 scripts/step3_init_db.py
    ... scripts/step3_init_db.py --drop      # 危险：先清库再建（仅本地开发）

做四件事：
    ① 连通性检查
    ② 建表（DDL，幂等）
    ③ 同步配置（YAML → categories / parameters）
    ④ 体检报告

依赖：psycopg（装在隔离 venv 里，见 docs/02 E1）
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from tclkb.storage import pg  # noqa: E402

LINE = "=" * 74


def section(t: str) -> None:
    print(f"\n{LINE}\n{t}\n{LINE}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--drop", action="store_true",
                    help="⚠️ 先 DROP SCHEMA public CASCADE 再重建（仅本地开发用）")
    args = ap.parse_args()

    print(f"\n{'#' * 74}\n#  Step 3 · 初始化数据库\n{'#' * 74}")

    # ---------- ① 环境变量 ----------
    section("① 凭据加载")
    n = pg.load_env()
    info = pg.pg_info()
    print(f"    从 .env 载入 {n} 个变量")
    print(f"    目标：{info.safe()}")

    # ---------- ② 连通性 ----------
    section("② 连通性检查")
    try:
        h = pg.health()
    except Exception as e:  # noqa: BLE001
        print(f"    ❌ 连接失败：{type(e).__name__}: {e}")
        print("\n排查提示：")
        print("  · 容器是否在跑：docker ps | grep rag-postgres")
        print("  · .env 里 TCLKB_PG_PASSWORD 是否正确")
        print("  · 本机容器连外网时密码认证是必需的（见 docs/02 E3）")
        return 1
    print(f"    ✅ {h['database']} / {h['user']}")
    print(f"    {h['version']}")
    print(f"    现有表：{h['tables'] or '(空)'}")

    # ---------- ③ 可选：清库 ----------
    if args.drop:
        section("③ 清库（--drop）")
        with pg.connect() as conn, conn.cursor() as cur:
            cur.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        print("    ⚠️ 已清空 public schema")
    else:
        print("\n（未加 --drop，将走幂等建表）")

    # ---------- ④ 建表 ----------
    section("④ 建表（DDL，幂等）")
    try:
        created = pg.apply_ddl()
    except Exception as e:  # noqa: BLE001
        print(f"    ❌ {type(e).__name__}: {e}")
        return 1
    print(f"    共 {len(created)} 个对象")

    # ---------- ⑤ 同步配置 ----------
    section("⑤ 同步配置（YAML → DB）")
    try:
        stats = pg.sync_config()
    except Exception as e:  # noqa: BLE001
        print(f"    ❌ {type(e).__name__}: {e}")
        return 1

    # ---------- ⑥ 刷新物化视图 ----------
    # EAV 写入 + 宽表查询的架构下，只写不刷 = 宽表永远是旧数据
    section("⑥ 刷新物化视图")
    try:
        pg.refresh_materialized_views()
    except Exception as e:  # noqa: BLE001
        print(f"    ❌ {type(e).__name__}: {e}")
        return 1

    # ---------- ⑦ 体检 ----------
    section("⑦ 体检报告")
    h = pg.health()
    print(f"{'表':<26}{'行数':>8}")
    print("-" * 36)
    for t in h["tables"]:
        print(f"{t:<26}{h['row_counts'][t]:>8}")
    print("-" * 36)
    print(f"{'合计表数':<26}{len(h['tables']):>8}")

    # 抽查同步结果
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT c.name, count(p.id) AS n
              FROM categories c LEFT JOIN parameters p ON p.category_id = c.id
             GROUP BY c.id, c.name ORDER BY c.sort_order
        """)
        rows = cur.fetchall()
    print(f"\n品类 × 参数定义：")
    for name, cnt in rows:
        print(f"    {name:<12}{cnt:>4} 个参数")

    # 物化视图
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT matviewname FROM pg_matviews WHERE schemaname='public'")
        mvs = [r[0] for r in cur.fetchall()]
    print(f"\n物化视图：{mvs or '(无)'}")

    # ---------- ⑧ 冒烟测试（写进去 → 查出来） ----------
    section("⑧ 冒烟测试：写进去 → 查出来")
    # 为什么建表成功还要跑这个？因为"表存在"和"能用"是两件事。
    # 这一步真的走一遍「型号 + 参数 → SQL → 答案 + 出处」，
    # 顺便验证溯源字段能不能还原。
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("""
            INSERT INTO products (category_id, model, model_normalized, series, status)
            VALUES ('tv','__SMOKE__','__SMOKE__','SMOKE','on_sale')
            ON CONFLICT (category_id, model_normalized) DO UPDATE SET model=EXCLUDED.model
            RETURNING id
        """)
        pid = cur.fetchone()[0]

        for k, v, num in [("hdmi_version", "HDMI 2.1", None),
                          ("refresh_rate", "144", 144.0),
                          ("resolution", "4K", None)]:
            cur.execute("""
                INSERT INTO product_parameters
                    (product_id, category_id, parameter_key, value_raw, value_num,
                     value_text, source_page, source_excerpt, value_source, confidence)
                VALUES (%s,'tv',%s,%s,%s,%s,23,%s,'table',0.95)
                ON CONFLICT (product_id, parameter_key) DO UPDATE SET value_raw=EXCLUDED.value_raw
            """, (pid, k, v, num, v, f"{k}：{v}"))

    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT pp.value_text, pp.source_page, pp.confidence
              FROM products p JOIN product_parameters pp ON pp.product_id = p.id
             WHERE p.model_normalized='__SMOKE__' AND pp.parameter_key='hdmi_version'
        """)
        row = cur.fetchone()
        if row:
            v, page, conf = row
            verdict = "✅ 支持" if v == "HDMI 2.1" else f"❌ 实际是 {v}"
            print(f"    问「支持 HDMI 2.1 吗」→ {verdict}")
            print(f"      依据 value={v}  source_page={page}  confidence={conf}")
        else:
            print("    ❌ 查不到刚写入的参数")

        # 关键：查不到 ≠ 否
        cur.execute("""
            SELECT count(*) FROM product_parameters pp
              JOIN products p ON p.id=pp.product_id
             WHERE p.model_normalized='__SMOKE__' AND pp.parameter_key='vrr'
        """)
        n_miss = cur.fetchone()[0]
        print(f"    问「支持 VRR 吗」→ 命中 {n_miss} 条")
        print(f"      正确回答：「参数表里没有 VRR 字段」，⚠️ 不能说「不支持」")

        cur.execute("DELETE FROM products WHERE model_normalized='__SMOKE__'")
    print("    （测试数据已清理）")

    section("结论")
    ok = (
        len(h["tables"]) >= 8
        and h["row_counts"].get("categories", 0) >= 6
        and h["row_counts"].get("parameters", 0) >= 50
    )
    if ok:
        print("✅ 存储层已打通。")
        print("   下一步：把语料里的产品/参数写进库（等表格抽取做完）")
    else:
        print("⚠️ 部分对象缺失，检查上面的输出")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
