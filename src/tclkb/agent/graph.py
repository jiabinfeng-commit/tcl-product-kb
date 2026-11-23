"""决策图：router → plan_<域> ⇄ tools_<域> → compose → verify（→ fallback）。

图结构就是这里的全部「流程」：没有 if/else 式的业务分支，节点只做一件事，
下一步走哪条边由 `_route_*` 函数按状态决定（docs/31 §5）。
M3 起按域拆分工具组：router 之后直接进入该域的决策循环，每个域只认识自己的工具。

为什么 verify 是节点而不是工具：
    工具是模型可以「选择调用」的，节点是图的一部分。把证据校验做成节点，
    模型就没有权限跳过它——这是「模型只表达、系统定真假」的结构保证。

三条工程约束：
    · 步数预算 6：`plan` 发现超预算就把 tool_calls 剥掉，强制作答；
    · 死循环检测：同一工具同一参数连续两次，视为模型卡住，强制作答；
    · 任何节点抛异常都不让整轮崩：决策失败走 compose（空草稿）→ verify 不过
      → fallback 确定性管线，用户始终能拿到一句「正确但机械」的回答。
"""

from __future__ import annotations

import json
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import (AIMessage, AnyMessage, HumanMessage, SystemMessage,
                                     ToolMessage)
from langgraph.graph import END, START, StateGraph
from langgraph.prebuilt import ToolNode
from langgraph.types import interrupt

from . import prompts
from .state import AgentState
from .tools import group_by_domain, summarize_result, summarize_args
from .verify import evidence_payload, verify_answer

# 决策节点最多保留的历史轮数：4 轮足够覆盖「先说品类、再说预算」的常见节奏。
CONTEXT_TURNS = 4

# 域切换信号：出现这些词就重新分域，不沿用上一轮的 domain。
# 用规则而不是模型判断，是因为「省一次调用」是这条快路径的全部目的，
# 再调一次模型就又绕回来了。
DOMAIN_SWITCH_WORDS = (
    "售后", "维修", "报修", "保修", "故障", "坏了", "不制冷", "不启动", "退换", "退货",
    "订单", "物流", "发货", "快递", "催单", "安装",
)


def _domain_switch(message: str) -> bool:
    """这句话是否可能切换业务域（用于跳过重复分域）。"""
    return any(word in (message or "") for word in DOMAIN_SWITCH_WORDS)


def _clarify_text(message: str) -> str:
    """一句话里有两个诉求时，返回澄清问句；只有一个返回空串。

    为什么先澄清而不是自己拆开执行：拆成两个域串行需要意图队列、证据归组、
    两个写操作的闸门排队，复杂度远高于「少打一次字」的收益（docs/04 §5）。
    澄清只多一轮交互，图结构不变，用户也能明确选择先处理哪个。

    检测复用导购的 ``shop.multi_intent``：连接词 + 第二意图标记，规则保守，
    「顺便说下预算 3000」这类补充条件不会被当成第二个诉求。
    """
    from ..shop import multi_intent

    found = multi_intent.analyze(message)
    if not found:
        return ""
    first = str(found.get("primary") or "").strip()[:30]
    second = str(found.get("ignored") or "").strip()[:30]
    if not first or not second:
        return ""
    return f"我听到两个诉求：一是「{first}」，二是「{second}」。先处理哪一个？"


def _last_user_text(messages: list[AnyMessage]) -> str:
    """取最近一条用户原话；没有就返回空串（首轮异常时用于兜底）。"""
    for message in reversed(messages):
        if isinstance(message, HumanMessage):
            return str(message.content)
    return ""


def _last_ai_text(messages: list[AnyMessage]) -> str:
    """取最近一条 AI 消息的正文（plan 的结论要点，作为 compose 的草稿）。"""
    for message in reversed(messages):
        if isinstance(message, AIMessage) and not getattr(message, "tool_calls", None):
            return str(message.content or "")
    return ""


