#!/usr/bin/env python3
"""P4 场景、身份与否定回归。

覆盖 docs/23 §4 与 docs/24 的验收点：
  ① mock 登录身份解析、演示档案幂等、/me 接口；
  ② 会话归属隔离（跨身份读取/发送返回 404）；
  ③ 场景配置加载与出处校验（坏配置必须在启动前报错）；
  ④ ≥10 条场景黄金问句：场景命中、品类正确、候选非空；
  ⑤ 场景只影响排序，不改变硬筛选（matched_total 与无场景一致）；
  ⑥ 否定：能效/品类排除、复杂句放弃并提示、未知维度不静默；
  ⑦ 放宽建议点击重试：预算放宽后能筛出候选；
  ⑧ 「有货没货都行」能取消之前的现货条件；
  ⑨ 多意图不拆分，但提示被忽略的第二意图；
  ⑩ 工具层接受配置里新增的 smart_lock 品类；
  ⑪ 知识库表只读，跑完整套用例行数不变。

跑法：
    /Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3 scripts/shop_check_phase4.py
"""

from __future__ import annotations

import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from tclkb.shop import (  # noqa: E402
    guide,
    identity,
    multi_intent,
    scenarios,
    session,
    toolkit,
)
from tclkb.storage import pg  # noqa: E402


