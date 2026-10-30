"""P10 离线脚本共用的测试替身（假模型 + 剧本小工具）。

为什么单独一个文件：
    ``agent_check_graph`` / ``agent_replay`` / ``agent_metrics`` 三套脚本
    都要「让模型按剧本输出、让代码跑真实逻辑」。剧本模型、分域路由消息、
    工具调用消息这些构造器复制三份，改一处漏两处，断言就会互相打架。

真实模型每次输出都不一样，只能测「像不像」；这里用脚本化假模型把
「模型想做什么」固定下来，剩下的预算、路由、降级、证据闭包、事件顺序
才是真正被测的确定性部分。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

from langchain_core.language_models.chat_models import BaseChatModel  # noqa: E402
from langchain_core.messages import AIMessage  # noqa: E402
from langchain_core.outputs import ChatGeneration, ChatResult  # noqa: E402
from langgraph.checkpoint.memory import InMemorySaver  # noqa: E402

from tclkb.agent import events as agent_events  # noqa: E402

# 所有离线脚本共用的演示身份：数据底座里这个用户名下有设备、订单、保修记录。
USER = "demo-user"


class ScriptedChatModel(BaseChatModel):
    """按剧本依次返回 AIMessage 的假模型。

    字段：
        responses  依次要返回的 AIMessage；用完后抛错，避免测试悄悄多调一次
        cursor     当前游标（既用于取剧本，也用于断言调用次数）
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
        """返回剧本里的下一条消息；剧本用尽视为测试失败（多调一次也是 bug）。"""
        if self.cursor >= len(self.responses):
            raise AssertionError(f"模型被多调用了一次（剧本只有 {len(self.responses)} 条）")
        message = self.responses[self.cursor]
        self.cursor += 1
        return ChatResult(generations=[ChatGeneration(message=message)])

    @property
    def calls(self) -> int:
        """已消耗的剧本条数，等于模型调用次数。"""
        return self.cursor


def scripted(messages: list) -> ScriptedChatModel:
    """把剧本包成假模型（省得每处都写 ``ScriptedChatModel(responses=...)``）。"""
    return ScriptedChatModel(responses=list(messages))


def router(domain: str = "guide", intent: str = "测试") -> AIMessage:
    """路由节点的脚本化输出：决定进哪个域。"""
    return AIMessage(content=json.dumps({"domain": domain, "intent": intent}, ensure_ascii=False))


def tool_call(name: str, args: dict, call_id: str = "call-1") -> AIMessage:
    """计划节点「我要调这个工具」的脚本化输出。"""
    return AIMessage(content="", tool_calls=[{"name": name, "args": args,
                                             "id": call_id, "type": "tool_call"}])


def final(text: str) -> AIMessage:
    """计划节点「不再调工具、给结论要点」的脚本化输出。"""
    return AIMessage(content=text)


def answer(text: str) -> AIMessage:
    """表达模型的输出（要过证据闭包校验的那一句）。"""
    return AIMessage(content=text)


def build_runtime(decide: ScriptedChatModel, compose: ScriptedChatModel):
    """用假模型组装运行时；checkpointer 用内存，避免脚本之间互相污染。"""
    from tclkb.agent.runtime import AgentRuntime

    return AgentRuntime.build(decide_model=decide, compose_model=compose,
                              checkpointer=InMemorySaver())


def run_turn(runtime, user_text: str, session_id: str | None = None) -> tuple[str, list]:
    """建会话（首次）+ 跑一轮，返回 (session_id, 事件列表)。"""
    session_id = session_id or runtime.create_session(USER)["session_id"]
    return session_id, list(runtime.iter_turn(session_id, user_text, USER))


def payload_of(items: list, event_name: str) -> list[dict]:
    """取某类事件的全部载荷，顺序保持不变。"""
    return [payload for name, payload in items if name == event_name]


def observations_of(runtime, config: dict) -> list[dict]:
    """读 checkpointer 里当前累积的观测（= 本轮的证据域）。

    没有 checkpointer 或线程还没建时返回空列表：观测只增不改，
    读不到就当 0 条，下一轮最多多发一条 tool.result，不会丢证据。
    """
    try:
        snapshot = runtime.graph.get_state(config)
    except Exception:  # noqa: BLE001 - 测试替身没有 checkpointer 的情况
        return []
    values = getattr(snapshot, "values", None) or {}
    return list(values.get("observations") or [])


def run_scenario(scenario: dict, runtime=None, *, decide=None, compose=None) -> dict:
    """按剧本跑完一个会话，逐轮收集事件、观测与模型调用次数。

    为什么把「剧本 → 运行时」的适配集中在这里：
        指标脚本要知道每轮用了几个工具、是否降级、步数、耗时；
        回放脚本要知道每轮调了哪些工具、参数是什么、证据长什么样。
        这些都从同一份逐轮结果里取，两个脚本才不会各跑一遍、各有一套结论。

    返回：
        {"session_id": ..., "turns": [{turn, events, observations,
                                       decide_calls, compose_calls, latency_ms}]}
    """
    decide = decide or scripted([message for item in scenario["turns"]
                                 for message in item["decide"]])
    compose = compose or scripted([answer(text) for item in scenario["turns"]
                                   for text in item["compose"]])
    runtime = runtime or build_runtime(decide, compose)
    session_id = runtime.create_session(scenario["user"])["session_id"]
    session = runtime.get_session(session_id, scenario["user"])
    config = {"configurable": {"thread_id": session["thread_id"]},
              "recursion_limit": runtime.config.recursion_limit}

    turns = []
    for item in scenario["turns"]:
        # 本轮开始前的观测条数：这一轮的增量就是新证据，回放要按轮比对。
        before = len(observations_of(runtime, config))
        decide_before, compose_before = decide.calls, compose.calls
        events = list(runtime.iter_turn(session_id, item["user"], scenario["user"]))
        turns.append({
            "turn": item,
            "events": events,
            "observations": observations_of(runtime, config)[before:],
            "decide_calls": decide.calls - decide_before,
            "compose_calls": compose.calls - compose_before,
            "latency_ms": (payload_of(events, agent_events.TURN_END)
                           or [{"latency_ms": 0}])[-1]["latency_ms"],
        })
    return {"session_id": session_id, "turns": turns}
