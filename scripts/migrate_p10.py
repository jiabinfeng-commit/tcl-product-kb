"""P10 迁移：给 ``conv_session`` 加 Agent 线程列。

只做一件事，且只做加列：

    ALTER TABLE conv_session ADD COLUMN agent_thread_id TEXT

为什么需要这一列
----------------
M2 之后 LangGraph 的 checkpointer 是会话状态的**唯一真相**，``conv_*`` 表
只是它的只读投影（docs/31 §11）。投影要能找回自己被派生的那个线程，
就必须在 ``conv_session`` 上留一个连接键。其它字段（summary、
pending_action、step_count、domain）复用已有的 ``state`` JSONB，
不为几个小字段再加列。

幂等性
------
``ADD COLUMN IF NOT EXISTS`` + ``CREATE INDEX IF NOT EXISTS``，
重复执行不会报错、不会丢数据，这是本项目所有迁移脚本的共同要求。

用法：
    PYTHONPATH=src python3 scripts/migrate_p10.py
    PYTHONPATH=src python3 scripts/migrate_p10.py --dry-run
"""

from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

# 列名 - 类型 - 用途，集中在这里，方便维护时一眼看清迁移面。
COLUMN = "agent_thread_id"
COLUMN_DDL = f"ALTER TABLE conv_session ADD COLUMN IF NOT EXISTS {COLUMN} TEXT"
# 部分唯一索引：允许历史行为 NULL（未走 Agent 的会话），但线程不许重复绑定。
INDEX_DDL = (
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_conv_session_agent_thread "
    f"ON conv_session({COLUMN}) WHERE {COLUMN} IS NOT NULL"
)
# 列注释写进 PostgreSQL 元数据，排查线上问题时不用翻代码。
COMMENT_DDL = (
    f"COMMENT ON COLUMN conv_session.{COLUMN} IS "
    "'P10：LangGraph checkpointer 的 thread_id；conv_* 是它的只读投影'"
)


def column_exists(cur, table: str, column: str) -> bool:
    """检查列是否已经存在（dry-run 与结果确认都用它）。"""
    cur.execute(
        """
        SELECT 1 FROM information_schema.columns
         WHERE table_schema = 'public' AND table_name = %s AND column_name = %s
        """,
        (table, column),
    )
    return cur.fetchone() is not None


def migrate(dry_run: bool = False) -> dict:
    """执行迁移，返回 {column_before, column_after, statements}。

    dry_run=True 时只查当前状态、不执行 DDL，用于上线前确认影响面。
    """
    from tclkb.storage import pg

    statements = [COLUMN_DDL, INDEX_DDL, COMMENT_DDL]
    with pg.connect() as conn, conn.cursor() as cur:
        before = column_exists(cur, "conv_session", COLUMN)
        if dry_run:
            return {"column_before": before, "column_after": before,
                    "statements": statements, "dry_run": True}
        for sql in statements:
            cur.execute(sql)
        after = column_exists(cur, "conv_session", COLUMN)
    return {"column_before": before, "column_after": after,
            "statements": statements, "dry_run": False}


def main() -> int:
    """命令行入口：打印结果并给出可读的下一步提示。"""
    dry_run = "--dry-run" in sys.argv[1:]
    try:
        result = migrate(dry_run=dry_run)
    except Exception as exc:  # noqa: BLE001 - 迁移失败要给出可操作的提示
        print(f"迁移失败：{type(exc).__name__}: {exc}")
        print("检查：PostgreSQL 是否启动、config/settings.yaml 连接信息是否正确、"
              "环境变量里的数据库密码是否已加载。")
        return 1

    print(f"conv_session.{COLUMN}：迁移前 {'存在' if result['column_before'] else '不存在'}"
          f" → 迁移后 {'存在' if result['column_after'] else '不存在'}")
    if result["dry_run"]:
        print("（dry-run，未执行任何 DDL）")
        return 0
    print("已执行：")
    for sql in result["statements"]:
        print(f"  · {sql}")
    if not result["column_after"]:
        print("⚠️ 列仍不存在，迁移没有生效，请检查上面的报错。")
        return 1
    print("下一步：M2 接入 PostgresSaver 后，会话线程号写入这一列。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
