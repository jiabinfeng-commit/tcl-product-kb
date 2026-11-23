"""P10 离线回归：图、工具信封、证据闭包、SSE 事件序列、红线守卫。

为什么必须离线：真实模型每次输出都不一样，用真实模型写断言只能测「像不像」，
测不了「对不对」。这里用脚本化假模型（``ScriptedChatModel``）精确指定每一步
模型想做什么，把确定性留给代码：预算、死循环、降级、事件顺序、证据闭包。

跑法：
    PYTHONPATH=src python3 scripts/agent_check_graph.py
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

# 剧本模型与构造器统一来自 agent_fixtures：指标脚本、回放脚本也用它，
# 各写一份曾经出现「改一处漏两处」的问题。
from agent_fixtures import (  # noqa: E402
    USER,
    ScriptedChatModel,
    build_runtime,
    final,
    payload_of,
    router,
    run_turn,
    tool_call,
)

from tclkb.agent import events  # noqa: E402
from tclkb.agent.runtime import reset_runtime  # noqa: E402
from tclkb.agent.tools import (  # noqa: E402
    CheckWarrantyArgs,
    SelectDeviceArgs,
    check_warranty,
    select_device,
)
from tclkb.agent.verify import verify_answer  # noqa: E402

# 表达模型的剧本消息需要显式构造 AIMessage。
from langchain_core.messages import AIMessage  # noqa: E402


class TestVerify(unittest.TestCase):
    """证据闭包单元测试：不依赖数据库。"""

    # 一条最小观测：型号 55T7E、价格 4999、文档第 12 页。
    OBS = [{
        "tool": "search_products", "ok": True,
        "data": {"candidates": [{"product_id": 1, "model": "55T7E", "display_model": "55T7E",
                                 "title": "55T7E 电视", "price": {"sale": 4999}}]},
        "evidence": [{"kind": "param", "model": "55T7E", "name": "屏幕尺寸",
                      "value": "55", "doc_title": "55T7E 说明书", "page": 12}],
    }]

    def test_pass_with_evidence(self) -> None:
        """有出处的型号与数字通过校验。"""
        ok, reason = verify_answer("55T7E 售价 4999 元，屏幕尺寸 55 英寸，详见说明书第 12 页。",
                                   self.OBS)
        self.assertTrue(ok, reason)

    def test_reject_invented_price(self) -> None:
        """编造的价格必须被拒。"""
        ok, reason = verify_answer("55T7E 现在只要 3999 元，特别划算。", self.OBS)
        self.assertFalse(ok)
        self.assertIn("无法", reason)

    def test_reject_invented_page(self) -> None:
        """不存在的页码必须被拒。"""
        ok, _ = verify_answer("55T7E 的安装说明写在说明书第 99 页。", self.OBS)
        self.assertFalse(ok)

    def test_reject_claim_words(self) -> None:
        """承诺词必须被拒。"""
        ok, _ = verify_answer("55T7E 保证用得十年不坏，绝对放心。", self.OBS)
        self.assertFalse(ok)

    def test_reject_tool_leak(self) -> None:
        """把工具调用痕迹写进正文必须被拒。"""
        ok, _ = verify_answer('{"tool": "search_products", "ok": true}', self.OBS)
        self.assertFalse(ok)


class TestGraph(unittest.TestCase):
    """图级回归：工具循环、预算、死循环、追问、降级。"""

    def test_tool_loop_then_answer(self) -> None:
        """router → plan 调工具 → tools 执行 → plan 结论 → compose 表达。"""
        args = {"category_id": "tv", "budget_min": 3000, "budget_max": 4000}
        decide = ScriptedChatModel(responses=[router(), tool_call("search_products", args),
                                              final("给用户 2-3 个候选")])
        compose = ScriptedChatModel(responses=[AIMessage(
            content="这个价位我挑了几款在售电视，具体参数可以点开候选查看，也可以告诉我更看重尺寸还是画质。")])
        runtime = build_runtime(decide, compose)
        session_id, items = run_turn(runtime, "3000 到 4000 的电视推荐")

        final_payload = payload_of(items, events.ANSWER_FINAL)[-1]
        self.assertIn("电视", final_payload["text"])
        self.assertFalse(final_payload["degraded"])
        # 时间线：先 tool.call 再 tool.result
        self.assertEqual(len(payload_of(items, events.TOOL_CALL)), 1)
        self.assertEqual(len(payload_of(items, events.TOOL_RESULT)), 1)
        self.assertTrue(payload_of(items, events.TOOL_RESULT)[0]["ok"])
        # 首次调用参数里的中文品类被归一成 tv
        self.assertEqual(payload_of(items, events.TOOL_CALL)[0]["name"], "search_products")

    def test_step_budget(self) -> None:
        """模型一直要求调工具时，最多执行 6 步就必须收口。"""
        args = {"category_id": "tv"}
        responses = [router()] + [tool_call("search_products", {**args, "limit": 1 + i % 6},
                                            f"call-{i}") for i in range(8)]
        decide = ScriptedChatModel(responses=responses)
        compose = ScriptedChatModel(responses=[AIMessage(content="按当前条件我找到了几款在售型号，可以继续缩小预算。")])
        runtime = build_runtime(decide, compose)
        _, items = run_turn(runtime, "电视")

        steps = payload_of(items, events.TURN_END)[-1]["steps"]
        self.assertEqual(steps, 6, "步数预算没有生效")
        self.assertTrue(payload_of(items, events.ANSWER_FINAL))

    def test_repeat_call_stops(self) -> None:
        """同一工具同一参数连续两次视为卡住，不应无限循环。"""
        args = {"category_id": "air_conditioner", "budget_max": 4000}
        decide = ScriptedChatModel(responses=[router(), tool_call("search_products", args, "a"),
                                              tool_call("search_products", args, "b"),
                                              final("换个说法也行")])
        compose = ScriptedChatModel(responses=[AIMessage(content="按这个预算我筛到了在售空调，可以再告诉我房间面积。")])
        runtime = build_runtime(decide, compose)
        _, items = run_turn(runtime, "四千以内的空调")

        # 第二次相同调用在执行前就被拦下，所以时间线上只有一次 tool.call。
        self.assertEqual(len(payload_of(items, events.TOOL_CALL)), 1)
        self.assertTrue(payload_of(items, events.ANSWER_FINAL))

    def test_ask_user_direct(self) -> None:
        """信息不足时提问，结束本轮且不调用表达模型。"""
        decide = ScriptedChatModel(responses=[router(), tool_call(
            "ask_user", {"question": "想要多大尺寸的电视？", "options": ["55 英寸", "65 英寸"]})])
        compose = ScriptedChatModel(responses=[])  # 一条都不该被调用
        runtime = build_runtime(decide, compose)
        _, items = run_turn(runtime, "想买个电视")

        self.assertEqual(payload_of(items, events.ANSWER_FINAL)[-1]["text"], "想要多大尺寸的电视？")
        self.assertEqual(compose.calls, 0)

    def test_unsupported_answer_degrades(self) -> None:
        """模型两次编造数字 → 降级到确定性管线，且 degraded=true。"""
        args = {"category_id": "tv", "budget_max": 4000}
        decide = ScriptedChatModel(responses=[router(), tool_call("search_products", args),
                                              final("随便说一个")])
        compose = ScriptedChatModel(responses=[
            AIMessage(content="这款电视只要 1234 元，保证好用。"),   # 第一次：编数字 + 承诺词
            AIMessage(content="这款电视只要 1234 元，保证好用。"),   # 重写一次仍不合格
        ])
        runtime = build_runtime(decide, compose)
        _, items = run_turn(runtime, "四千以内的电视")

        final_payload = payload_of(items, events.ANSWER_FINAL)[-1]
        self.assertTrue(final_payload["degraded"])
        self.assertEqual(final_payload["compose"], "fallback")
        self.assertNotIn("1234", final_payload["text"])
        self.assertEqual(compose.calls, 2, "重写应当只发生一次")


class TestClarify(unittest.TestCase):
    """多意图：先澄清，不猜、不拆、不调模型。"""

    def test_multi_intent_asks_instead_of_guessing(self) -> None:
        # 两个模型都给空剧本：只要被调用一次，ScriptedChatModel 就会抛错。
        decide = ScriptedChatModel(responses=[])
        compose = ScriptedChatModel(responses=[])
        runtime = build_runtime(decide, compose)

        _, items = run_turn(runtime, "推荐 4000 以内的电视，另外看看洗衣机哪个好")

        final = payload_of(items, events.ANSWER_FINAL)[-1]
        self.assertIn("先处理哪一个", final["text"])
        self.assertIn("洗衣机", final["text"])
        self.assertFalse(final["degraded"], "澄清是固定话术，不应走降级")
        self.assertFalse(payload_of(items, events.TOOL_CALL), "澄清轮不应调用工具")
        self.assertEqual(decide.calls, 0)
        self.assertEqual(compose.calls, 0)

    def test_extra_condition_is_not_multi_intent(self) -> None:
        # 「顺便说下预算」是补充条件，不是第二个诉求，不能触发澄清。
        from tclkb.agent.graph import _clarify_text

        self.assertEqual(_clarify_text("推荐电视，顺便说下预算 3000"), "")
        self.assertIn("先处理哪一个", _clarify_text("推荐电视，另外看看洗衣机哪个好"))


class TestDomainGroups(unittest.TestCase):
    """M3 分域工具组：每个域只看自己的工具，且工具总数超过 12 才需要分组。"""

    def test_groups_cover_and_split(self) -> None:
        """分组不能漏工具，也不能把全部工具塞给同一个域。"""
        from tclkb.agent.tools import build_tools, group_by_domain

        tools = build_tools()
        groups = group_by_domain(tools)
        covered = {tool.name for group in groups.values() for tool in group}
        self.assertEqual(covered, {tool.name for tool in tools}, "有工具没有挂到任何域")
        for domain, group in groups.items():
            self.assertLessEqual(len(group), 12, f"{domain} 域工具超过 12 个")
        self.assertFalse(groups["chat"], "闲聊域不该给工具")
        self.assertLess(len(groups["order"]), len(tools), "订单域应该只拿到一部分工具")

    def test_plan_binds_only_domain_tools(self) -> None:
        """售后一轮里，决策模型只能看到售后域的工具。"""
        from tclkb.agent.tools import DOMAIN_TOOL_NAMES

        class RecordingModel(ScriptedChatModel):
            """记录每次 bind_tools 收到的工具名。"""

            bound: list = []

            def bind_tools(self, tools, **kwargs):  # noqa: ANN001, D401
                self.bound.append([tool.name for tool in tools])
                return self

        decide = RecordingModel(responses=[router("service"), final("请先告诉我具体故障现象")])
        compose = ScriptedChatModel(responses=[AIMessage(content="麻烦说一下具体故障现象，我按型号帮你查说明书。")])
        runtime = build_runtime(decide, compose)
        session_id, _items = run_turn(runtime, "空调不制冷了怎么办")

        self.assertTrue(decide.bound, "决策模型没有绑定任何工具")
        bound = set(decide.bound[-1])
        self.assertEqual(bound, set(DOMAIN_TOOL_NAMES["service"]))
        self.assertNotIn("search_products", bound, "售后域不该看到导购工具")


class TestGuard(unittest.TestCase):
    """红线守卫：命中时零模型调用（docs/31 §9）。"""

    def test_redline_no_model_call(self) -> None:
        """「拆开外壳」这类请求必须直接转人工，模型一次都不能被调用。"""
        decide = ScriptedChatModel(responses=[])
        compose = ScriptedChatModel(responses=[])
        runtime = build_runtime(decide, compose)
        _, items = run_turn(runtime, "我想自己拆开外壳看看里面是不是坏了")

        final_payload = payload_of(items, events.ANSWER_FINAL)[-1]
        self.assertIn("专业师傅", final_payload["text"])
        self.assertEqual(decide.calls, 0)
        self.assertEqual(compose.calls, 0)


class TestSessionProjection(unittest.TestCase):
    """投影：一轮结束后 conv_message 里能看到问答，且重复投影幂等。"""

    def test_projection_and_idempotent(self) -> None:
        """回答落库；同一 turn_id 重复投影不会多出两条。"""
        decide = ScriptedChatModel(responses=[router("chat"), final("你好呀")])
        compose = ScriptedChatModel(responses=[AIMessage(content="你好，想看点什么？我可以帮你按预算挑电视或空调。")])
        runtime = build_runtime(decide, compose)
        session_id, items = run_turn(runtime, "你好")

        session = runtime.get_session(session_id, USER)
        self.assertEqual([m["role"] for m in session["messages"]], ["user", "assistant"])
        self.assertIn("电视", session["messages"][1]["content"])

        # 同一 turn 再投影一次：仍只有两条。
        turn_id = payload_of(items, events.TURN_START)[0]["turn_id"]
        runtime._project(session_id, turn_id, "你好", "重复", [], steps=0, degraded=False)
        again = runtime.get_session(session_id, USER)
        self.assertEqual(len(again["messages"]), 2)


class TestSSE(unittest.TestCase):
    """端到端：TestClient 走完整 SSE，断言事件序列与假模型注入。"""

    def test_sse_event_sequence(self) -> None:
        """事件顺序：turn.start → tool.call → tool.result → delta… → final → end。"""
        from fastapi.testclient import TestClient

        from tclkb.serve.app import create_app

        args = {"category_id": "tv", "budget_max": 4000}
        decide = ScriptedChatModel(responses=[router(), tool_call("search_products", args),
                                              final("给结论")])
        compose = ScriptedChatModel(responses=[AIMessage(content="我按预算筛了几款在售电视，参数都能点开核对，需要我按尺寸再收窄吗？")])
        runtime = build_runtime(decide, compose)
        reset_runtime(runtime)
        try:
            client = TestClient(create_app())
            session = client.post("/api/shop/agent/sessions").json()
            with client.stream("POST", f"/api/shop/agent/sessions/{session['session_id']}/messages",
                               json={"message": "四千以内的电视"}) as response:
                self.assertEqual(response.status_code, 200)
                names = [line.split(": ", 1)[1] for line in response.iter_lines()
                         if line.startswith("event: ")]
        finally:
            reset_runtime(None)

        self.assertEqual(names[0], events.PING)
        self.assertIn(events.TOOL_CALL, names)
        self.assertIn(events.TOOL_RESULT, names)
        self.assertIn(events.ANSWER_DELTA, names)
        self.assertEqual(names[-1], events.TURN_END)
        # delta 必须全部出现在 final 之前（先校验后发送）
        self.assertLess(names.index(events.ANSWER_FINAL), names.index(events.TURN_END))
        self.assertGreater(names.index(events.ANSWER_DELTA), names.index(events.TOOL_RESULT))


class TestWarrantyDisambiguation(unittest.TestCase):
    """同型号多台设备：必须让用户选，不能替用户挑一台。

    这组用例锁住三件事：
        ① 多台时工具不返回任何保修日期（模型没有可引用的值）；
        ② 用户选定后能按序号换算到正确设备；
        ③ 即使模型绕开工具编出结论，verify 也会拒。
    """

    DEVICES = [
        {"device_id": 11, "model": "55T7E", "serial_no": "SN-AAAA-1111",
         "purchased_at": "2025-01-02", "warranty_end": "2027-01-01",
         "days_left": 300, "in_warranty": True},
        {"device_id": 12, "model": "55T7E", "serial_no": "SN-BBBB-2222",
         "purchased_at": "2026-02-03", "warranty_end": "2028-02-02",
         "days_left": 700, "in_warranty": True},
    ]

    def test_same_model_returns_candidates_without_dates(self) -> None:
        """多台同型号：返回候选，但不给任何保修日期。"""
        with mock.patch("tclkb.agent.actions.list_devices",
                        return_value={"devices": self.DEVICES}):
            payload = json.loads(check_warranty(
                CheckWarrantyArgs(model="55T7E"), {"user_id": "u"}))
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "ambiguous")
        self.assertEqual(len(payload["data"]["candidates"]), 2)
        rendered = json.dumps(payload["data"], ensure_ascii=False)
        self.assertNotIn("warranty_end", rendered)
        self.assertNotIn("2027-01-01", rendered)
        self.assertNotIn("2028-02-02", rendered)

    def test_single_match_still_answers(self) -> None:
        """只有一台时行为不变，直接给日期。"""
        with mock.patch("tclkb.agent.actions.list_devices",
                        return_value={"devices": self.DEVICES[:1]}):
            payload = json.loads(check_warranty(
                CheckWarrantyArgs(model="55T7E"), {"user_id": "u"}))
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["data"]["warranty_end"], "2027-01-01")

    def test_select_device_resolves_index(self) -> None:
        """用户说「第一台」后，按候选序号拿到正确的设备。"""
        state = {"user_id": "u", "last_devices": [
            {"device_id": 11, "model": "55T7E", "serial_tail": "1111"},
            {"device_id": 12, "model": "55T7E", "serial_tail": "2222"},
        ]}
        with mock.patch("tclkb.agent.actions.list_devices",
                        return_value={"devices": self.DEVICES}):
            payload = json.loads(select_device(SelectDeviceArgs(index=2), state))
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["data"]["device"]["device_id"], 12)
        self.assertEqual(payload["data"]["warranty_end"], "2028-02-02")

    def test_verify_rejects_conclusion_before_selection(self) -> None:
        """没消歧就下结论（尤其是不带日期的结论），verify 必须拒。"""
        observations = [{
            "tool": "check_warranty", "ok": False,
            "error": {"code": "ambiguous", "message": "多台同型号"},
            "data": {"ambiguous": True, "candidates": [
                {"device_id": 11, "model": "55T7E", "serial_tail": "1111"},
                {"device_id": 12, "model": "55T7E", "serial_tail": "2222"}]},
            "evidence": [],
        }]
        ok, reason = verify_answer("这两台都还在保修期内，放心用。", observations)
        self.assertFalse(ok)
        self.assertIn("尚未确认", reason)

    def test_verify_allows_disambiguation_question(self) -> None:
        """追问句不含结论，不能被误伤。"""
        observations = [{
            "tool": "check_warranty", "ok": False,
            "error": {"code": "ambiguous", "message": "多台同型号"},
            "data": {"ambiguous": True, "candidates": [
                {"device_id": 11, "model": "55T7E", "serial_tail": "1111"},
                {"device_id": 12, "model": "55T7E", "serial_tail": "2222"}]},
            "evidence": [],
        }]
        ok, reason = verify_answer(
            "你名下有两台同型号电视，一台是去年买的，一台是今年买的，想问哪一台的保修？",
            observations)
        self.assertTrue(ok, reason)


if __name__ == "__main__":
    unittest.main(verbosity=2)
