"""Agent 图状态（docs/31 §6）。

六个设计字段 + 五个实现补充字段。补充字段不进设计文档的「概念模型」，
但图里的节点确实需要它们，写在这里统一说明：

    turn_id        本轮 id，投影到 conv_message 时做幂等键的一半
    answer         最终正文（verify 通过后才有值）
    degraded       True 表示走了确定性降级管线
    verify_note    最近一次校验失败的原因，作为重写时的反馈
    verify_retry   已经重写过几次（最多 1 次）
    direct_answer  ask_user 这类固定模板回答，跳过 verify

三条不变量（对应 docs/31）：
    1. observations 只追加不修改，它的并集就是本轮证据域；
    2. 写操作必须先写 pending_action 并经 confirm 节点；
    3. user_id 只有服务端能写，工具参数里不出现它。
"""

from __future__ import annotations

from typing import Annotated, Any, TypedDict

from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages


class AgentState(TypedDict, total=False):
    """图里流动的状态。

    字段用途：
        messages       对话与工具调用轨迹（add_messages 负责按 id 去重合并）
        observations   本轮工具输出信封，元素形如
                       {"tool": "search_products", "ok": True, "data": {...},
                        "evidence": [...], "error": None, "meta": {...}}
        last_candidates 会话级指代：最近一次商品搜索的候选（跨轮不失效）
        last_devices   会话级指代：多台同型号设备的候选（跨轮不失效）
        pending_action 待确认写操作的草稿 + 一次性令牌（M2 的 interrupt 用）
        step_count     本轮已执行工具次数，用于预算
        domain         当前域：guide / service / order，决定挂哪组工具
        summary        早于上下文窗口的消息压成的摘要（确定性截断，不调模型）
        user_id        身份，服务端注入，模型不可写
        turn_id        本轮 id
        answer         最终正文
        degraded       是否降级作答
        verify_note    上次校验失败原因（重写反馈）
        verify_retry   已重写次数
        direct_answer  True 表示 answer 是固定模板，不走证据校验
        cart_token     浏览器带来的购物车令牌（M2 加购用；服务端注入）
        confirmation   用户对 pending_action 的决定：confirm / cancel
        committed      本轮已提交过的动作令牌，重复 resume 不再执行第二次
        confirm_request 暂停那一轮要发给前端的确认卡片（标题 + 问题）
        clarify        多意图澄清问句；非空时 router 直接走 direct 问答，不进决策循环
    """

    # add_messages：相同 id 的消息覆盖而不是重复追加，checkpointer 恢复时才不会出现重影。
    messages: Annotated[list[AnyMessage], add_messages]
    # 普通列表（覆盖语义）：每轮由 tools 节点写入「历史 + 本次新增」的合并结果，
    # 新一轮从空列表开始，保证证据域只覆盖本轮。
    observations: list[dict[str, Any]]
    # 会话级指代：最近一次 search_products 的候选（product_id/model/title）。
    # 刻意不随轮次清空——「第二个怎么样」的“第二个”指向上一轮的候选，
    # 把指代塞进 observations 会让它在下一轮消失（真实踩过）。
    # 不放进 initial_state：状态里没有它时按空列表处理，写入后由 checkpointer 延续。
    last_candidates: list[dict[str, Any]]
    # 会话级指代：多台同型号设备的候选。用户说「第一台」时要换算成 device_id，
    # 同样不能塞进按轮清空的 observations。
    last_devices: list[dict[str, Any]]
    pending_action: dict[str, Any] | None
    step_count: int
    domain: str
    summary: str
    user_id: str
    turn_id: str
    answer: str
    degraded: bool
    verify_note: str
    verify_retry: int
    direct_answer: bool
    cart_token: str
    confirmation: str
    committed: list[str]
    confirm_request: dict[str, Any] | None
    clarify: str


def initial_state(message: str, *, user_id: str, turn_id: str, domain: str = "",
                  cart_token: str = "") -> dict:
    """构造一轮的初始状态。

    只填「本轮必须重置」的字段：step_count=0、observations=[]、retry 归零。
    messages 由 add_messages 合并进历史，所以这里只放本轮用户消息。
    """
    from langchain_core.messages import HumanMessage

    return {
        "messages": [HumanMessage(content=message)],
        "observations": [],
        "pending_action": None,
        "step_count": 0,
        "domain": domain,
        "user_id": user_id,
        "turn_id": turn_id,
        "answer": "",
        "degraded": False,
        "verify_note": "",
        "verify_retry": 0,
        "direct_answer": False,
        "cart_token": cart_token,
        "confirmation": "",
        "committed": [],
        "confirm_request": None,
        "clarify": "",
    }