def _recent_context(messages: list[AnyMessage], max_messages: int) -> tuple[list[AnyMessage], list[AnyMessage]]:
    """截取最近若干轮作为模型上下文，返回 (保留, 被剪掉)。

    只在 HumanMessage 处下刀：一轮 = 用户消息 + 之后的工具调用/结果，
    从 AIMessage 或 ToolMessage 中间切开会让模型看到「孤立的工具结果」，
    部分供应商会直接 400。
    """
    if len(messages) <= max_messages:
        return list(messages), []
    # 从前往后找第一个「从这里到结尾不超过预算」的 HumanMessage。
    start = len(messages)
    for index, message in enumerate(messages):
        if isinstance(message, HumanMessage) and len(messages) - index <= max_messages:
            start = index
            break
    if start == len(messages):
        # 单轮本身就超长（工具结果很多）：退回到最后一条用户消息，至少保证语义完整。
        for index in range(len(messages) - 1, -1, -1):
            if isinstance(messages[index], HumanMessage):
                start = index
                break
    return list(messages[start:]), list(messages[:start])


def _summarize(dropped: list[AnyMessage], limit: int = 600) -> str:
    """把被剪掉的消息压成确定性摘要（不调模型，不额外花钱）。

    只保留角色 + 前 80 字：目的是让模型知道前面聊过什么，
    不是让它复述；真正的事实必须重新查工具，所以摘要不追求完整。
    """
    if not dropped:
        return ""
    lines = []
    for message in dropped:
        role = {"human": "用户", "ai": "客服", "tool": "工具"}.get(message.type, message.type)
        text = str(message.content or "").replace("\n", " ")[:80]
        if text:
            lines.append(f"{role}: {text}")
    return ("\n".join(lines))[:limit]


def _compact_candidate(candidate: dict) -> dict:
    """候选卡只留表达需要的字段，去掉展示用的 id、图片和 mock 标记。

    为什么不在 `_evidence_text` 里简单截断：真实 search_products 信封
    5 个候选约 7.6k 字符，按字符截断只能留下前 1–2 个候选，模型就看不到
    其余候选（实测关键词命中率从 73% 掉到 53%）。按字段裁剪后每个候选
    约 400 字符，5 个都能保留，输入反而更短。
    """
    price = candidate.get("price")
    stock = candidate.get("stock")
    return {
        # 保留主键：下一轮「第二个怎么样」要换算，模型也可能据此调 get_product。
        "product_id": candidate.get("product_id"),
        "sku_id": candidate.get("sku_id"),
        "model": candidate.get("display_model") or candidate.get("model"),
        "title": candidate.get("title"),
        # 价格/库存只留回答里会引用的数值；货币、来源、mock 标记不参与表达。
        "price": price.get("sale") if isinstance(price, dict) else price,
        "stock": stock.get("available") if isinstance(stock, dict) else stock,
        "facts": candidate.get("facts"),
        "matched_slots": candidate.get("matched_slots") or [],
        "unknown_slots": candidate.get("unknown_slots") or [],
    }


def _compact_data(tool: str, data: dict) -> dict:
    """按工具裁剪观测里的 data；未知工具原样返回。"""
    data = data or {}
    if tool == "search_products":
        return {**data,
                "candidates": [_compact_candidate(item)
                               for item in data.get("candidates") or []]}
    if tool == "get_product":
        # get_product 的结构和候选卡不同：价格/库存在 sku 里，参数在
        # product.parameters 里，related/content/review_summary 是展示用的。
        # 这里必须保留 parameters 的出处字段，否则 compose 无法引用页码。
        product = data.get("product") or {}
        sku = data.get("sku") or {}
        price = sku.get("price") or {}
        stock = sku.get("stock") or {}
        parameters = [{
            "key": item.get("key"),
            "name": item.get("name"),
            "value": item.get("value"),
            "unit": item.get("unit"),
            "page": item.get("page"),
            "doc_title": item.get("doc_title"),
            "source_url": item.get("source_url"),
        } for item in product.get("parameters") or []]
        return {
            "found": data.get("found"),
            "model": sku.get("display_model") or sku.get("model") or product.get("model"),
            "title": sku.get("title"),
            "price": price.get("sale") if isinstance(price, dict) else price,
            "stock": stock.get("available") if isinstance(stock, dict) else stock,
            "parameters": parameters,
            "promotions": [{"title": item.get("title"), "kind": item.get("kind"),
                            "amount": item.get("amount")}
                           for item in data.get("promotions") or []],
        }
    if tool == "search_docs":
        # 说明书只留出处与原文；score/cosine/source_path 不参与表达。
        sources = [{
            "doc_title": item.get("doc_title"),
            "page": item.get("page"),
            "text": str(item.get("text") or "")[:400],
            "source_url": item.get("source_url"),
        } for item in data.get("sources") or []]
        return {**data, "sources": sources}
    return data