def db_one(sql: str, args=()):
    """执行一行查询并返回结果，供计数与存在性断言使用。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute(sql, args)
        return cur.fetchone()


def knowledge_counts() -> dict[str, int]:
    """知识库表的行数快照；用于证明 P4 没有写知识库。"""
    return {
        table: db_one(f"SELECT count(*) FROM {table}")[0]
        for table in ("products", "parameters", "product_parameters", "documents")
    }


class ShopPhase4Checks(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        pg.load_env()
        # 测试不经过 FastAPI 启动流程，这里显式补一次演示档案。
        identity.ensure_demo_profiles()
        scenarios.load_all(strict=True)
        cls.sessions: list[str] = []

    @classmethod
    def tearDownClass(cls) -> None:
        """清理本脚本创建的会话（消息有级联删除）。"""
        if cls.sessions:
            with pg.connect() as conn, conn.cursor() as cur:
                cur.execute("DELETE FROM conv_session WHERE id = ANY(%s)",
                            (cls.sessions,))

    def new_session(self, user_id: str = identity.DEFAULT_USER_ID) -> str:
        """建会话并登记，供 tearDownClass 统一清理。"""
        created = session.create_session(user_id=user_id)
        session_id = created["session_id"]
        self.sessions.append(session_id)
        return session_id

    def turn(self, session_id: str, message: str,
             user_id: str | None = None, limit: int = 3) -> dict:
        """走一轮对话；返回 None 说明会话/归属不对，直接让测试失败。"""
        result = session.handle_message(session_id, message, limit=limit,
                                        user_id=user_id)
        self.assertIsNotNone(result, f"会话不存在或不属于该身份：{session_id}")
        return result

    # ---------- ① 身份 ----------
    def test_01_identity_resolution_and_profiles(self):
        self.assertEqual(identity.resolve_user_id(None), "demo-user")
        self.assertEqual(identity.resolve_user_id("  "), "demo-user")
        self.assertEqual(identity.resolve_user_id("hacker"), "demo-user")
        self.assertEqual(identity.resolve_user_id("demo-vip"), "demo-vip")

        first = identity.ensure_demo_profiles()
        self.assertEqual(first["skipped"], 1, "demo-guest 不应有档案")
        # 再跑一次：全部走 ON CONFLICT 更新，不产生重复行。
        second = identity.ensure_demo_profiles()
        self.assertEqual(second["inserted"], 0)

        self.assertEqual(identity.profile("demo-user")["name"], "演示用户")
        self.assertIsNone(identity.profile("demo-guest"))
        self.assertEqual(
            db_one("SELECT count(*) FROM crm_profile WHERE user_id LIKE 'demo-%%'")[0], 2)

    def test_02_me_endpoint(self):
        from fastapi.testclient import TestClient
        from tclkb.serve.app import create_app

        client = TestClient(create_app())
        vip = client.get("/api/shop/me", headers={"X-Demo-User": "demo-vip"}).json()
        self.assertEqual(vip["user_id"], "demo-vip")
        self.assertEqual(vip["profile"]["name"], "演示 VIP")
        self.assertEqual({user["id"] for user in vip["users"]},
                         {"demo-user", "demo-vip", "demo-guest"})

        guest = client.get("/api/shop/me", headers={"X-Demo-User": "demo-guest"}).json()
        self.assertEqual(guest["user_id"], "demo-guest")
        self.assertIsNone(guest["profile"])

        # 未知身份回落到 demo-user，而不是创建一个新用户。
        unknown = client.get("/api/shop/me", headers={"X-Demo-User": "x"}).json()
        self.assertEqual(unknown["user_id"], "demo-user")

    # ---------- ② 会话归属 ----------
    def test_03_session_ownership(self):
        session_id = self.new_session("demo-vip")
        self.assertIsNone(session.get_session(session_id, user_id="demo-user"))
        self.assertIsNotNone(session.get_session(session_id, user_id="demo-vip"))

        from fastapi.testclient import TestClient
        from tclkb.serve.app import create_app

        client = TestClient(create_app())
        vip_headers = {"X-Demo-User": "demo-vip"}
        user_headers = {"X-Demo-User": "demo-user"}
        self.assertEqual(client.get(f"/api/shop/sessions/{session_id}",
                                    headers=vip_headers).status_code, 200)
        # 跨身份一律 404，不泄露「这个会话存在」。
        self.assertEqual(client.get(f"/api/shop/sessions/{session_id}",
                                    headers=user_headers).status_code, 404)
        self.assertEqual(client.post(f"/api/shop/sessions/{session_id}/messages",
                                     json={"message": "电视"},
                                     headers=user_headers).status_code, 404)

        created = client.post("/api/shop/sessions", headers=user_headers).json()
        self.sessions.append(created["session_id"])
        self.assertEqual(created["user_id"], "demo-user")

    # ---------- ③ 场景配置 ----------
    def test_04_scenario_config_loads(self):
        loaded = scenarios.load_all(strict=True)
        self.assertEqual(set(loaded), {"baby", "elderly", "rental", "small_apartment"})
        for scenario in loaded.values():
            self.assertTrue(scenario["keywords"])
            for mapping in scenario["mappings"]:
                evidence = mapping["evidence"]
                self.assertTrue(evidence.get("source_doc"))
                self.assertIsInstance(evidence.get("page"), int)
                self.assertTrue(evidence.get("quote"))

    def test_05_bad_scenario_config_rejected(self):
        """出处对不上必须在启动前报错，而不是悄悄推荐。"""
        bad = textwrap.dedent(
            """
            id: bad_scene
            name: 坏配置
            covers: [refrigerator]
            keywords: [坏配置]
            mappings:
              - category: refrigerator
                dimension: 总容积
                param_name: total_volume
                prefer: high
                evidence:
                  source_doc: "BCD-188WF2"
                  page: 7
                  quote: "这句原文不存在XYZ"
            """
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.yaml"
            path.write_text(bad, encoding="utf-8")
            with self.assertRaises(scenarios.ScenarioConfigError) as caught:
                scenarios.load_all(directory=Path(tmp), strict=True, refresh=True)
            self.assertIn("找不到", str(caught.exception))
        # 临时目录会覆盖进程缓存，必须立刻恢复正式配置，避免影响后续用例。
        scenarios.load_all(refresh=True)

    def test_06_bad_param_key_rejected(self):
        """param_name 不在真实参数表里，同样拒绝。"""
        bad = textwrap.dedent(
            """
            id: bad_param
            name: 坏参数
            covers: [refrigerator]
            keywords: [坏参数]
            mappings:
              - category: refrigerator
                param_name: not_a_real_key
                prefer: high
                evidence:
                  source_doc: "BCD-188WF2"
                  page: 7
                  quote: "188L"
            """
        )
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "bad.yaml").write_text(bad, encoding="utf-8")
            with self.assertRaises(scenarios.ScenarioConfigError) as caught:
                scenarios.load_all(directory=Path(tmp), strict=True, refresh=True)
            self.assertIn("not_a_real_key", str(caught.exception))
        scenarios.load_all(refresh=True)

    # ---------- ④ 场景黄金问句 ----------
    def test_07_scenario_gold_queries(self):
        """12 条场景问句：场景命中、品类正确、候选非空。"""
        cases = [
            ("宝宝用的洗衣机", "baby", "washer"),
            ("母婴家庭冰箱", "baby", "refrigerator"),
            ("婴儿房空调", "baby", "air_conditioner"),
            ("老人看的电视，要大屏", "elderly", "tv"),
            ("给爸妈买冰箱，安静点", "elderly", "refrigerator"),
            ("长辈用的空调", "elderly", "air_conditioner"),
            ("独居老人洗衣机", "elderly", "washer"),
            ("租房用的冰箱", "rental", "refrigerator"),
            ("出租屋洗衣机", "rental", "washer"),
            ("小户型电视", "small_apartment", "tv"),
            ("小户型空调", "small_apartment", "air_conditioner"),
            ("租房过渡用空调", "rental", "air_conditioner"),
        ]
        for message, expected_scenario, expected_category in cases:
            with self.subTest(message=message):
                result = guide.guide(message, limit=3)
                constraints = result["constraints"]
                self.assertEqual(constraints["scenario"], expected_scenario)
                self.assertEqual(constraints["category"], expected_category)
                self.assertFalse(result["refused"], result["reply"])
                self.assertGreater(len(result["candidates"]), 0)
                # 场景摘要要带偏好与出处，前端才有东西可展示。
                self.assertEqual(result["scenario"]["id"], expected_scenario)
                self.assertTrue(result["scenario"]["preferences"])

    def test_08_scenario_scoring_has_evidence(self):
        result = guide.guide("宝宝用的洗衣机", limit=3)
        top = result["candidates"][0]
        self.assertGreater(top["scenario_score"], 0)
        fit = top["scenario_fit"][0]
        self.assertEqual(fit["scenario"], "baby")
        self.assertTrue(fit["evidence"]["quote"])
        self.assertIn("scenario_score", top)

    def test_09_scenario_does_not_filter(self):
        """场景只改排序：命中场景与不命中场景的 matched_total 必须一致。"""
        plain = guide.guide("洗衣机", limit=3)
        scened = guide.guide("宝宝用的洗衣机", limit=3)
        self.assertIsNone(plain["constraints"]["scenario"])
        self.assertEqual(plain["matched_total"], scened["matched_total"])
        # 洗衣机总量随目录扩容变化，与库内在售 SKU 数比对，不再写死 7。
        self.assertEqual(plain["matched_total"], db_one(
            "SELECT count(*) FROM shop_sku WHERE category_id='washer' "
            "AND status='on_sale'")[0])

    # ---------- ⑤ 否定 ----------
    def test_10_negation_energy_level_reduces_candidates(self):
        baseline = guide.guide("冰箱", limit=3)
        negated = guide.guide("不要二级能效的冰箱", limit=3)
        self.assertEqual(negated["constraints"]["excluded_energy_levels"], ["二级"])
        self.assertEqual(negated["constraints"]["category"], "refrigerator")
        self.assertLess(negated["matched_total"], baseline["matched_total"])
        # 回复里要能看出排除了什么，用户才知道候选为什么变少。
        self.assertIn("排除二级能效", negated["reply"])

        ac_base = guide.guide("空调", limit=3)
        ac_neg = guide.guide("不要一级能效的空调", limit=3)
        self.assertEqual(ac_neg["constraints"]["excluded_energy_levels"], ["一级"])
        self.assertLess(ac_neg["matched_total"], ac_base["matched_total"])

    def test_11_negation_category_switches_primary(self):
        result = guide.guide("不要冰箱，要洗衣机", limit=3)
        self.assertEqual(result["constraints"]["category"], "washer")
        self.assertEqual(result["constraints"]["excluded_categories"], ["refrigerator"])
        self.assertEqual(result["constraints"]["excluded_category_names"], ["冰箱"])
        self.assertFalse(result["refused"])

    def test_12_negation_complex_clause_abandoned_with_warning(self):
        """一个否定片段里出现两个品类：放弃否定并明说，不猜作用域。"""
        result = guide.guide("不要一级能效的空调和冰箱", limit=3)
        constraints = result["constraints"]
        self.assertEqual(constraints["excluded_energy_levels"], [])
        self.assertEqual(constraints["excluded_categories"], [])
        self.assertIn("没理解你的排除条件", constraints["negation_warning"])
        self.assertIn("没理解你的排除条件", result["reply"])

    def test_13_negation_unknown_dimension_not_silent(self):
        """品牌/颜色没有正向解析，否定也不执行，但必须提示。"""
        result = guide.guide("不要红色冰箱", limit=3)
        constraints = result["constraints"]
        self.assertEqual(constraints["excluded_categories"], [])
        self.assertEqual(constraints["category"], "refrigerator")
        self.assertIn("没理解你的排除条件", result["reply"])

    # ---------- ⑥ 放宽重试 ----------
    def test_14_relaxation_click_retry(self):
        session_id = self.new_session()
        first = self.turn(session_id, "75寸电视，预算 5600")
        self.assertTrue(first["refused"])
        self.assertTrue(first["relaxations"])
        budget_tip = next(tip for tip in first["relaxations"]
                          if tip["topic"] == "budget")
        self.assertTrue(budget_tip["value"])

        second = self.turn(session_id, budget_tip["value"])
        self.assertFalse(second["refused"], second["reply"])
        self.assertGreater(len(second["candidates"]), 0)
        for candidate in second["candidates"]:
            self.assertLessEqual(int(candidate["price"]["sale"]), 6700)

    def test_15_stock_cancel_phrase(self):
        session_id = self.new_session()
        self.turn(session_id, "冰箱")
        on = self.turn(session_id, "只看有货")
        self.assertTrue(on["constraints"]["in_stock"])
        off = self.turn(session_id, "有货没货都行")
        self.assertFalse(off["constraints"]["in_stock"])

    # ---------- ⑦ 多意图 ----------
    def test_16_multi_intent_note(self):
        detected = multi_intent.analyze("75寸电视 还有这个多少钱")
        self.assertIsNotNone(detected)
        self.assertEqual(detected["primary"], "75寸电视")
        self.assertIn("这个多少钱", detected["ignored"])
        # 补充条件不能被误判成第二意图。
        self.assertIsNone(multi_intent.analyze("75寸电视，还有预算 5000"))

        result = guide.guide("75寸电视 还有这个多少钱", limit=3)
        self.assertEqual(result["constraints"]["category"], "tv")
        self.assertIn("需要我单独回答吗", result["reply"])
        # 多意图不拆分：只返回一个品类的候选。
        self.assertTrue(all(c["category_id"] == "tv" for c in result["candidates"]))

    # ---------- ⑧ 工具层品类 ----------
    def test_17_toolkit_accepts_smart_lock(self):
        self.assertIn("smart_lock", toolkit.category_ids())
        result = toolkit.run_tool("search_products", {"category_id": "smart_lock"})
        self.assertGreaterEqual(result["total_in_category"], 0)
        # P4 时智能门锁还没有在售 SKU，只能断言空列表；目录扩容后已有门锁在售，
        # 因此改为「有在售就必须返回同品类候选」，不再锁死空结果。
        self.assertTrue(all(c["category_id"] == "smart_lock"
                            for c in result["candidates"]))
        if result["total_in_category"]:
            self.assertGreater(len(result["candidates"]), 0)
        # 配置外的品类仍在 Pydantic 层被拒绝。
        from pydantic import ValidationError
        with self.assertRaises(ValidationError):
            toolkit.run_tool("search_products", {"category_id": "toaster"})

    # ---------- ⑨ 只读边界 ----------
    def test_18_knowledge_tables_untouched(self):
        before = knowledge_counts()
        guide.guide("宝宝用的洗衣机", limit=3)
        guide.guide("不要二级能效的冰箱", limit=3)
        guide.guide("小户型空调", limit=3)
        session_id = self.new_session()
        self.turn(session_id, "老人看的电视")
        identity.ensure_demo_profiles()
        self.assertEqual(before, knowledge_counts())


if __name__ == "__main__":
    unittest.main(verbosity=2)
