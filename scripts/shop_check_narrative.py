#!/usr/bin/env python3
"""有依据生成层回归：模型改写、逐项校验与失败回退。

覆盖 docs/30 的验收点：
  ① 数字归一：千分位、小数都能正确比较；
  ② 售后候选句：按句切分、去重、丢掉过短/过长句；
  ③ 导购改写：合法回复被采用；编造型号、编造价格、编造页码、
     承诺词、模型报错 → 一律返回 None（调用方回退模板）；
  ④ 售后步骤：合法挑选被采用；非法编号、危险动作词、「找热线」句、
     原文没有的数字、非法 JSON → 一律回退原文；
  ⑤ 集成（导购）：meta.source=llm 时才调模型；规则模式零调用；
  ⑥ 集成（售后）：mode=llm 时步骤带 rewritten 与原始句；
     mode=rule 与红线分支永不调用模型。

跑法：
    /Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3 scripts/shop_check_narrative.py

所有模型调用都被替换成假实现，不需要网络与 API key；
脚本只创建自己的售后会话，结束时删除。
"""

from __future__ import annotations

import json
import sys
import unittest
import uuid
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from fastapi.testclient import TestClient  # noqa: E402

from tclkb.serve.app import create_app  # noqa: E402
from tclkb.shop import guide, narrative  # noqa: E402
from tclkb.storage import pg  # noqa: E402

# 演示身份：demo-user 名下有 55T7E（电视）设备档案，售后流程可走通。
USER = "demo-user"


def fake_chat(reply: str):
    """返回一个固定回复的假模型，签名与 narrative._chat 一致。"""

    def _fake(system: str, user: str, *, json_mode: bool,
              temperature: float, max_tokens: int, timeout: float) -> str:
        """忽略入参，直接返回预设文本（可以是非 JSON 的坏数据）。"""
        return reply

    return _fake


def guide_result() -> dict:
    """构造一份最小的导购结果，字段与 ``guide._respond`` 的输出一致。"""
    return {
        "mode": "recommend",
        "refused": False,
        "constraints": {
            "category": "tv", "category_name": "电视",
            "budget": {"min": None, "max": None, "raw": "", "is_mock": True},
            "slots": [],
        },
        "candidates": [{
            "model": "75T7E",
            "display_model": "75T7E",
            "title": "TCL 75T7E 电视",
            "price": {"sale": 4999.0, "is_mock": True},
            "stock": {"available": 12, "in_stock": True},
            "reasons": [],
            "facts": [{
                "name": "屏幕尺寸", "value": "75 英寸",
                "source": {"doc_title": "75T7E 说明书", "page": 6,
                           "open_url": "https://example.com/doc/75t7e"},
            }],
        }],
        "relaxations": [],
        "trace": [{"tool": "search_products", "result": {"total_in_category": 5}}],
    }


# 说明书片段：三句都是可执行/转人工，用于验证「挑选」逻辑。
STEP_SOURCES = [{
    "doc_title": "55T7E 使用说明书",
    "page": 24,
    "text": ("请检查电源线是否插紧。请确认信号线连接牢固。"
             "若频繁出现请联系服务中心。"),
    "open_url": "https://example.com/doc/55t7e#24",
}]