def _evidence_text(observations: list[dict], per_item: int = 2500, max_items: int = 3) -> str:
    """把本轮观测拼成给表达模型的「事实块」。

    上限 3 条观测、每条 2500 字，配合 `_compact_data` 的字段裁剪。实测：
    未裁剪 6×1600 字时 compose P95 约 5.5 秒；裁剪后 5 个候选约 2k 字，
    compose P95 约 2.6–3.5 秒，且候选不会再被截掉。verify 用的是完整
    observations，压缩只会让措辞少几个细节，不会让无依据的句子通过校验。
    """
    if not observations:
        return ""
    blocks = []
    for observation in observations[-max_items:]:
        payload = {
            "tool": observation.get("tool"),
            "ok": observation.get("ok"),
            "data": _compact_data(str(observation.get("tool") or ""),
                                  observation.get("data") or {}),
        }
        if observation.get("error"):
            payload["error"] = observation["error"]
        text = json.dumps(payload, ensure_ascii=False, default=str)
        blocks.append(text[:per_item])
    return "\n---\n".join(blocks)


def _parse_router_json(text: str) -> dict:
    """解析分域节点的 JSON；失败时返回空 dict 由调用方兜底。"""
    raw = (text or "").strip()
    raw = raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    try:
        value = json.loads(raw)
    except Exception:  # noqa: BLE001 - 模型输出不可控，解析失败不算异常
        return {}
    return value if isinstance(value, dict) else {}


