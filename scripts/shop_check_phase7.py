#!/usr/bin/env python3
"""P7 线下导流回归：门店匹配、mock 留资、工作台脱敏与 HTTP 契约。

覆盖 docs/23 §七 的验收点：
  ① 迁移幂等：连续跑两次，第二次无任何变更；
  ② 门店种子：20 家 / 6 个城市，分布 4/4/3/3/3/3，全部 is_mock；
  ③ 按城市匹配：只返回该城市门店，不缺不串；
  ④ 品类优先：意向品类在门店经营范围内时排前面；
  ⑤ mock 手机号可复现：同一 seed 连续两次序列一致，格式合法；
  ⑥ 手机号脱敏：保留前 3 后 4；
  ⑦ 显式手机号留资：落库内容与提交一致，带意向品类与来源会话；
  ⑧ 留空手机号：按固定规则生成，同一身份同条件可复现；
  ⑨ 非法入参：城市无门店 / 手机号格式错 / 品类不存在 → LeadError 且不写库；
  10 工作台：只读、按城市筛选、手机号脱敏、总数正确；
  11 HTTP 契约：GET /stores、POST /leads 201/400、GET /admin/leads；
  12 写边界：留资只写 shop_lead，知识库表与订单/工单行数不变。

跑法：
    /Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3 scripts/shop_check_phase7.py

脚本使用独立身份 p7test-*，结束时删除自己创建的留资单。
"""

from __future__ import annotations

import re
import sys
import unittest
import uuid
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

from fastapi.testclient import TestClient  # noqa: E402

from migrate_p7 import migrate  # noqa: E402
from tclkb.serve.app import create_app  # noqa: E402
from tclkb.shop import leads  # noqa: E402
from tclkb.storage import pg  # noqa: E402

KNOWLEDGE_TABLES = ("categories", "parameters", "documents", "products",
                    "product_parameters", "chunks", "fault_codes", "policies")

# docs/23 §七：20 家门店 / 6 个城市。
EXPECTED_CITY_COUNTS = {"北京": 4, "上海": 4, "广州": 3, "深圳": 3, "成都": 3, "杭州": 3}


