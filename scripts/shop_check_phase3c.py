#!/usr/bin/env python3
"""P3-C · 多轮导购回归（本地 DB；零网络、零云模型）。

覆盖：
  ① 会话创建与初始状态；
  ② 约束继承：先报规格、后说品类，迟到的规格要补解析；
  ③ 结构化追问：预算/尺寸选项、最多 2 轮、跳过不再问；
  ④ 品类切换清掉不兼容槽位；
  ⑤ 歧义品类先追问、再筛选；
  ⑥ 会话落库：状态、用户/工具/助手消息可恢复；
  ⑦ 资料类问题走检索，不进入商品筛选；
  ⑧ HTTP 契约（201/200/404/422）；
  ⑨ 知识库表只读：多轮对话不写入 products/product_parameters。

跑法：
    /Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3 scripts/shop_check_phase3c.py
"""

from __future__ import annotations

import sys
import unittest
import uuid
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from tclkb.shop import guide, session  # noqa: E402
from tclkb.storage import pg  # noqa: E402


def db_rows(sql: str, args=None):
    """执行一条 SELECT 并返回全部行；测试里只读，不封装写操作。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute(sql, args or ())
        return cur.fetchall()


class ShopPhase3CChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        pg.load_env()
        cls.sessions: list[str] = []

    @classmethod
    def tearDownClass(cls) -> None:
        """清理本脚本创建的会话，避免演示库越积越多。

        conv_message 有 ON DELETE CASCADE，删会话会一起删消息。
        """
        if not cls.sessions:
            return
        with pg.connect() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM conv_session WHERE id = ANY(%s)", (cls.sessions,))

    def new_session(self) -> str:
        """建会话并登记，供 tearDownClass 统一清理。"""
        created = session.create_session()
        sid = created["session_id"]
        self.sessions.append(sid)
        return sid

    def turn(self, sid: str, message: str, limit: int = 3) -> dict:
        """走一轮对话；会话不存在直接让测试失败，避免后续断言误导。"""
        result = session.handle_message(sid, message, limit=limit)
        self.assertIsNotNone(result, f"会话不存在：{sid}")
        return result

    # ---------- ① 创建 ----------
    def test_01_create_session(self):
        created = session.create_session()
        sid = created["session_id"]
        self.sessions.append(sid)
        # UUID 字符串格式，便于前端直接当 key 用
        uuid.UUID(sid)
        self.assertEqual(created["state"]["turn"], 0)
        self.assertEqual(created["state"]["asked"], [])
        self.assertEqual(len(created["messages"]), 1)
        self.assertEqual(created["messages"][0]["role"], "assistant")
        self.assertIn("导购助手", created["messages"][0]["content"])

        loaded = session.get_session(sid)
        self.assertEqual(loaded["session_id"], sid)
        self.assertEqual(loaded["state"]["turn"], 0)

    # ---------- ② 约束继承 ----------
    def test_02_late_slot_is_reparsed(self):
        sid = self.new_session()
        first = self.turn(sid, "300升")
        # 没品类时无法判断「300 升」属于什么，先追问品类
        self.assertTrue(first["refused"])
        self.assertEqual(first["clarification"]["topic"], "category")

        second = self.turn(sid, "冰箱")
        self.assertEqual(second["constraints"]["category"], "refrigerator")
        self.assertEqual(second["constraints"]["slots"][0]["kind"], "volume_l")
        self.assertEqual(second["constraints"]["slots"][0]["value"], 300.0)
        self.assertFalse(second["refused"])
        self.assertGreater(len(second["candidates"]), 0)

    def test_03_budget_inherited_and_applied(self):
        sid = self.new_session()
        self.turn(sid, "冰箱")
        result = self.turn(sid, "7000左右")
        budget = result["constraints"]["budget"]
        self.assertEqual(budget["max"], 7700.0)
        self.assertEqual(result["constraints"]["category"], "refrigerator")
        for candidate in result["candidates"]:
            self.assertLessEqual(candidate["price"]["sale"], 7700.0)

    # ---------- ③ 追问 ----------
    def test_04_clarification_options_and_limits(self):
        sid = self.new_session()
        first = self.turn(sid, "电视")
        clarification = first["clarification"]
        self.assertEqual(clarification["topic"], "budget")
        self.assertTrue(any("5000" in option["value"] for option in clarification["options"]))

        second = self.turn(sid, "不限预算")
        self.assertEqual(second["clarification"]["topic"], "slot")
        self.assertEqual(second["constraints"]["budget"]["max"], None)
        self.assertTrue(any(option["value"] == "75 英寸"
                            for option in second["clarification"]["options"]))

        third = self.turn(sid, "75 英寸")
        # 已经问过预算和尺寸两轮，不再继续追问
        self.assertIsNone(third["clarification"])
        self.assertEqual(third["constraints"]["slots"][0]["value"], 75.0)
        self.assertEqual(len(third["session"]["asked"]), 2)

    def test_05_skip_stops_asking(self):
        sid = self.new_session()
        self.turn(sid, "我想买点东西")
        self.turn(sid, "电视")
        result = self.turn(sid, "跳过")
        self.assertIsNone(result["clarification"])
        self.assertEqual(len(result["session"]["asked"]), 2)

    def test_06_slot_unlimited_does_not_invent_size(self):
        sid = self.new_session()
        self.turn(sid, "电视")
        self.turn(sid, "不限预算")
        result = self.turn(sid, "尺寸不限")
        self.assertEqual(result["constraints"]["slots"], [])
        self.assertIsNone(result["clarification"])
        self.assertGreater(len(result["candidates"]), 0)

    # ---------- ④ 品类切换 ----------
    def test_07_category_switch_drops_incompatible_slots(self):
        sid = self.new_session()
        self.turn(sid, "75寸电视")
        result = self.turn(sid, "换成3匹空调")
        slots = result["constraints"]["slots"]
        self.assertEqual(result["constraints"]["category"], "air_conditioner")
        self.assertEqual(len(slots), 1)
        self.assertEqual(slots[0]["kind"], "cooling_w")
        self.assertEqual(slots[0]["value"], 7200.0)
        self.assertNotIn("volume_l", {slot["kind"] for slot in slots})

    # ---------- ⑤ 歧义 ----------
    def test_08_ambiguous_category_asks_then_filters(self):
        sid = self.new_session()
        first = self.turn(sid, "冰箱和洗衣机哪个好")
        self.assertTrue(first["refused"])
        self.assertEqual(first["clarification"]["topic"], "category")
        values = {option["value"] for option in first["clarification"]["options"]}
        self.assertEqual(values, {"冰箱", "洗衣机"})

        second = self.turn(sid, "冰箱")
        self.assertEqual(second["constraints"]["category"], "refrigerator")
        self.assertEqual(second["constraints"]["ambiguous_categories"], [])
        self.assertGreater(len(second["candidates"]), 0)

    # ---------- ⑥ 会话落库 ----------
    def test_09_messages_persisted(self):
        sid = self.new_session()
        self.turn(sid, "300升冰箱")
        loaded = session.get_session(sid)
        self.assertEqual(loaded["state"]["turn"], 1)
        roles = [message["role"] for message in loaded["messages"]]
        self.assertEqual(roles[0], "assistant")
        self.assertIn("user", roles)
        self.assertIn("tool", roles)
        self.assertEqual(roles[-1], "assistant")
        self.assertEqual(loaded["messages"][-1]["payload"]["mode"], "recommend")

    # ---------- ⑦ 资料检索 ----------
    def test_10_knowledge_turn(self):
        sid = self.new_session()
        result = self.turn(sid, "空调故障代码 E5 怎么处理")
        self.assertEqual(result["mode"], "knowledge")
        self.assertIn("原文", result["notice"])
        self.assertEqual(result["constraints"]["category"], "air_conditioner")
        self.assertGreater(len(result["sources"]), 0)
        for source in result["sources"]:
            self.assertTrue(source.get("doc_title"))
            self.assertTrue(source.get("text"))

    # ---------- ⑧ HTTP ----------
    def test_11_http_contract(self):
        from fastapi.testclient import TestClient
        from tclkb.serve.app import create_app

        client = TestClient(create_app())
        created = client.post("/api/shop/sessions")
        self.assertEqual(created.status_code, 201)
        sid = created.json()["session_id"]
        self.sessions.append(sid)

        loaded = client.get(f"/api/shop/sessions/{sid}")
        self.assertEqual(loaded.status_code, 200)
        self.assertEqual(loaded.json()["session_id"], sid)

        replied = client.post(f"/api/shop/sessions/{sid}/messages",
                              json={"message": "75寸电视", "limit": 2})
        self.assertEqual(replied.status_code, 200)
        body = replied.json()
        self.assertEqual(body["constraints"]["category"], "tv")
        self.assertLessEqual(len(body["candidates"]), 2)
        self.assertEqual(body["session"]["id"], sid)

        self.assertEqual(client.get("/api/shop/sessions/nope").status_code, 404)
        self.assertEqual(client.post("/api/shop/sessions/nope/messages",
                                     json={"message": "电视"}).status_code, 404)
        self.assertEqual(client.post(f"/api/shop/sessions/{sid}/messages",
                                     json={"message": ""}).status_code, 422)
        self.assertEqual(client.post(f"/api/shop/sessions/{sid}/messages",
                                     json={"message": "电视",
                                           "extractor": "magic"}).status_code, 422)

    # ---------- ⑨ 只读边界 ----------
    def test_12_knowledge_tables_untouched(self):
        before = {table: db_rows(f"SELECT count(*) FROM {table}")[0][0]
                  for table in ("products", "product_parameters", "parameters")}
        sid = self.new_session()
        self.turn(sid, "300升冰箱")
        self.turn(sid, "7000左右")
        after = {table: db_rows(f"SELECT count(*) FROM {table}")[0][0]
                 for table in before}
        self.assertEqual(before, after)

    # ---------- ⑩ 单轮兼容 ----------
    def test_13_stateless_guide_unchanged(self):
        result = guide.guide("7000 左右 75 寸电视", limit=2)
        self.assertEqual(result["constraints"]["category"], "tv")
        self.assertIsNone(result.get("clarification"))
        self.assertNotIn("session", result)
        self.assertLessEqual(len(result["candidates"]), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
