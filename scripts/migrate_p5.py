#!/usr/bin/env python3
"""P5 交易闭环数据库迁移（幂等）。

三处变更（docs/23 §5.1、docs/24 §3.5）：
  1. shop_order.status 的 CHECK 增加 expired；
  2. shop_order 增加 expire_at；
  3. shop_inventory 增加 reserved（默认 0，不能为负）。

约束名不写死：先查 pg_constraint 里 shop_order 上引用 status 的 CHECK 约束，
逐个删除后再按固定名字重建。这样不同环境（手工建表/旧 DDL）都能跑。

跑法：
    /Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3 scripts/migrate_p5.py
    /Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3 scripts/migrate_p5.py --dry-run

连续跑两次不报错、不产生重复列或重复约束，是 P5 的验收项之一。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from tclkb.storage import pg  # noqa: E402

# 迁移后的订单状态集合，必须与 ddl_shop.sql 的 CHECK 完全一致。
# 订单状态全集：P5 的六种加 P9 的两种退款状态。
# P9 的 ddl_storefront.sql 会把约束重建为同一组值；这里必须保持一致，
# 否则 P5 迁移重跑时会因为库里已有 refunded 订单而触发 CHECK 失败。
ORDER_STATUSES = ("created", "paid", "shipped", "completed", "cancelled",
                  "expired", "refunding", "refunded")

# 固定约束名：重建时使用，便于下次直接按名字删除。
STATUS_CONSTRAINT = "shop_order_status_check"


def _status_constraints(cur) -> list[str]:
    """查出 shop_order 上所有与 status 有关的 CHECK 约束名。

    旧环境可能叫 shop_order_status_check，也可能是 PG 自动生成的
    shop_order_status_check1；按定义内容匹配，不靠猜名字。
    """
    cur.execute("""
        SELECT conname
          FROM pg_constraint
         WHERE conrelid = 'shop_order'::regclass
           AND contype = 'c'
           AND pg_get_constraintdef(oid) ILIKE '%status%'
    """)
    return [row[0] for row in cur.fetchall()]


def migrate(dry_run: bool = False) -> dict:
    """执行迁移，返回每一步的结果摘要。

    dry_run=True 时只查询当前结构，不执行任何 ALTER；用于上线前检查。
    """
    report: dict = {"dry_run": dry_run, "dropped_constraints": [],
                    "added_columns": [], "status_constraint": STATUS_CONSTRAINT}
    with pg.connect() as conn, conn.cursor() as cur:
        existing = _status_constraints(cur)
        report["dropped_constraints"] = existing

        # 查询列是否已存在，dry-run 也能给出准确报告。
        cur.execute("""
            SELECT table_name, column_name
              FROM information_schema.columns
             WHERE table_schema = 'public'
               AND ((table_name = 'shop_order' AND column_name = 'expire_at')
                 OR (table_name = 'shop_inventory' AND column_name = 'reserved'))
        """)
        present = {f"{table}.{column}" for table, column in cur.fetchall()}
        if "shop_order.expire_at" not in present:
            report["added_columns"].append("shop_order.expire_at")
        if "shop_inventory.reserved" not in present:
            report["added_columns"].append("shop_inventory.reserved")

        if dry_run:
            return report

        # ① 删除旧的 status 约束（可能不止一个），再按固定名字重建。
        for name in existing:
            cur.execute(f'ALTER TABLE shop_order DROP CONSTRAINT "{name}"')
        allowed = ",".join(f"'{status}'" for status in ORDER_STATUSES)
        cur.execute(
            f"ALTER TABLE shop_order ADD CONSTRAINT {STATUS_CONSTRAINT} "
            f"CHECK (status IN ({allowed}))"
        )

        # ② 订单超时字段：created 订单到期后由 order_write.expire_orders 改成 expired。
        cur.execute("ALTER TABLE shop_order ADD COLUMN IF NOT EXISTS expire_at TIMESTAMPTZ")
        cur.execute(
            "COMMENT ON COLUMN shop_order.expire_at IS "
            "'created 订单的超时时间；超时后变为 expired 并释放预留库存'"
        )

        # ③ 库存预留量：可用库存 = quantity - reserved。
        cur.execute(
            "ALTER TABLE shop_inventory ADD COLUMN IF NOT EXISTS reserved INTEGER "
            "NOT NULL DEFAULT 0 CHECK (reserved >= 0)"
        )
        cur.execute(
            "COMMENT ON COLUMN shop_inventory.reserved IS "
            "'已下单未支付的预留数量；可用库存 = quantity - reserved'"
        )
    return report


def main() -> int:
    """命令行入口：解析参数、执行迁移并输出 JSON 摘要。"""
    parser = argparse.ArgumentParser(description="P5 交易闭环数据库迁移（幂等）")
    parser.add_argument("--dry-run", action="store_true", help="只检查不修改")
    args = parser.parse_args()

    pg.load_env()
    report = migrate(dry_run=args.dry_run)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