def db_one(sql: str, args=()):
    """执行一行查询。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute(sql, args)
        return cur.fetchone()


def table_counts(tables: tuple[str, ...]) -> dict[str, int]:
    """批量统计行数，用于前后对比。"""
    return {table: int(db_one(f"SELECT count(*) FROM {table}")[0]) for table in tables}


class ShopPhase7Checks(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        pg.load_env()
        cls.prefix = f"p7test-{uuid.uuid4().hex[:8]}"
        cls.lead_ids: list[int] = []
        cls.counts_before = table_counts(KNOWLEDGE_TABLES + ("shop_order", "svc_order"))

    @classmethod
    def tearDownClass(cls) -> None:
        for lead_id in cls.lead_ids:
            db_one("DELETE FROM shop_lead WHERE id=%s RETURNING id", (lead_id,))

    def track(self, lead: dict) -> dict:
        """登记测试产生的留资单，结束统一删除。"""
        self.__class__.lead_ids.append(lead["lead_id"])
        return lead

    # ---------- ①② 迁移与门店种子 ----------

    def test_01_migration_idempotent(self):
        """第二次迁移不应再有列/索引/门店变更。"""
        report = migrate(dry_run=True)
        self.assertEqual(report["added_columns"], [])
        self.assertEqual(report["added_indexes"], [])
        self.assertEqual(report["deleted_stores"], [])

    def test_02_store_seed_distribution(self):
        """20 家门店、6 个城市，全部是 mock。"""
        rows = db_one("""
            SELECT count(*), count(DISTINCT city), bool_and(is_mock) FROM shop_store
        """)
        self.assertEqual(rows[0], 20)
        self.assertEqual(rows[1], 6)
        self.assertTrue(rows[2])
        self.assertEqual(leads.cities(), ["北京", "上海", "广州", "深圳", "成都", "杭州"])

        with pg.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT city, count(*) FROM shop_store GROUP BY city")
            actual = dict(cur.fetchall())
        self.assertEqual(actual, EXPECTED_CITY_COUNTS)

    # ---------- ③④ 门店匹配 ----------

    def test_03_match_by_city(self):
        """按城市匹配只返回该城市门店。"""
        for city, expected in EXPECTED_CITY_COUNTS.items():
            matched = leads.match_stores(city, limit=20)
            self.assertEqual(len(matched), expected, f"{city} 门店数不对")
            self.assertTrue(all(store["city"] == city for store in matched))
        self.assertEqual(leads.match_stores("", limit=5), [], "空城市不匹配")
        self.assertEqual(leads.match_stores("拉萨", limit=5), [], "无门店城市返回空")

    def test_04_category_priority(self):
        """经营意向品类的门店排在前面，且不增删门店。"""
        base = leads.match_stores("上海", "", limit=20)
        priced = leads.match_stores("上海", "tv", limit=20)
        self.assertEqual(len(base), len(priced), "排序不应改变门店集合")
        self.assertEqual({s["store_id"] for s in base}, {s["store_id"] for s in priced})
        tv_stores = [s for s in priced if "tv" in s["categories"]]
        self.assertTrue(tv_stores)
        self.assertEqual([s["store_id"] for s in priced[:len(tv_stores)]],
                         [s["store_id"] for s in tv_stores], "经营该品类的门店应在前")

    # ---------- ⑤⑥ 号码规则 ----------

    def test_05_mock_phone_reproducible(self):
        """同一 seed 两次生成序列一致；格式合法；不同 seed 不同。"""
        seed = f"{self.prefix}|上海|tv"
        first = leads.mock_phone_sequence(seed, 5)
        second = leads.mock_phone_sequence(seed, 5)
        self.assertEqual(first, second, "同 seed 序列必须一致")
        self.assertEqual(len(set(first)), 5, "同一次序列内不重复（哈希碰撞概率可忽略）")
        for phone in first:
            self.assertRegex(phone, r"^1[3-9]\d{9}$")
        self.assertNotEqual(first[0], leads.mock_phone(f"{seed}-other"))

    def test_06_mask_phone(self):
        """脱敏保留前 3 后 4，异常长度整体打码。"""
        self.assertEqual(leads.mask_phone("13800000001"), "138****0001")
        self.assertEqual(leads.mask_phone("138-0000-0001"), "138****0001")
        self.assertEqual(leads.mask_phone("123"), "****")
        self.assertEqual(leads.mask_phone(""), "****")

    # ---------- ⑦⑧⑨ 留资 ----------

    def test_07_create_lead_explicit_phone(self):
        """显式手机号留资：落库与提交一致，带品类与来源会话。"""
        lead = self.track(leads.create_lead(
            self.prefix, "上海", phone="13912345678",
            category_id="tv", source_session="sess-demo-1",
            name="测试联系人"))
        self.assertEqual(lead["city"], "上海")
        self.assertEqual(lead["phone_masked"], "139****5678")
        self.assertTrue(lead["is_mock"])
        self.assertEqual(lead["status"], "new")
        self.assertTrue(lead["stores"], "应返回匹配门店")

        row = db_one("""
            SELECT name, phone, city, category_id, source_session, status, is_mock
              FROM shop_lead WHERE id=%s
        """, (lead["lead_id"],))
        self.assertEqual(row, ("测试联系人", "13912345678", "上海", "tv",
                               "sess-demo-1", "new", True))

    def test_08_create_lead_generated_phone(self):
        """留空手机号：按固定规则生成，同条件第二次得到同一号码。"""
        kwargs = {"category_id": "refrigerator", "source_session": "sess-demo-2"}
        first = self.track(leads.create_lead(self.prefix, "杭州", **kwargs))
        expected = leads.mock_phone(
            f"{self.prefix}|杭州|refrigerator|sess-demo-2")
        stored = db_one("SELECT phone FROM shop_lead WHERE id=%s", (first["lead_id"],))[0]
        self.assertEqual(stored, expected)
        # 再提交一次（模拟换一轮会话）：号码仍然一样。
        second = self.track(leads.create_lead(self.prefix, "杭州", **kwargs))
        again = db_one("SELECT phone FROM shop_lead WHERE id=%s", (second["lead_id"],))[0]
        self.assertEqual(again, expected)

    def test_09_invalid_inputs_write_nothing(self):
        """城市无门店 / 手机号格式错 / 品类不存在：400 等价异常，且不写库。"""
        before = int(db_one("SELECT count(*) FROM shop_lead")[0])
        with self.assertRaises(leads.LeadError):
            leads.create_lead(self.prefix, "拉萨")
        with self.assertRaises(leads.LeadError):
            leads.create_lead(self.prefix, "上海", phone="12345")
        with self.assertRaises(leads.LeadError):
            leads.create_lead(self.prefix, "上海", category_id="not-a-category")
        after = int(db_one("SELECT count(*) FROM shop_lead")[0])
        self.assertEqual(before, after)

    # ---------- ⑩ 工作台 ----------

    def test_10_admin_list_masks_phone(self):
        """工作台按城市筛选、手机号脱敏、总数正确。"""
        payload = leads.list_leads(city="上海", limit=50, offset=0)
        self.assertGreaterEqual(payload["total"], 1)
        self.assertTrue(all(item["city"] == "上海" for item in payload["leads"]))
        for item in payload["leads"]:
            self.assertRegex(item["phone_masked"], r"^1\d{2}\*{4}\d{4}$")
            self.assertNotIn("phone", item, "工作台不应返回完整手机号字段")
        text = str(payload)
        self.assertNotIn("13912345678", text, "响应里不应出现完整手机号")

    # ---------- ⑪ HTTP 契约 ----------

    def test_11_http_contract(self):
        """GET /stores、POST /leads 201/400、GET /admin/leads。"""
        client = TestClient(create_app())

        stores = client.get("/api/shop/stores", params={"city": "成都"})
        self.assertEqual(stores.status_code, 200)
        body = stores.json()
        self.assertEqual(len(body["stores"]), 3)
        self.assertEqual(len(body["cities"]), 6)

        created = client.post("/api/shop/leads", headers={"X-Demo-User": "demo-user"},
                              json={"city": "成都", "category_id": "washer",
                                    "source_session": "sess-http"})
        self.assertEqual(created.status_code, 201)
        lead = created.json()
        self.lead_ids.append(lead["lead_id"])
        self.assertRegex(lead["phone_masked"], r"^1\d{2}\*{4}\d{4}$")

        bad_city = client.post("/api/shop/leads", json={"city": "拉萨"})
        self.assertEqual(bad_city.status_code, 400)
        bad_phone = client.post("/api/shop/leads", json={"city": "成都", "phone": "123"})
        self.assertEqual(bad_phone.status_code, 400)
        empty_city = client.post("/api/shop/leads", json={"city": ""})
        self.assertEqual(empty_city.status_code, 422)

        admin = client.get("/api/shop/admin/leads", params={"city": "成都", "limit": 5})
        self.assertEqual(admin.status_code, 200)
        self.assertGreaterEqual(admin.json()["total"], 1)
        self.assertNotIn("13912345678", admin.text)

    # ---------- ⑫ 写边界 ----------

    def test_12_write_boundary(self):
        """留资只写 shop_lead：知识库、订单、工单行数都不变。"""
        current = table_counts(KNOWLEDGE_TABLES + ("shop_order", "svc_order"))
        self.assertEqual(current, self.counts_before)


if __name__ == "__main__":
    unittest.main(verbosity=2)
