#!/usr/bin/env python3
"""P1 · 初始化电商域：建表 + 播种演示商业数据。

做六件事：
    ① 连通性检查（只操作 tcl_product）
    ② 执行现有知识库 DDL（幂等，确保 products/categories 就绪）
    ③ 执行 ddl_shop.sql + ddl_storefront.sql（P1 14 张 + P9 9 张，幂等）
    ④ 播种 SKU / 库存 / 促销 / 门店（全部 is_mock=true，可重复执行）
    ⑤ 播种商品展示内容与种子评价（P9，虚构品牌「星澜」）
    ⑥ 写入演示账号（P9，可直接登录商城）

跑法：
    /Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3 scripts/shop_init.py
    ... scripts/shop_init.py --dry-run     # 只比较计划值与库内值，不写入
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from tclkb.shop import accounts, seed, store, storefront  # noqa: E402
from tclkb.storage import pg  # noqa: E402

LINE = "=" * 74


def section(title: str) -> None:
    print(f"\n{LINE}\n{title}\n{LINE}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true",
                    help="只计算计划值与差异，不写数据库")
    args = ap.parse_args()

    print(f"\n{'#' * 74}\n#  P1 · 电商域初始化\n{'#' * 74}")
    pg.load_env()
    info = pg.pg_info()

    section("① 连通性")
    try:
        health = pg.health()
    except Exception as exc:  # noqa: BLE001
        print(f"    ❌ 连接失败：{type(exc).__name__}: {exc}")
        return 1
    print(f"    目标：{info.safe()}")
    print(f"    产品 {health['row_counts'].get('products', 0)} / "
          f"参数 {health['row_counts'].get('product_parameters', 0)}")

    section("② 知识库 DDL（幂等）")
    pg.apply_ddl(verbose=False)
    print("    ✓ 原有 10 张表检查完成")

    section("③ 电商域 DDL")
    tables = store.apply_ddl()
    print(f"    ✓ P1 {len(tables)} 张 + P9 增强层已就绪")

    section("④ 播种（价格/库存/促销/门店，全部 is_mock）")
    report = seed.seed(dry_run=args.dry_run)
    for label, counts in (("SKU", report.skus), ("库存", report.inventory),
                          ("促销", report.promotions), ("门店", report.stores)):
        print(f"    {label:4s} 新增 {counts['inserted']:3d} / 更新 {counts['updated']:3d} "
              f"/ 不变 {counts['unchanged']:3d} / 保护 {counts['protected']:3d}")

    section("⑤ 商城展示内容（P9）")
    content = storefront.seed(dry_run=args.dry_run)
    print(f"    展示内容 {content['content']} 个商品 / 种子评价 {content['reviews']} 条")

    section("⑥ 演示账号（P9）")
    if args.dry_run:
        print("    dry-run：跳过账号写入")
    else:
        users = accounts.ensure_demo_users()
        print(f"    新增 {users['inserted']} / 更新 {users['updated']}"
              f"（13800000001、13800000002，密码 {accounts.DEMO_PASSWORD}）")

    section("⑦ 汇总")
    if args.dry_run:
        print("    dry-run：未写入任何数据")
        return 0
    stats = store.stats()
    print(f"    在售 SKU {stats['on_sale_skus']} / 共 {stats['skus']}（mock {stats['mock_skus']}）")
    print(f"    库存行 {stats['inventory_rows']} / 促销 {stats['promotions']} / 门店 {stats['stores']}")
    print(f"    评价 {stats['reviews']} / 账户 {stats['users']} / 订单 {stats['orders']}")
    print(f"    ⚠️ {store.DEMO_NOTICE}")
    print("\n下一步：启动服务后访问 /shop")
    return 0


if __name__ == "__main__":
    sys.exit(main())
