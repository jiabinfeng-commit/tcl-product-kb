#!/usr/bin/env python3
"""给商城表补齐 PostgreSQL 表注释与列注释（幂等）。

背景：
    P1/P5/P6/P7/P9 是分批加的表和列，`COMMENT ON` 只跟上了其中一部分，
    库里还有 12 张 `shop_*` 表存在「有表注释、部分列没注释」的情况。
    注释是排查问题的第一手资料（`\\d+ shop_order` 就能看懂每个字段），
    所以补成「每张表都有表注释，每一列都有列注释」。

做法：
    ① 重新执行 `ddl_shop.sql` / `ddl_storefront.sql`——两个文件里的
       COMMENT ON 已经补全，重跑就是把注释重新写进库；两个文件本身
       全是 IF NOT EXISTS 与 COMMENT，重跑不改变数据；
    ② 补 `shop_lead.category_id` / `source_session` 的注释——这两列由
       `migrate_p7.py` 添加，不在 DDL 文件里，注释常量从那边复用，
       避免两处措辞不一致；
    ③ `--check` 全库审计：public schema 下每张表都要有表注释，
       且每一列都要有列注释（包括 LangGraph checkpointer 自建的四张表）。

跑法：
    PYTHONPATH=src python3 scripts/migrate_comments.py            # 补注释并复查
    PYTHONPATH=src python3 scripts/migrate_comments.py --check    # 只审计，不改库
    PYTHONPATH=src python3 scripts/migrate_comments.py --dry-run  # 只打印计划
退出码：0 表示审计无缺口；1 表示仍有表/列缺注释。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
for extra in (PROJECT_ROOT / "src", PROJECT_ROOT / "scripts"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from psycopg import sql  # noqa: E402

from migrate_p7 import LEAD_COMMENTS  # noqa: E402
from tclkb.shop import store  # noqa: E402
from tclkb.storage import pg  # noqa: E402

LINE = "=" * 74


def section(title: str) -> None:
    """打印分段标题，让迁移输出与项目里其他 migrate_*.py 保持一致。"""
    print(f"\n{LINE}\n{title}\n{LINE}")


def audit() -> list[str]:
    """审计 public schema 的表/列注释，返回缺口描述列表（空列表 = 全部齐备）。

    只看普通表（relkind='r'）。视图不查：视图的字段语义由它的定义决定，
    补注释的收益远低于维护成本，也容易和基表注释重复。
    """
    gaps: list[str] = []
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT c.relname,
                   obj_description(c.oid, 'pg_class') AS table_comment,
                   a.attname,
                   col_description(c.oid, a.attnum) AS column_comment
              FROM pg_class c
              JOIN pg_namespace n ON n.oid = c.relnamespace
              JOIN pg_attribute a ON a.attrelid = c.oid
             WHERE n.nspname = 'public'
               AND c.relkind = 'r'
               AND a.attnum > 0
               AND NOT a.attisdropped
             ORDER BY c.relname, a.attnum
        """)
        current_table = ""
        table_reported = False
        for table, table_comment, column, column_comment in cur.fetchall():
            if table != current_table:
                current_table = table
                table_reported = False
                if not table_comment:
                    gaps.append(f"{table}：缺表注释")
                    table_reported = True
            if not column_comment:
                prefix = f"{table}：" if table_reported else f"{table}."
                gaps.append(f"{prefix}{column} 缺列注释")
    return gaps


def apply_comments() -> None:
    """把 DDL 文件里的 COMMENT ON 与 migrate_p7 的两列注释重新写进库。

    重跑 DDL 而不是在脚本里复制一份 COMMENT 列表：注释跟着建表语句走，
    以后加列时改一个地方（DDL 文件）就够了，不会出现两份互相漂移。
    """
    store.apply_ddl(verbose=False)
    with pg.connect() as conn, conn.cursor() as cur:
        for column, comment in LEAD_COMMENTS.items():
            # COMMENT 不接受 %s 占位符，必须用 Identifier/Literal 拼出完整语句。
            cur.execute(sql.SQL("COMMENT ON COLUMN shop_lead.{} IS {}").format(
                sql.Identifier(column), sql.Literal(comment)))
    print("    ✓ 已按 DDL 文件重写表注释与列注释")


def main(argv: list[str]) -> int:
    """入口：默认补注释后复查；--check 只审计；--dry-run 只打印计划。"""
    parser = argparse.ArgumentParser(description="补齐商城表的表/列注释（幂等）")
    parser.add_argument("--check", action="store_true",
                        help="只审计现有注释，不写数据库")
    parser.add_argument("--dry-run", action="store_true",
                        help="只打印计划，不写数据库")
    args = parser.parse_args(argv)

    pg.load_env()

    if args.check or args.dry_run:
        section("注释审计（只读）")
    else:
        section("① 重写注释")
        apply_comments()
        section("② 注释审计")

    gaps = audit()
    if gaps:
        print(f"    ✘ 仍有 {len(gaps)} 处缺口：")
        for gap in gaps:
            print(f"      · {gap}")
        return 1
    print("    ✓ public schema 下所有表都有表注释，每一列都有列注释")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