class NarrativeUnitChecks(unittest.TestCase):
    """不依赖数据库的纯函数校验。"""

    def setUp(self) -> None:
        """保存原始 _chat，测试里按需替换。"""
        self._original_chat = narrative._chat

    def tearDown(self) -> None:
        """恢复原始 _chat，避免污染其它用例。"""
        narrative._chat = self._original_chat

    # ---------- ①② 基础工具 ----------

    def test_01_numbers_normalized(self):
        """千分位与小数都归一成可比较的文本。"""
        self.assertEqual(narrative._numbers_in("¥4,999.50 和 12"), {"4999.5", "12"})
        self.assertEqual(narrative._numbers_in("没有数字"), set())

    def test_02_step_candidates(self):
        """按句切分、保留出处，过短句被丢掉。"""
        sources = [{"doc_title": "说明书", "page": 3, "open_url": "u",
                    "text": "好的。请检查电源线是否插紧。请确认信号线连接牢固。"}]
        candidates = narrative.build_step_candidates(sources)
        self.assertEqual([item["id"] for item in candidates], [1, 2])
        self.assertEqual(candidates[0]["text"], "请检查电源线是否插紧")
        self.assertEqual(candidates[0]["page"], 3)

    # ---------- ③ 导购改写 ----------

    def test_03_guide_reply_accepted(self):
        """只用证据里的数字与型号 → 采用。"""
        reply = ("在 5 个在售电视里，75T7E 现价 ¥4,999，屏幕 75 英寸"
                 "（《75T7E 说明书》第 6 页）。")
        narrative._chat = fake_chat(reply)
        composed = narrative.compose_guide_reply(
            message="55 寸电视", result=guide_result(), scenario=None, extras=[])
        self.assertEqual(composed, reply)

    def test_04_guide_reply_unknown_model(self):
        """编造型号 → 拒绝。"""
        narrative._chat = fake_chat("还可以看看 85Q10K，价格也很合适，值得考虑一下。")
        self.assertIsNone(narrative.compose_guide_reply(
            message="55 寸电视", result=guide_result(), scenario=None, extras=[]))

    def test_05_guide_reply_fabricated_price(self):
        """编造价格 → 拒绝。"""
        narrative._chat = fake_chat("75T7E 现在只要 ¥2,999，性价比很高，可以考虑。")
        self.assertIsNone(narrative.compose_guide_reply(
            message="55 寸电视", result=guide_result(), scenario=None, extras=[]))

    def test_06_guide_reply_forbidden_claim(self):
        """承诺词 → 拒绝。"""
        narrative._chat = fake_chat("75T7E 我保证能满足你的需求，价格是 ¥4,999。")
        self.assertIsNone(narrative.compose_guide_reply(
            message="55 寸电视", result=guide_result(), scenario=None, extras=[]))

    def test_07_guide_reply_page_mismatch(self):
        """引用证据里不存在的页码 → 拒绝。"""
        narrative._chat = fake_chat("75T7E 的参数写在《75T7E 说明书》第 9 页，价格 ¥4,999。")
        self.assertIsNone(narrative.compose_guide_reply(
            message="55 寸电视", result=guide_result(), scenario=None, extras=[]))

    def test_08_guide_reply_llm_error(self):
        """模型报错 → 返回 None，由调用方回退模板。"""

        def boom(*args, **kwargs):
            """模拟网络/密钥错误。"""
            raise RuntimeError("model down")

        narrative._chat = boom
        self.assertIsNone(narrative.compose_guide_reply(
            message="55 寸电视", result=guide_result(), scenario=None, extras=[]))

    # ---------- ④ 售后步骤 ----------

    def test_09_steps_accepted(self):
        """合法挑选 → 带改写标记与原始句。"""
        payload = {"steps": [
            {"candidate_id": 1, "text": "检查电源线是否插紧"},
            {"candidate_id": 2, "text": "确认信号线连接牢固"},
        ]}
        narrative._chat = fake_chat(json.dumps(payload, ensure_ascii=False))
        steps = narrative.compose_aftersales_steps(
            model="55T7E", symptom="黑屏", sources=STEP_SOURCES)
        self.assertEqual(len(steps), 2)
        self.assertTrue(steps[0]["rewritten"])
        self.assertEqual(steps[0]["original_text"], "请检查电源线是否插紧")
        self.assertEqual(steps[0]["source"]["page"], 24)
        self.assertEqual(steps[1]["index"], 2)

    def test_10_steps_bad_candidate_id(self):
        """不存在的候选编号 → 整轮回退（None）。"""
        payload = {"steps": [{"candidate_id": 99, "text": "检查电源线是否插紧"}]}
        narrative._chat = fake_chat(json.dumps(payload, ensure_ascii=False))
        self.assertIsNone(narrative.compose_aftersales_steps(
            model="55T7E", symptom="黑屏", sources=STEP_SOURCES))

    def test_11_steps_dangerous_word(self):
        """出现拆机/外壳等危险动作 → 拒绝。"""
        payload = {"steps": [{"candidate_id": 1, "text": "拆开外壳检查电源线"}]}
        narrative._chat = fake_chat(json.dumps(payload, ensure_ascii=False))
        self.assertIsNone(narrative.compose_aftersales_steps(
            model="55T7E", symptom="黑屏", sources=STEP_SOURCES))

    def test_12_steps_fabricated_number(self):
        """原文没有的时长/数值 → 拒绝。"""
        payload = {"steps": [{"candidate_id": 1, "text": "等待 30 分钟后再检查电源线"}]}
        narrative._chat = fake_chat(json.dumps(payload, ensure_ascii=False))
        self.assertIsNone(narrative.compose_aftersales_steps(
            model="55T7E", symptom="黑屏", sources=STEP_SOURCES))

    def test_13_steps_hotline_rejected(self):
        """「找服务中心」不是可执行步骤 → 拒绝。"""
        payload = {"steps": [{"candidate_id": 3, "text": "请联系服务中心处理"}]}
        narrative._chat = fake_chat(json.dumps(payload, ensure_ascii=False))
        self.assertIsNone(narrative.compose_aftersales_steps(
            model="55T7E", symptom="黑屏", sources=STEP_SOURCES))

    def test_14_steps_invalid_json(self):
        """非法 JSON → 返回 None。"""
        narrative._chat = fake_chat("这不是 JSON")
        self.assertIsNone(narrative.compose_aftersales_steps(
            model="55T7E", symptom="黑屏", sources=STEP_SOURCES))

    def test_15_steps_cap_three(self):
        """模型给 4 步时只保留前 3 步。"""
        sources = [{"doc_title": "说明书", "page": 1, "open_url": "u",
                    "text": "检查电源插头。检查信号线缆。检查接口插针。检查遥控器电池。"}]
        payload = {"steps": [
            {"candidate_id": index, "text": text}
            for index, text in enumerate(
                ["检查电源插头", "检查信号线缆", "检查接口插针", "检查遥控器电池"], start=1)
        ]}
        narrative._chat = fake_chat(json.dumps(payload, ensure_ascii=False))
        steps = narrative.compose_aftersales_steps(
            model="55T7E", symptom="黑屏", sources=sources)
        self.assertEqual(len(steps), 3)


