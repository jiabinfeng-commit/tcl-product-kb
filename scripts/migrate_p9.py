#!/usr/bin/env python3
"""P9 商城增强层迁移（幂等）：展示内容 + 账户 + 评价种子。

做四件事：
    ① 执行 ``ddl_storefront.sql``：新增 9 张表，给购物车/订单补列；
    ② 播种商品展示内容（虚构品牌「星澜」的标题/卖点/评分/销量/渲染图）；
    ③ 重建种子评价，并回写每个商品的评分与评价数；
    ④ 写入两个可登录的演示账号（demo-user / demo-vip，密码 xl123456）。

跑法：
    /Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3 scripts/migrate_p9.py
    ... scripts/migrate_p9.py --dry-run      # 只看计划，不写库

幂等性：DDL 全部 IF NOT EXISTS；展示内容按 product_id UPSERT；
种子评价只删 ``is_seed=TRUE`` 的行再重建，真实评价不受影响；
演示账号按手机号 UPSERT，重复执行不会建出第二个账号。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from tclkb.shop import accounts, store, storefront  # noqa: E402
from tclkb.storage import pg  # noqa: E402

LINE = "=" * 74


def section(title: str) -> None:
    """打印分段标题，让迁移输出可读。"""
    print(f"\n{LINE}\n{title}\n{LINE}")


def main() -> int:
    """执行迁移并打印每步结果；返回进程退出码。"""
    parser = argparse.ArgumentParser(description="P9 商城增强层迁移（幂等）")
    parser.add_argument("--dry-run", action="store_true",
                        help="只打印计划，不写数据库")
    args = parser.parse_args()

    print(f"\n{'#' * 74}\n#  P9 · 商城增强层（虚构品牌站）\n{'#' * 74}")
    pg.load_env()

    if args.dry_run:
        section("dry-run")
        print("    将执行：ddl_storefront.sql（9 张新表 + 购物车/订单补列）")
        print("    将播种：商品展示内容、种子评价、2 个演示账号")
        print("    未写入任何数据")
        return 0

    section("① 增强层 DDL")
    tables = store.apply_storefront_ddl()
    print(f"    ✓ {', '.join(tables)}")

    section("② 品牌数据校正")
    with pg.connect() as conn, conn.cursor() as cur:
        # 门店旧名带原品牌；只改演示门店，真实门店（is_mock=false）不碰。
        cur.execute("""
            UPDATE shop_store
               SET name = replace(name, 'TCL 体验店', '星澜体验店')
             WHERE is_mock = TRUE AND name LIKE 'TCL 体验店%'
        """)
        renamed = cur.rowcount
        # SKU 编码沿用历史 TCL-Pxxxxx，改为品牌中性的 XL-Pxxxxx；
        # 订单明细保留 sku_code 快照，不受影响。
        cur.execute("""
            UPDATE shop_sku
               SET sku_code = replace(sku_code, 'TCL-P', 'XL-P'), updated_at = now()
             WHERE sku_code LIKE 'TCL-P%'
        """)
    print(f"    门店改名 {renamed} 家 / SKU 编码统一为 XL-Pxxxxx")

    section("③ 商品展示内容 + 评价种子")
    report = storefront.seed()
    print(f"    展示内容写入 {report.get('content', 0)} 个商品")
    print(f"    种子评价重建 {report.get('reviews', 0)} 条")

    section("④ 演示账号")
    users = accounts.ensure_demo_users()
    print(f"    ✓ 新增 {users['inserted']} / 更新 {users['updated']}"
          f"（13800000001、13800000002，密码 {accounts.DEMO_PASSWORD}）")

    section("⑤ 汇总")
    stats = store.stats()
    print(f"    在售 SKU {stats['on_sale_skus']} / 展示内容 "
          f"{report.get('content', 0)} / 评价 {stats['reviews']}")
    print(f"    账户 {stats['users']} / 订单 {stats['orders']} / "
          f"品类 {stats['categories']}")
    print("\n下一步：启动服务，打开 /shop")
    return 0


if __name__ == "__main__":
    sys.exit(main())
