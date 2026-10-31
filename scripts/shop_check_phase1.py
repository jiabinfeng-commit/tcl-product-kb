#!/usr/bin/env python3
"""P1 · 电商商业数据底座回归（本地 DB；零网络、零云模型）。

覆盖：
  ① 14 张新表存在，原有知识库表行数不变；
  ② 每个知识库产品 → 一条 SKU，全部 is_mock，价格满足 sale<=list；
  ③ 种子可复现：重算价格/库存与库内一致；dry-run 全 unchanged；
  ④ 只读 API：列表/筛选/分页/详情/404/参数校验；
  ⑤ 详情合并知识库参数与出处；商业表在只读请求后无新增写入。

跑法：
    /Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3 scripts/shop_check_phase1.py
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from tclkb.shop import seed, store, storefront  # noqa: E402
from tclkb.storage import pg  # noqa: E402


def db_rows(sql: str, args=None):
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute(sql, args or ())
        return cur.fetchall()


class ShopPhase1Checks(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        pg.load_env()

    # ---------- ① 表结构 ----------
    def test_01_tables_exist_and_knowledge_untouched(self):
        present = db_rows("""
            SELECT table_name FROM information_schema.tables
             WHERE table_schema='public' AND table_name = ANY(%s)
        """, (store.SHOP_TABLES,))
        self.assertEqual({r[0] for r in present}, set(store.SHOP_TABLES))
        self.assertEqual(len(store.SHOP_TABLES), 14)

        # 商品/参数行数随知识库扩容而变化（当前 305 个型号），
        # 这里只锁「字典表」的固定规模，商品数改为与 SKU 数互校，避免每次扩容都要改断言。
        counts = {t: db_rows(f"SELECT count(*) FROM {t}")[0][0]
                  for t in ("products", "product_parameters", "parameters", "categories")}
        self.assertEqual(counts["parameters"], 88)
        self.assertEqual(counts["categories"], 6)
        self.assertGreater(counts["products"], 0)
        self.assertGreater(counts["product_parameters"], 0)
        self.assertEqual(counts["products"],
                         db_rows("SELECT count(DISTINCT product_id) FROM shop_sku")[0][0])

    # ---------- ② 种子形状 ----------
    def test_02_seed_matches_products_and_is_mock(self):
        rows = db_rows("""
            SELECT s.product_id, s.category_id, p.category_id, s.sku_code, s.title,
                   s.list_price, s.sale_price, s.price_source, s.is_mock, p.model,
                   p.size_hint
              FROM shop_sku s JOIN products p ON p.id = s.product_id
             ORDER BY s.product_id
        """)
        # 每个知识库商品都应有一条 SKU；数量直接与 products 表比对。
        self.assertEqual(len(rows), db_rows("SELECT count(*) FROM products")[0][0])
        for (pid, cat, product_cat, code, title, listing, sale, source, is_mock,
             model, size_hint) in rows:
            self.assertEqual(cat, product_cat)
            self.assertEqual(code, seed.sku_code_for(pid))
            # P9 起对外标题使用虚构展示型号（XL-*），原型号只留在知识库与参数里。
            shown = storefront.display_model_for(cat, model, pid, size_hint)
            self.assertIn(shown, title)
            self.assertLessEqual(sale, listing)
            self.assertEqual(source, "mock")
            self.assertTrue(is_mock)
            expected_sale, expected_list = seed.mock_price(code, cat, model, size_hint)
            self.assertEqual((sale, listing), (expected_sale, expected_list),
                             f"价格不可复现：{code}")

        inventory = db_rows("""
            SELECT s.sku_code, i.quantity, i.is_mock
              FROM shop_inventory i JOIN shop_sku s ON s.id = i.sku_id
        """)
        self.assertEqual(len(inventory), len(rows))
        for code, qty, is_mock in inventory:
            self.assertEqual(qty, seed.mock_quantity(code), f"库存不可复现：{code}")
            self.assertTrue(is_mock)
        self.assertTrue(any(q == 0 for _, q, _ in inventory), "应有演示缺货样本")
        out_of_stock = db_rows("SELECT count(*) FROM shop_inventory WHERE quantity = 0")[0][0]
        self.assertGreater(out_of_stock, 0)

        promos = db_rows("SELECT kind, is_mock FROM shop_promotion")
        self.assertEqual(len(promos), 18)  # 6 品类 × 3
        self.assertTrue(all(mock for _, mock in promos))
        self.assertEqual({kind for kind, _ in promos}, {"discount", "threshold", "coupon"})

        # P7 按 docs/23 §七 把门店扩为 20 家 / 6 城（见 docs/28）。
        stores = db_rows("SELECT name, city, is_mock, categories FROM shop_store")
        self.assertEqual(len(stores), 20)
        self.assertTrue(all(mock for _, _, mock, _ in stores))
        self.assertEqual(len({(name, city) for name, city, _, _ in stores}), 20)
        sold_categories = {r[0] for r in db_rows(
            "SELECT DISTINCT category_id FROM shop_sku")}
        for _, _, _, categories in stores:
            self.assertTrue(sold_categories.issubset(set(categories)))

    def test_03_seed_is_idempotent(self):
        report = seed.seed(dry_run=True).to_dict()
        self.assertTrue(report["dry_run"])
        # 「unchanged」应等于库内现有行数：种子必须完全可复现，不允许出现更新。
        sku_total = db_rows("SELECT count(*) FROM shop_sku")[0][0]
        inv_total = db_rows("SELECT count(*) FROM shop_inventory")[0][0]
        self.assertEqual(report["skus"],
                         {"inserted": 0, "updated": 0, "unchanged": sku_total, "protected": 0})
        self.assertEqual(report["inventory"],
                         {"inserted": 0, "updated": 0, "unchanged": inv_total, "protected": 0})
        self.assertEqual(report["promotions"],
                         {"inserted": 0, "updated": 0, "unchanged": 18, "protected": 0})
        self.assertEqual(report["stores"],
                         {"inserted": 0, "updated": 0, "unchanged": 20, "protected": 0})

    # ---------- ④ 只读 API ----------
    @classmethod
    def setUpClass_client(cls):
        if getattr(cls, "_client", None) is None:
            from fastapi.testclient import TestClient
            from tclkb.serve.app import create_app
            # 不进入上下文：跳过生产启动（索引预热/上传 worker）。
            cls._client = TestClient(create_app())
        return cls._client

    def setUp(self) -> None:
        type(self).setUpClass_client()

    def test_04_list_api_and_mock_flags(self):
        client = self._client
        response = client.get("/api/shop/products", params={"limit": 10, "offset": 0})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["total"],
                         db_rows("SELECT count(*) FROM shop_sku WHERE status='on_sale'")[0][0])
        self.assertEqual(len(body["products"]), 10)
        self.assertIn("演示数据", body["notice"])
        for item in body["products"]:
            self.assertTrue(item["price"]["is_mock"])
            self.assertTrue(item["stock"]["is_mock"])
            self.assertIsInstance(item["price"]["sale"], float)
            self.assertLessEqual(item["price"]["sale"], item["price"]["list"])
            self.assertEqual(item["detail_url"], f"/api/shop/products/{item['product_id']}")
        second = client.get("/api/shop/products", params={"limit": 10, "offset": 10}).json()
        self.assertEqual(len(second["products"]), 10)
        self.assertNotEqual({p["sku_id"] for p in body["products"]},
                            {p["sku_id"] for p in second["products"]})

    def test_05_filters_match_database(self):
        client = self._client
        tv = client.get("/api/shop/products", params={"category": "tv", "limit": 60}).json()
        self.assertEqual(tv["total"], db_rows(
            "SELECT count(*) FROM shop_sku WHERE category_id='tv' AND status='on_sale'")[0][0])
        self.assertTrue(all(p["category_id"] == "tv" for p in tv["products"]))

        ranged = client.get("/api/shop/products",
                            params={"min_price": 2000, "max_price": 3000, "limit": 60}).json()
        expected = db_rows(
            "SELECT count(*) FROM shop_sku WHERE status='on_sale' "
            "AND sale_price BETWEEN 2000 AND 3000")[0][0]
        self.assertEqual(ranged["total"], expected)
        self.assertTrue(all(2000 <= p["price"]["sale"] <= 3000 for p in ranged["products"]))

        missing = client.get("/api/shop/products", params={"in_stock": "false", "limit": 60}).json()
        self.assertEqual(missing["total"], db_rows(
            "SELECT count(*) FROM shop_inventory WHERE quantity=0")[0][0])
        self.assertTrue(all(not p["stock"]["in_stock"] for p in missing["products"]))

        model = db_rows("SELECT model FROM products WHERE category_id='tv' ORDER BY id LIMIT 1")[0][0]
        found = client.get("/api/shop/products", params={"q": model}).json()
        self.assertGreaterEqual(found["total"], 1)
        self.assertIn(model, found["products"][0]["model"])

        bad = client.get("/api/shop/products",
                         params={"min_price": 5000, "max_price": 1000})
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(client.get("/api/shop/products",
                                    params={"limit": 61}).status_code, 422)

    def test_06_detail_merges_knowledge_and_sources(self):
        client = self._client
        product_id = db_rows("""
            SELECT pp.product_id FROM product_parameters pp
             WHERE pp.source_doc_id IS NOT NULL AND pp.source_page IS NOT NULL
             ORDER BY pp.product_id LIMIT 1
        """)[0][0]
        response = client.get(f"/api/shop/products/{product_id}")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["sku"]["product_id"], product_id)
        self.assertTrue(body["sku"]["price"]["is_mock"])
        self.assertIn("演示数据", body["notice"])
        self.assertGreater(len(body["inventory"]), 0)
        self.assertGreater(len(body["promotions"]), 0)
        self.assertTrue(all(p["is_mock"] for p in body["promotions"]))

        products = body["product"]["parameters"]
        expected = db_rows("SELECT count(*) FROM product_parameters WHERE product_id=%s",
                           (product_id,))[0][0]
        self.assertEqual(len(products), expected)
        sourced = [p for p in products if p["source_doc_id"] and p["page"]]
        self.assertGreater(len(sourced), 0, "详情必须保留参数出处")
        self.assertTrue(all(p["name"] for p in products))

        self.assertEqual(client.get("/api/shop/products/999999").status_code, 404)

    def test_07_read_only_surface_and_no_writes(self):
        client = self._client
        before = {t: db_rows(f"SELECT count(*) FROM {t}")[0][0]
                  for t in ("shop_cart", "shop_cart_item", "shop_order",
                            "shop_order_item", "shop_lead", "svc_order",
                            "crm_profile", "crm_device", "conv_session", "conv_message")}
        self.assertEqual(client.post("/api/shop/products").status_code, 405)
        self.assertEqual(client.delete("/api/shop/products/1").status_code, 405)
        after = {t: db_rows(f"SELECT count(*) FROM {t}")[0][0] for t in before}
        # 只读接口不得写任何商业表/会话表。
        self.assertEqual(before, after)
        # conv_session / conv_message 自 P3-C 起有合法写入（多轮会话），
        # crm_profile 自 P4 起有 2 条演示档案（启动时幂等写入）。
        # shop_cart / shop_order 自 P5 起由交易写路径写入，不再要求全局为空
        # （本用例仍断言「只读请求前后行数不变」）。
        # crm_device 自 P6 起有 3 台演示设备（启动时幂等写入，不是只读请求造成的），
        # shop_lead / svc_order 自 P7 / P6 起也有合法的演示写入路径，
        # 因此都只看「只读请求前后行数不变」，不再要求全局为空。

    def test_08_categories_and_stats(self):
        client = self._client
        cats = client.get("/api/shop/categories").json()
        # 品类列表以库内在售 SKU 的实际品类为准（随知识库扩容增长），
        # 不再写死 5 个；顺序保持后端返回的稳定排序。
        expected_ids = sorted({r[0] for r in db_rows(
            "SELECT DISTINCT category_id FROM shop_sku WHERE status='on_sale'")})
        self.assertEqual([c["id"] for c in cats["categories"]], expected_ids)
        sku_total = db_rows("SELECT count(*) FROM shop_sku")[0][0]
        on_sale = db_rows("SELECT count(*) FROM shop_sku WHERE status='on_sale'")[0][0]
        mock_skus = db_rows("SELECT count(*) FROM shop_sku WHERE is_mock")[0][0]
        self.assertEqual(sum(c["product_count"] for c in cats["categories"]), on_sale)
        stats = client.get("/api/shop/stats").json()
        self.assertEqual((stats["skus"], stats["on_sale_skus"], stats["mock_skus"]),
                         (sku_total, on_sale, mock_skus))
        self.assertEqual((stats["promotions"], stats["stores"]), (18, 20))


if __name__ == "__main__":
    unittest.main(verbosity=2)
