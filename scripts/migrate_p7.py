#!/usr/bin/env python3
"""P7 线下导流数据库迁移（幂等）。

docs/23 §七要求留资单带「城市、手机号、意向品类、来源会话」，但 P1 建的
`shop_lead` 只有 name/phone/city/sku_id/note/status（docs/23 §七 第 7 条
说 P7「不需要表结构变更」，与实际字段需求不一致，按字段需求补齐，见
docs/28 §七 偏差 1）。本次变更只有两处：

  1. `shop_lead` 增加 `category_id`（意向品类，可空）；
  2. `shop_lead` 增加 `source_session`（来源会话 id，可空）。

再补一个 `shop_lead(city, status)` 索引，供工作台按城市筛选。

另外做一次**一次性数据校正**：门店种子由 P1 的「12 城各 1 家」调整为
docs/23 §七 的「20 家 / 6 城」。`seed.seed()` 只 upsert 不删除，所以这里
删除计划外、且 `is_mock=true` 的旧门店——真实门店（is_mock=false）一律不碰。

跑法：
    /Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3 scripts/migrate_p7.py
    /Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3 scripts/migrate_p7.py --dry-run

连续跑两次不报错、不产生重复列，是 P7 的验收项之一。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from psycopg import sql  # noqa: E402

from tclkb.shop.seed import STORE_LOCATIONS  # noqa: E402
from tclkb.storage import pg  # noqa: E402

# 需要补的列：列名 → 类型。ADD COLUMN IF NOT EXISTS 保证幂等。
LEAD_COLUMNS = {
    "category_id": "text",
    "source_session": "text",
}

# 补列的同时写列注释（COMMENT ON 幂等）：老库重跑迁移时列早已存在，
# 注释必须独立于「列是否存在」的判断执行，否则永远补不上。
LEAD_COMMENTS = {
    "category_id": "意向品类 id（可空）；P7 起用于按品类分派门店与导购",
    "source_session": "来源会话 id（可空）；从 Agent 对话留下的线索指回 conv_session",
}


def planned_store_keys() -> set[tuple[str, str]]:
    """种子计划里的门店键集合；与 seed.py 的入库键保持一致（名称 + 城市）。"""
    return {(f"星澜体验店·{city}{area}店", city)
            for city, _district, area, _lat, _lng in STORE_LOCATIONS}


def migrate(dry_run: bool = False) -> dict:
    """执行迁移，返回摘要：补了哪些列、建了哪些索引、删了哪些旧门店。"""
    report: dict = {"dry_run": dry_run, "added_columns": [], "added_indexes": [],
                    "deleted_stores": []}
    planned = planned_store_keys()
    with pg.connect() as conn, conn.cursor() as cur:
        # ---- 1. 补列 ----
        for column, column_type in LEAD_COLUMNS.items():
            cur.execute("""
                SELECT 1 FROM information_schema.columns
                 WHERE table_name='shop_lead' AND column_name=%s
            """, (column,))
            if cur.fetchone() is not None:
                continue
            report["added_columns"].append(column)
            if dry_run:
                continue
            cur.execute(
                f"ALTER TABLE shop_lead ADD COLUMN IF NOT EXISTS {column} {column_type}"
            )

        # 补列注释：不判断列是否存在，COMMENT 本身幂等，重跑只覆盖成同一句话。
        if not dry_run:
            for column, comment in LEAD_COMMENTS.items():
                cur.execute(sql.SQL("COMMENT ON COLUMN shop_lead.{} IS {}").format(
                    sql.Identifier(column), sql.Literal(comment)))

        # ---- 2. 工作台查询索引（城市 + 状态） ----
        cur.execute("SELECT 1 FROM pg_indexes WHERE indexname='shop_lead_city_status_idx'")
        if cur.fetchone() is None:
            report["added_indexes"].append("shop_lead_city_status_idx")
            if not dry_run:
                cur.execute(
                    "CREATE INDEX IF NOT EXISTS shop_lead_city_status_idx "
                    "ON shop_lead (city, status)"
                )

        # ---- 3. 清理计划外的 mock 门店 ----
        cur.execute("SELECT name, city FROM shop_store WHERE is_mock = TRUE")
        stale = [(name, city) for name, city in cur.fetchall()
                 if (name, city) not in planned]
        report["deleted_stores"] = [f"{city}/{name}" for name, city in stale]
        if stale and not dry_run:
            cur.executemany(
                "DELETE FROM shop_store WHERE is_mock = TRUE AND name=%s AND city=%s",
                stale,
            )
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="P7 留资与门店迁移（幂等）")
    parser.add_argument("--dry-run", action="store_true", help="只看会做什么，不写库")
    args = parser.parse_args()
    pg.load_env()
    report = migrate(dry_run=args.dry_run)
    print("P7 迁移结果：")
    for key, value in report.items():
        print(f"  {key}: {value}")
    if not args.dry_run:
        print("提示：门店种子请运行 scripts/shop_init.py 落库。")


if __name__ == "__main__":
    main()