class NarrativeIntegrationChecks(unittest.TestCase):
    """接数据库的集成校验：导购 respond 与售后 HTTP 全链路。"""

    @classmethod
    def setUpClass(cls) -> None:
        """加载环境变量、建客户端，并记录测试会话便于清理。"""
        pg.load_env()
        cls.client = TestClient(create_app())
        cls.prefix = f"gentest-{uuid.uuid4().hex[:8]}"
        cls.sessions: list[str] = []

    @classmethod
    def tearDownClass(cls) -> None:
        """删除本脚本创建的售后会话（消息随会话级联删除）。"""
        with pg.connect() as conn, conn.cursor() as cur:
            if cls.sessions:
                cur.execute("DELETE FROM conv_session WHERE id = ANY(%s)",
                            (cls.sessions,))

    def setUp(self) -> None:
        """保存原始 _chat，测试里按需替换。"""
        self._original_chat = narrative._chat

    def tearDown(self) -> None:
        """恢复原始 _chat。"""
        narrative._chat = self._original_chat

    def _headers(self) -> dict:
        """用脚本独立身份访问，避免影响 demo-user 的历史会话。"""
        return {"X-Demo-User": f"{self.prefix}-user"}

    def _new_session(self) -> str:
        """新建售后会话并登记清理。"""
        created = self.client.post("/api/shop/aftersales/sessions",
                                   headers=self._headers())
        self.assertEqual(created.status_code, 201)
        session_id = created.json()["session_id"]
        self.__class__.sessions.append(session_id)
        return session_id

    def test_20_guide_compose_when_llm(self):
        """meta.source=llm → 用模型正文，并清掉模板追问。"""
        narrative._chat = fake_chat(
            "在售电视里筛出 3 个候选，型号、价格和参数都出自产品资料。")
        result = guide.respond(
            guide.parse_constraints("55 寸电视"), "55 寸电视", 3,
            {"source": "llm", "mode": "llm", "fallback": False, "reason": ""})
        self.assertEqual(result["compose"], "llm")
        self.assertTrue(result["reply"].startswith("在售电视里筛出 3 个候选"))
        self.assertEqual(result["next_question"], "")

    def test_21_guide_rule_mode_never_calls_model(self):
        """meta.source=rule → 不调用模型，保持模板原文。"""

        def boom(*args, **kwargs):
            """被调用即说明规则路径错误地联网了。"""
            raise AssertionError("规则模式不应调用模型")

        narrative._chat = boom
        result = guide.respond(
            guide.parse_constraints("55 寸电视"), "55 寸电视", 3,
            {"source": "rule", "mode": "rule", "fallback": False, "reason": ""})
        self.assertEqual(result["compose"], "template")
        self.assertIn("筛出", result["reply"])

    def test_22_aftersales_llm_steps(self):
        """mode=llm → 步骤来自模型挑选，但出处仍是说明书。"""
        session_id = self._new_session()
        headers = self._headers()
        self.client.post(f"/api/shop/aftersales/sessions/{session_id}/messages",
                         headers=headers, json={"message": "55T7E", "mode": "llm"})

        def pick_steps(system: str, user: str, **kwargs) -> str:
            """从提示词里拿候选编号，返回前两条的改写。"""
            payload = json.loads(user)
            ids = [item["id"] for item in payload["candidates"]][:2]
            steps = [{"candidate_id": cid, "text": text}
                     for cid, text in zip(ids, ["检查电源与信号连接", "重新开机观察现象"])]
            return json.dumps({"steps": steps}, ensure_ascii=False)

        narrative._chat = pick_steps
        turn = self.client.post(
            f"/api/shop/aftersales/sessions/{session_id}/messages",
            headers=headers, json={"message": "电视黑屏了", "mode": "llm"}).json()
        self.assertEqual(turn["kind"], "troubleshoot")
        self.assertEqual(turn["compose"], "llm")
        self.assertTrue(all(step.get("rewritten") for step in turn["steps"]))
        for step in turn["steps"]:
            self.assertTrue(step["source"].get("doc_title"))
            self.assertTrue(step["source"].get("page"))
        self.assertIn("模型从说明书原文中挑选整理", turn["reply"])

    def test_23_aftersales_falls_back_to_rule(self):
        """模型给坏数据 → 回退原文步骤，compose=rule。"""
        session_id = self._new_session()
        headers = self._headers()
        self.client.post(f"/api/shop/aftersales/sessions/{session_id}/messages",
                         headers=headers, json={"message": "55T7E", "mode": "llm"})
        narrative._chat = fake_chat("坏掉的输出")
        turn = self.client.post(
            f"/api/shop/aftersales/sessions/{session_id}/messages",
            headers=headers, json={"message": "电视黑屏了", "mode": "llm"}).json()
        self.assertEqual(turn["kind"], "troubleshoot")
        self.assertEqual(turn["compose"], "rule")
        self.assertTrue(all(not step.get("rewritten") for step in turn["steps"]))
        self.assertIn("全部来自说明书原文", turn["reply"])

    def test_24_redline_never_calls_model(self):
        """红线命中 → 固定话术，不触发模型。"""

        def boom(*args, **kwargs):
            """被调用即说明红线路径错误地联网了。"""
            raise AssertionError("红线不应调用模型")

        narrative._chat = boom
        session_id = self._new_session()
        turn = self.client.post(
            f"/api/shop/aftersales/sessions/{session_id}/messages",
            headers=self._headers(),
            json={"message": "我想拆开外壳看看", "mode": "llm"}).json()
        self.assertEqual(turn["kind"], "redline")
        self.assertEqual(turn["steps"], [])

    def test_25_aftersales_rule_mode_never_calls_model(self):
        """mode=rule（默认）→ 排障步骤不触发模型。"""
        session_id = self._new_session()
        headers = self._headers()
        self.client.post(f"/api/shop/aftersales/sessions/{session_id}/messages",
                         headers=headers, json={"message": "55T7E"})

        def boom(*args, **kwargs):
            """被调用即说明原文模式错误地联网了。"""
            raise AssertionError("rule 模式不应调用模型")

        narrative._chat = boom
        turn = self.client.post(
            f"/api/shop/aftersales/sessions/{session_id}/messages",
            headers=headers, json={"message": "电视黑屏了"}).json()
        self.assertEqual(turn["kind"], "troubleshoot")
        self.assertEqual(turn["compose"], "rule")
        self.assertTrue(turn["steps"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