def build_graph(*, decide_model: BaseChatModel, compose_model: BaseChatModel,
                tools: list, checkpointer: Any = None,
                max_steps: int = 6, max_messages: int = 12,
                recursion_limit: int = 12):
    """组装并编译决策图。

    参数：
        decide_model    决策模型（router + plan）
        compose_model   表达模型（compose）
        tools           build_tools() 的结果，按域分组后交给各自的 ToolNode
        checkpointer    None=不持久化；MemorySaver/PostgresSaver=按 thread_id 存
        max_steps       单轮工具调用预算
        max_messages    上下文消息上限（超过就压 summary）
        recursion_limit 图级递归上限，编译时写入调用配置

    工具按域分组（M3）：每个域有自己的 plan_<域> / tools_<域> 两个节点，
    router 决定走哪一组。工具总数到 14 之后，一次把所有工具塞给模型会让
    「该查订单还是查说明书」这种选择变难；分组后每个域最多看到 7 个工具。
    """
    groups = group_by_domain(tools)

    # ---------------- 节点实现 ----------------

    def router_node(state: AgentState) -> dict:
        """判定本轮的域：guide / service / order / chat。

        决策本身也交给模型（docs/31 §5.1）。失败时沿用上一轮 domain，
        再失败就按 guide 处理——分错域的代价远小于整轮失败。

        省一次模型调用的快路径：会话已有域、且这句话没有出现域的切换信号时，
        直接沿用上一轮的域。实测一次调用约 1.5 秒，多轮对话里省下来的是
        用户能感知到的延迟；域切换信号用规则判断（宁可多判一次，不能漏判）。
        """
        message = _last_user_text(state.get("messages") or [])
        # 多意图先澄清：一句话两个诉求时，不猜也不拆，直接问用户先处理哪个。
        # 这一步在「沿用上一轮域」之前，因为多意图与当前域无关。
        clarify = _clarify_text(message)
        if clarify:
            return {"domain": "chat", "clarify": clarify}
        previous = state.get("domain") or ""
        if previous and not _domain_switch(message):
            return {"domain": previous}
        try:
            response = decide_model.invoke([
                SystemMessage(content=prompts.ROUTER_SYSTEM),
                HumanMessage(content=message),
            ])
            parsed = _parse_router_json(str(response.content))
        except Exception:  # noqa: BLE001 - 分域失败不阻塞主流程
            parsed = {}
        domain = str(parsed.get("domain") or "").strip().lower()
        if domain not in {"guide", "service", "order", "chat"}:
            domain = state.get("domain") or "guide"
        return {"domain": domain}

    def make_plan_node(domain: str, group: list):
        """构造某个域的决策节点：只把这一组的工具交给模型。

        分域的好处有两层：模型看到的工具清单变短（选错率下降），
        以及提示词里的「当前域」与工具集一致，不会再出现「订单域却去查说明书」。
        """
        def plan_node(state: AgentState) -> dict:
            """决定下一步：调用工具 / 追问 / 直接作答。

            预算与死循环都在这里拦：超预算或重复调用时，把 tool_calls 剥掉，
            让模型（或空草稿）进入表达阶段，而不是把循环交给 API 的报错。
            """
            messages = list(state.get("messages") or [])
            kept, dropped = _recent_context(messages, max_messages)
            context: list[AnyMessage] = [
                SystemMessage(content=prompts.plan_system(domain))]
            summary = state.get("summary") or _summarize(dropped)
            if summary:
                context.append(SystemMessage(content=f"【更早的对话摘要】\n{summary}"))
            context.extend(kept)

            try:
                # 闲聊域没有工具：不 bind_tools，避免部分供应商对空工具清单报错
                model = decide_model.bind_tools(group) if group else decide_model
                response = model.invoke(context)
            except Exception as exc:  # noqa: BLE001 - 决策失败也要给用户一个答复
                return {"messages": [AIMessage(content="")], "summary": summary,
                        "verify_note": f"决策模型调用失败：{type(exc).__name__}"}

            calls = getattr(response, "tool_calls", None) or []
            over_budget = int(state.get("step_count") or 0) >= max_steps
            repeated = False
            if calls:
                last = (state.get("observations") or [])
                if last:
                    previous = last[-1]
                    repeated = (
                        previous.get("tool") == calls[0].get("name")
                        and (previous.get("args") or {}) == (calls[0].get("args") or {})
                    )
            text = str(response.content or "")
            if calls and (over_budget or repeated):
                # 剥掉工具调用、只保留文本结论：不设 id，交给 add_messages 生成，
                # 否则可能和上一条消息撞 id 被覆盖。
                return {"messages": [AIMessage(content=text)],
                        "summary": summary, "answer": text}
            if not calls:
                # 事实已够：plan 直接给出面向用户的回答，verify 通过就不再调
                # compose。这一步省掉每轮一次云端调用（实测 2–3 秒），是本项目
                # 把 P95 压下来的主要手段；verify 仍是代码节点，模型绕不过。
                return {"messages": [response], "summary": summary, "answer": text}
            return {"messages": [response], "summary": summary}

        return plan_node

    def make_tools_node(group: list):
        """构造某个域的工具节点：ToolNode 只装这一组的工具。"""
        tool_node = ToolNode(group)

        def tools_node(state: AgentState) -> dict:
            """执行工具，并把每个结果写进 observations。

            observations 是「本轮证据域」：只追加、不修改，verify 与 compose 都只认它。
            工具报错不会中断图——错误信封也是观测的一部分，模型能看到并改口。
            """
            # 传整个 state，而不是只传 messages：InjectedState 注入的就是这里给的那个字典，
            # 只传 messages 的话工具里 state.get("user_id") 全是空串——订单、设备、保修
            # 这些按身份过滤的工具会一律「查无此人」（真实踩过）。
            output = tool_node.invoke(dict(state))
            new_messages = list(output.get("messages") or [])
            observations = list(state.get("observations") or [])
            calls = {call.get("id"): call for message in state.get("messages") or []
                     if isinstance(message, AIMessage)
                     for call in (getattr(message, "tool_calls", None) or [])}
            # 给模型的 ToolMessage 换成裁剪版：observations 仍保留完整信封，
            # verify 与前端不受影响。这样下一轮 plan 不用把 7k 字的候选 JSON
            # 重新 prefill 一遍——实测「第二个怎么样」这类延续轮能省 1 秒左右。
            compacted_messages: list[AnyMessage] = []
            for message in new_messages:
                if not isinstance(message, ToolMessage):
                    compacted_messages.append(message)
                    continue
                try:
                    payload = json.loads(message.content)
                except Exception:  # noqa: BLE001 - 工具必须返回信封；解析不了就包成一个错误
                    payload = {"ok": False, "data": None, "evidence": [],
                               "error": {"code": "unavailable", "message": "工具返回格式异常"},
                               "meta": {}}
                payload["tool"] = message.name or (calls.get(message.tool_call_id, {}) or {}).get("name", "")
                payload["args"] = (calls.get(message.tool_call_id, {}) or {}).get("args", {})
                # call_id 让前端能把 tool.result 对上同一条 tool.call 时间线。
                payload["call_id"] = message.tool_call_id
                observations.append(payload)
                visible = {
                    "tool": payload.get("tool"),
                    "ok": payload.get("ok"),
                    "data": _compact_data(str(payload.get("tool") or ""),
                                          payload.get("data") or {}),
                }
                if payload.get("error"):
                    visible["error"] = payload["error"]
                compacted_messages.append(ToolMessage(
                    content=json.dumps(visible, ensure_ascii=False, default=str),
                    tool_call_id=message.tool_call_id, name=message.name))
            # 写操作草稿：prepare_* 工具的返回里带 pending_action，这里把它抬到 state。
            # 工具函数本身不能写 state，所以「准备态」必须由节点搬运。
            pending = None
            candidates = None
            devices = None
            for observation in reversed(observations):
                data = observation.get("data") or {}
                # 多台同型号设备：候选要活过本轮，供下一轮「第一台」换算。
                # 这条用的是 ambiguous（ok=false），所以必须在 ok 判断之前处理。
                if devices is None and observation.get("tool") == "check_warranty" \
                        and data.get("ambiguous"):
                    found_devices = data.get("candidates") or []
                    if found_devices:
                        devices = found_devices[:8]
                if not observation.get("ok"):
                    continue
                if pending is None and isinstance(data.get("pending_action"), dict):
                    pending = data["pending_action"]
                # 会话级指代：最近一次搜索的候选要活过本轮，否则下一轮
                # 「第二个怎么样」拿不到列表。只留换算需要的三个字段。
                if candidates is None and observation.get("tool") == "search_products":
                    found = data.get("candidates") or []
                    if found:
                        candidates = [{
                            "product_id": item.get("product_id"),
                            "model": item.get("display_model") or item.get("model"),
                            "title": item.get("title"),
                        } for item in found[:8]]
                if pending is not None and candidates is not None:
                    break
            update: dict = {"messages": compacted_messages, "observations": observations,
                            "step_count": int(state.get("step_count") or 0) + 1}
            if pending is not None:
                update["pending_action"] = pending
            if candidates is not None:
                update["last_candidates"] = candidates
            if devices is not None:
                update["last_devices"] = devices
            return update

        return tools_node

    def direct_node(state: AgentState) -> dict:
        """固定模板回答：多意图澄清、ask_user（追问）与 escalate_to_human（转人工）。

        这几种输出都不含事实陈述，所以不进证据校验（docs/31 §8 的例外条款）。
        """
        clarify = str(state.get("clarify") or "")
        if clarify:
            return {"answer": clarify, "direct_answer": True}
        text = ""
        for observation in reversed(state.get("observations") or []):
            if not observation.get("ok"):
                continue
            if observation.get("tool") == "ask_user":
                text = (observation.get("data") or {}).get("question") or ""
                break
            if observation.get("tool") == "escalate_to_human":
                text = (observation.get("data") or {}).get("text") or ""
                break
        return {"answer": text or "能再具体说一点吗？比如想要什么品类、预算大概多少？",
                "direct_answer": True}

    def confirm_node(state: AgentState) -> dict:
        """确认闸门：把待确认动作交给用户，图在这里暂停。

        interrupt() 会让本轮 `stream` 结束、状态留在 checkpointer 里；
        下一轮用户点「确认/取消」时用 Command(resume=...) 从这里继续。
        节点里**不做任何副作用**：interrupt 恢复时整个节点会重跑一遍。
        """
        action = state.get("pending_action") or {}
        # 只把展示需要的信息交给前端，令牌留在服务端状态里。
        request = {
            "kind": action.get("kind"),
            "summary": action.get("summary"),
            "ask": action.get("ask"),
        }
        decision = interrupt(request)
        return {"confirmation": str(decision or "cancel"), "confirm_request": request}

    def commit_node(state: AgentState) -> dict:
        """执行或取消已确认的写操作，并把结果写成一条观测。

        幂等：同一个令牌只执行一次（committed 记录在状态里，随 checkpointer
        持久化）；用户连点两下「确认」时，第二次拿到的是「已提交过」。
        """
        from . import actions

        pending = state.get("pending_action") or {}
        token = str(pending.get("token") or "")
        observations = list(state.get("observations") or [])
        committed = list(state.get("committed") or [])
        if state.get("confirmation") != "confirm":
            result = actions.cancelled(pending)
        elif token and token in committed:
            result = {"ok": True, "data": {"action": "duplicate", "summary": pending.get("summary")},
                      "evidence": [], "error": None,
                      "meta": {"tool": "commit", "ms": 0, "is_mock": True}}
        else:
            result = actions.commit(pending, user_id=str(state.get("user_id") or ""),
                                    cart_token=str(state.get("cart_token") or ""))
            if token:
                committed.append(token)
        result["tool"] = str(result.get("meta", {}).get("tool") or "commit")
        result["args"] = {}
        result["call_id"] = f"commit_{token[:8]}" if token else "commit"
        observations.append(result)
        return {"observations": observations, "pending_action": None,
                "committed": committed, "confirmation": ""}

    def compose_node(state: AgentState) -> dict:
        """把事实改写成给用户的正文。

        只做表达：提示词禁止引入新事实，写完后由 verify 节点兜底。
        模型调用失败时返回空正文，后续 verify 必然不通过 → fallback 兜底。
        """
        message = _last_user_text(state.get("messages") or [])
        draft = _last_ai_text(state.get("messages") or [])
        try:
            response = compose_model.invoke([
                SystemMessage(content=prompts.COMPOSE_SYSTEM),
                HumanMessage(content=prompts.compose_user(
                    message=message,
                    evidence_text=_evidence_text(state.get("observations") or []),
                    draft=draft,
                    verify_note=state.get("verify_note") or "",
                )),
            ])
            text = str(response.content or "").strip()
        except Exception:  # noqa: BLE001 - 表达失败由降级管线接管
            text = ""
        if not text:
            # 表达模型失败时，plan 节点给出的结论要点通常已经是一段可用的话；
            # 用它顶上仍要过 verify，不合格会照常降级。
            text = draft
        return {"answer": text}

    def verify_node(state: AgentState) -> dict:
        """证据闭包校验（代码，模型不可跳过）。

        通过：清空失败原因，进入 END。
        第一次失败：记录原因、打回 compose 重写（最多一次）。
        第二次失败：标记 degraded，进入 fallback。
        """
        ok, reason = verify_answer(state.get("answer") or "",
                                   state.get("observations") or [],
                                   domain=state.get("domain") or "guide")
        if ok:
            return {"verify_note": ""}
        retry = int(state.get("verify_retry") or 0)
        if retry < 1:
            return {"verify_note": reason, "verify_retry": retry + 1}
        return {"verify_note": reason, "degraded": True}

    def fallback_node(state: AgentState) -> dict:
        """确定性管线：按域选择降级实现。

        为什么按域分流：此前一律调 ``guide.guide``，service 域校验失败时
        用户拿到的是导购模板（「我先帮你看看有哪些商品」），与售后问题完全不搭。
        售后本身有一套不依赖模型的确定性实现，正好用来兜底：

            service → aftersales.troubleshoot_once（识别型号 → 检索原文步骤）
            其余    → guide.guide（结构化筛选 + 模板）

        两条降级都不写库、不做写操作；写操作在 confirm 闸门之前不会走到这里。
        事实一定正确（模板 / 说明书原文），只是读起来机械；前端据此显示
        degraded=true。
        """
        message = _last_user_text(state.get("messages") or [])
        domain = str(state.get("domain") or "guide")
        text = ""
        try:
            if domain == "service":
                from ..shop import aftersales
                text = aftersales.troubleshoot_once(
                    str(state.get("user_id") or ""), message)
            else:
                from ..shop import guide
                result = guide.guide(message, limit=3)
                text = str(result.get("reply") or "")
        except Exception as exc:  # noqa: BLE001 - 连模板都失败时给固定话术
            state["verify_note"] = f"fallback 失败：{type(exc).__name__}"
        if not text:
            text = "这个问题我暂时没能查到可靠依据，请换个说法，或转人工客服继续处理。"
        return {"answer": text, "degraded": True, "direct_answer": True}

    # 转人工没有独立节点：红线在图外的 runtime._guard 拦下（连 router 都不跑），
    # 用户主动要求人工走 escalate_to_human 工具 → direct 节点收尾。

    # ---------------- 条件边 ----------------

    def route_after_plan(state: AgentState) -> str:
        """plan 之后：有工具调用就去执行；已有可用回答就直接校验。

        直接校验的条件是文本够长：太短的「好的」「稍等」过不了 verify 的
        最小长度，交给 compose 补全更合适。
        """
        messages = state.get("messages") or []
        last = messages[-1] if messages else None
        if isinstance(last, AIMessage) and (getattr(last, "tool_calls", None) or []):
            return "tools"
        text = str(state.get("answer") or "").strip()
        return "verify" if len(text) >= 8 else "compose"

    def route_after_tools(state: AgentState) -> str:
        """工具执行后：待确认动作进闸门，追问/转人工直接收尾，其余回 plan。"""
        if state.get("pending_action"):
            return "confirm"
        observations = state.get("observations") or []
        if observations and observations[-1].get("ok") and \
                observations[-1].get("tool") in {"ask_user", "escalate_to_human"}:
            return "direct"
        return "plan"

    def route_after_verify(state: AgentState) -> str:
        """校验之后：通过就结束；第一次失败重写；仍失败降级。

        verify_retry 是「失败次数」：1 表示还有一次重写额度，2 表示已经重写过。
        """
        if state.get("degraded"):
            return "fallback"
        if state.get("verify_note") and int(state.get("verify_retry") or 0) <= 1:
            return "compose"
        if state.get("verify_note"):
            return "fallback"
        return END

    builder = StateGraph(AgentState)
    builder.add_node("router", router_node)
    builder.add_node("direct", direct_node)
    builder.add_node("compose", compose_node)
    builder.add_node("verify", verify_node)
    builder.add_node("fallback", fallback_node)
    builder.add_node("confirm", confirm_node)
    builder.add_node("commit", commit_node)

    # 每个域一条「决策 ↔ 工具」循环；router 指向对应的入口节点。
    builder.add_edge(START, "router")
    domain_map = {}
    for domain, group in groups.items():
        plan_name, tools_name = f"plan_{domain}", f"tools_{domain}"
        builder.add_node(plan_name, make_plan_node(domain, group))
        domain_map[domain] = plan_name
        if group:
            builder.add_node(tools_name, make_tools_node(group))
            builder.add_conditional_edges(plan_name, route_after_plan,
                                          {"tools": tools_name, "compose": "compose",
                                           "verify": "verify"})
            builder.add_conditional_edges(tools_name, route_after_tools,
                                          {"plan": plan_name, "direct": "direct",
                                           "confirm": "confirm"})
        else:
            # 闲聊域没有工具：决策完直接进表达。
            builder.add_conditional_edges(plan_name, route_after_plan,
                                          {"tools": "compose", "compose": "compose",
                                           "verify": "verify"})

    def route_after_router(state: AgentState) -> str:
        """按 router 判定的域选入口；未知域回落到 guide。

        这里返回的是「域名」而不是节点名：条件边按映射表把域名翻成入口节点，
        返回节点名会找不到 key（LangGraph 的映射表两边都要对上）。
        """
        if state.get("clarify"):
            return "clarify"
        domain = state.get("domain") or "guide"
        return domain if domain in domain_map else "guide"

    # clarify 复用 direct 节点：它只输出固定话术，不需要工具与证据校验。
    builder.add_conditional_edges("router", route_after_router,
                                  {**domain_map, "clarify": "direct"})
    # 确认闸门：interrupt 恢复后执行提交，再由表达节点把结果说清楚。
    builder.add_edge("confirm", "commit")
    builder.add_edge("commit", "compose")
    builder.add_edge("compose", "verify")
    builder.add_conditional_edges("verify", route_after_verify,
                                  {"compose": "compose", "fallback": "fallback", END: END})
    builder.add_edge("direct", END)
    builder.add_edge("fallback", END)

    # recursion_limit 由运行时在 invoke 配置里传（见 runtime），
    # 不挂在编译产物上：那样做依赖未公开属性，升级小版本就可能失效。
    return builder.compile(checkpointer=checkpointer)
