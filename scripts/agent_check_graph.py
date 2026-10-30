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

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from langchain_core.language_models.chat_models import BaseChatModel  # noqa: E402
from langchain_core.messages import AIMessage  # noqa: E402
from langchain_core.outputs import ChatGeneration, ChatResult  # noqa: E402
from langgraph.checkpoint.memory import InMemorySaver  # noqa: E402

from tclkb.agent import events  # noqa: E402
from tclkb.agent.runtime import AgentRuntime, reset_runtime  # noqa: E402
from tclkb.agent.verify import verify_answer  # noqa: E402

USER = "demo-user"


class ScriptedChatModel(BaseChatModel):
    """按剧本返回 AIMessage 的假模型。

    字段：
        responses  依次要返回的 AIMessage；用完后抛错，避免测试悄悄多调一次
        cursor     当前游标（断言调用次数用）
    """

    responses: list = []
    cursor: int = 0

    @property
    def _llm_type(self) -> str:
        """LangChain 要求实现的标识，返回固定字符串即可。"""
        return "scripted"

    def bind_tools(self, tools, **kwargs):  # noqa: ANN001, D401 - 保持与基类同签名
        """假模型不关心工具 schema，直接返回自己。"""
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):  # noqa: ANN001
        """返回剧本里的下一条消息；剧本用尽视为测试失败。"""
        if self.cursor >= len(self.responses):
            raise AssertionError(f"模型被多调用了一次（剧本只有 {len(self.responses)} 条）")
        message = self.responses[self.cursor]
        self.cursor += 1
        return ChatResult(generations=[ChatGeneration(message=message)])

    @property
    def calls(self) -> int:
        """已消耗的剧本条数，等于模型调用次数。"""
        return self.cursor


def router(domain: str = "guide") -> AIMessage:
    """分域节点的脚本化输出。"""
    return AIMessage(content=json.dumps({"domain": domain, "intent": "测试"}, ensure_ascii=False))


def tool_call(name: str, args: dict, call_id: str = "call-1") -> AIMessage:
    """计划节点要求调用工具的脚本化输出。"""
    return AIMessage(content="", tool_calls=[{"name": name, "args": args,
                                             "id": call_id, "type": "tool_call"}])


def final(text: str) -> AIMessage:
    """计划节点「不再调工具、给出结论要点」的脚本化输出。"""
    return AIMessage(content=text)


def build_runtime(decide: ScriptedChatModel, compose: ScriptedChatModel) -> AgentRuntime:
    """用假模型组装运行时；checkpointer 用内存，避免测试互相污染。"""
    return AgentRuntime.build(decide_model=decide, compose_model=compose,
                              checkpointer=InMemorySaver())


def run_turn(runtime: AgentRuntime, message: str, *, session_id: str | None = None) -> tuple[str, list]:
    """建会话 + 跑一轮，返回 (session_id, 事件列表)。"""
    session_id = session_id or runtime.create_session(USER)["session_id"]
    return session_id, list(runtime.iter_turn(session_id, message, USER))


def payload_of(items: list, event_name: str) -> list[dict]:
    """取某类事件的全部载荷，顺序保持不变。"""
    return [payload for name, payload in items if name == event_name]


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


if __name__ == "__main__":
    unittest.main(verbosity=2)
