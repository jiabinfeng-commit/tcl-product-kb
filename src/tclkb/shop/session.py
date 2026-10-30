"""多轮导购会话（P3-C）：约束继承、结构化追问、会话落库。

解决的问题
----------
P3-A/B 是单轮的：用户说「300 升冰箱」，系统筛一次就结束。
真实导购里用户会分几轮补充信息（「那预算 4000 以内呢」「洗衣机也看看」），
没有状态就只能让用户每次把条件重复一遍。

本模块做三件事：
    ① **约束继承**：本轮只说了「300 升」，就沿用上一轮的「冰箱」；
    ② **结构化追问**：缺预算/缺尺寸时给可点选的选项，最多问 2 轮；
    ③ **会话落库**：会话状态写 ``conv_session.state``，消息写 ``conv_message``，
       刷新页面还能接着聊。

边界
----
· 追问由确定性代码决定，LLM 只负责抽取需求，不决定问什么；
· 约束合并只做「新信息覆盖旧信息」，不替用户推断偏好；
· 追问最多 2 轮：问多了用户会烦，2 轮后直接给宽口径结果。
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone

from ..storage import pg
from . import guide, store

# 会话默认用户。当前没有登录体系，先固定一个演示身份；
# 将来接入登录后由请求头/Token 替换，不影响会话表结构。
DEFAULT_USER_ID = "demo-user"

# 每个品类只接受一种槽位。品类切换时要清掉不兼容的旧槽位，
# 否则会出现「空调 + 300 升」这种自相矛盾的状态。
CATEGORY_SLOT_KIND: dict[str, str] = {
    "tv": "screen_size_in",
    "monitor": "monitor_size_in",
    "refrigerator": "volume_l",
    "air_conditioner": "cooling_w",
    "washer": "wash_kg",
}

# 用户主动取消条件时的口语。命中后清空对应约束，而不是把它当成新条件。
CANCEL_BUDGET_WORDS = ("不限预算", "预算不限", "没有预算", "不设预算", "预算随意")
CANCEL_STOCK_WORDS = ("不限有货", "有货没货都行", "不限制有货", "库存不限")
SKIP_WORDS = ("跳过", "不用了", "就这些", "先这样", "都可以", "都行", "随便")

# 追问顺序：先补最影响结果的预算，再补尺寸/容量。
# 品类是前置条件，单独在「没识别出品类」时问。
CLARIFY_TOPICS = ("budget", "slot")

# 预算选项。value 是真正发回给系统的话术，必须能被 parse_budget 识别：
# 用 ASCII 连字符，避免「3000–5000」这种全角破折号解析不到。
BUDGET_OPTIONS = [
    {"label": "3000 元以内", "value": "3000 元以内"},
    {"label": "3000–5000 元", "value": "3000-5000 元"},
    {"label": "5000–8000 元", "value": "5000-8000 元"},
    {"label": "8000 元以上", "value": "8000 元以上"},
    {"label": "不限预算", "value": "不限预算"},
]

# 各品类的尺寸/容量选项。标签和 value 都写成用户会说的话，
# 点选后走和手输完全相同的解析路径，不存在「只有按钮能用」的隐藏逻辑。
SLOT_OPTIONS: dict[str, dict] = {
    "tv": {
        "question": "想要多大尺寸的电视？",
        "options": [{"label": f"{size} 英寸", "value": f"{size} 英寸"}
                    for size in (55, 65, 75, 85)] + [{"label": "尺寸不限", "value": "尺寸不限"}],
    },
    "monitor": {
        "question": "想要多大尺寸的显示器？",
        "options": [{"label": f"{size} 英寸", "value": f"{size} 英寸"}
                    for size in (24, 27, 32)] + [{"label": "尺寸不限", "value": "尺寸不限"}],
    },
    "refrigerator": {
        "question": "大概需要多大容量？",
        "options": [{"label": f"{size} 升", "value": f"{size} 升"}
                    for size in (200, 300, 400, 500)] + [{"label": "容量不限", "value": "容量不限"}],
    },
    "air_conditioner": {
        "question": "需要几匹的空调？",
        "options": [{"label": f"{size} 匹", "value": f"{size} 匹"}
                    for size in ("1", "1.5", "2", "3")] + [{"label": "匹数不限", "value": "匹数不限"}],
    },
    "washer": {
        "question": "需要多大洗涤容量？",
        "options": [{"label": f"{size} 公斤", "value": f"{size} 公斤"}
                    for size in (8, 10, 12)] + [{"label": "容量不限", "value": "容量不限"}],
    },
}

# 槽位「不限」话术 → 对应 kind。用于判断用户是在跳过追问，
# 而不是真的报了一个规格。
SLOT_UNLIMITED_WORDS = ("尺寸不限", "容量不限", "匹数不限", "面积不限")


def _now_iso() -> str:
    """当前时间的 ISO 字符串，统一用 UTC 时区，避免跨时区比较出错。"""
    return datetime.now(timezone.utc).isoformat()


def _empty_state() -> dict:
    """新会话的初始状态。

    字段：
        constraints  上一轮的约束 dict（结构同 Constraints.to_dict）；
                     None 表示还没提取到任何条件。
        asked        已经问过的澄清主题（budget / slot / category），
                     长度达到 2 就不再追问。
        pending      最近一次追问的主题；用户下一轮回答时用来识别
                     「5000」这种只有数字的预算回答。
        turn         已完成的用户轮数。
        recent_user  最近 3 条用户原话，只用于「先报规格、后说品类」时补解析。
    """
    return {"version": 2, "constraints": None, "asked": [], "pending": "", "turn": 0,
            "recent_user": []}


# ------------------------------------------------------------
# 会话读写
# ------------------------------------------------------------

def _fetch_session(cur, session_id: str):
    """按 id 读会话；不存在返回 None。SQL 集中在这里，方便以后加 user 校验。"""
    cur.execute("""
        SELECT id, user_id, agent, state, created_at, updated_at
          FROM conv_session WHERE id = %s
    """, (session_id,))
    return cur.fetchone()


def _messages(cur, session_id: str, limit: int = 60) -> list[dict]:
    """读最近 N 条消息，按 id 正序返回。

    只取最近 60 条：演示会话不会太长，同时避免一次把整段历史返回给前端。
    返回结构：{id, role, content, payload, created_at}。
    """
    cur.execute("""
        SELECT id, role, content, payload, created_at
          FROM conv_message
         WHERE session_id = %s
         ORDER BY id DESC
         LIMIT %s
    """, (session_id, limit))
    rows = cur.fetchall()[::-1]
    return [{
        "id": row[0], "role": row[1], "content": row[2],
        "payload": row[3] or {}, "created_at": row[4].isoformat(),
    } for row in rows]


DEFAULT_GREETING = (
    "你好，我是导购助手。说说你想看什么家电、预算和尺寸，"
    "我会只从在售商品和说明书参数里找答案，并标出出处。"
)


def create_session(user_id: str = DEFAULT_USER_ID, agent: str = "shopping",
                   state: dict | None = None, greeting: str | None = None) -> dict:
    """新建会话，写入一条欢迎语，返回会话 id 与初始状态。

    参数：
        user_id   会话归属的演示身份；
        agent     'shopping'（默认，行为与 P3-C 完全一致）/ 'aftersales'；
        state     初始状态；None 时用导购的空状态（保持旧调用方语义）；
        greeting  欢迎语；None 时用导购默认话术。

    欢迎语也入库：前端刷新后用 GET 拉历史，能保持一致的首屏。
    """
    session_id = str(uuid.uuid4())
    state = dict(state) if state is not None else _empty_state()
    greeting = greeting or DEFAULT_GREETING
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("""
            INSERT INTO conv_session (id, user_id, agent, state)
            VALUES (%s, %s, %s, %s::jsonb)
        """, (session_id, user_id, agent, json.dumps(state, ensure_ascii=False)))
        cur.execute("""
            INSERT INTO conv_message (session_id, role, content, payload)
            VALUES (%s, 'assistant', %s, %s::jsonb)
        """, (session_id, greeting,
              json.dumps({"kind": "greeting", "agent": agent}, ensure_ascii=False)))
        cur.execute("""
            SELECT id, role, content, payload, created_at
              FROM conv_message WHERE session_id = %s ORDER BY id
        """, (session_id,))
        messages = [{
            "id": row[0], "role": row[1], "content": row[2],
            "payload": row[3] or {}, "created_at": row[4].isoformat(),
        } for row in cur.fetchall()]
    return {"session_id": session_id, "user_id": user_id, "state": state,
            "messages": messages, "notice": store.DEMO_NOTICE}


def get_session(session_id: str, user_id: str | None = None) -> dict | None:
    """读取会话与最近消息；不存在或不属于该用户返回 None（HTTP 转 404）。

    user_id 为 None 时不做归属校验，仅供内部脚本/测试使用；
    HTTP 入口始终传入请求头解析出的身份，避免读到别人的会话。
    """
    with pg.connect() as conn, conn.cursor() as cur:
        row = _fetch_session(cur, session_id)
        if row is None or (user_id is not None and row[1] != user_id):
            return None
        messages = _messages(cur, session_id)
    return {
        "session_id": row[0], "user_id": row[1], "agent": row[2],
        "state": row[3] or {}, "created_at": row[4].isoformat(),
        "updated_at": row[5].isoformat(), "messages": messages,
        "notice": store.DEMO_NOTICE,
    }


# ------------------------------------------------------------
# 约束合并
# ------------------------------------------------------------

def _category_name(categories: list[dict], category_id: str | None) -> str | None:
    """品类 id → 中文名；找不到返回 None，不抛异常（旧品类可能已下架）。"""
    if not category_id:
        return None
    return next((c["name"] for c in categories if c["id"] == category_id), category_id)


def _apply_budget(merged: guide.Constraints, fresh: guide.Constraints,
                  message: str, pending: str) -> None:
    """把本轮的预算合并进累计约束。

    优先级：
        ① 明确取消（不限预算）→ 清空；
        ② 本轮解析出预算 → 覆盖上一轮；
        ③ 上一轮在追问预算，用户只回了「5000」这种裸数字 → 当成上限；
        ④ 都没有 → 保留上一轮预算。
    """
    if any(word in message for word in CANCEL_BUDGET_WORDS):
        merged.budget_min = None
        merged.budget_max = None
        merged.budget_raw = ""
        return
    if fresh.budget_min is not None or fresh.budget_max is not None:
        merged.budget_min, merged.budget_max = fresh.budget_min, fresh.budget_max
        merged.budget_raw = fresh.budget_raw
        return
    if pending == "budget":
        # 追问后的裸数字回答：「5000」「5 千」不带宽窄词，规则默认不认，
        # 这里只在明确处于预算追问时补一条兜底，避免把商品型号数字误当预算。
        match = re.fullmatch(r"\s*(\d{3,6})\s*(万)?\s*", message)
        if match:
            value = float(match.group(1)) * (10000 if match.group(2) else 1)
            merged.budget_min, merged.budget_max = None, value
            merged.budget_raw = message.strip()


def _merge_slots(merged: guide.Constraints, new_slots: list[guide.Slot]) -> None:
    """把本轮槽位合并进累计约束：同 kind 覆盖，不同 kind 追加。

    每个品类只允许一个槽位（与单轮规则一致），所以这里不会再追加同 kind 的第二个。
    """
    by_kind = {slot.kind: slot for slot in merged.slots}
    for slot in new_slots:
        by_kind[slot.kind] = slot
    merged.slots = list(by_kind.values())


def merge_constraints(previous: guide.Constraints | None, message: str,
                      extractor: str = "rule",
                      pending: str = "",
                      history: list[str] | None = None) -> tuple[guide.Constraints, dict]:
    """把本轮输入合并进上一轮约束，返回 (累计约束, 抽取元信息)。

    合并规则（也是多轮最容易出错的地方）：
        · **品类**：本轮提到就切品类；切了品类清掉旧槽位（空调不能继承冰箱容量）；
          本轮没提就沿用上一轮品类，并用上一轮品类解析「300 升」这类裸槽位；
        · **迟到的规格**：用户可能先说「300 升」、下一轮才说「冰箱」。
          没品类时槽位无法解析，所以历史用户消息会暂存，等品类确定后补解析；
          用当前品类重新解析历史消息是安全的：单位不匹配的品类自然解析不出结果；
        · **多品类**：本轮同时提多个 → 记为歧义，清空品类，交给追问；
        · **预算**：本轮有就覆盖；「不限预算」清空；追问后裸数字按上限；
        · **槽位**：同 kind 覆盖，不兼容品类的旧槽位在切品类时丢弃；
        · **能效/有货**：本轮提到才改，否则继承。

    history 是本轮之前的最近几条用户原话（不含本轮），只用于补解析迟到的规格。
    """
    fresh, meta = guide.extract(message, extractor)
    if previous is None:
        return fresh, meta

    # 深拷贝用 dataclass 重建，避免直接改到调用方持有的对象。
    merged = guide.Constraints.from_dict(previous.to_dict())
    past = list(history or [])

    # ⓪ 否定与场景：否定取并集；用户重新正面提到某个被排除项时，解除该排除。
    merged.excluded_energy_levels = list(dict.fromkeys(
        [*merged.excluded_energy_levels, *fresh.excluded_energy_levels]))
    merged.excluded_categories = list(dict.fromkeys(
        [*merged.excluded_categories, *fresh.excluded_categories]))
    if fresh.category and fresh.category in merged.excluded_categories:
        merged.excluded_categories = [cid for cid in merged.excluded_categories
                                      if cid != fresh.category]
    if fresh.energy_level and fresh.energy_level in merged.excluded_energy_levels:
        merged.excluded_energy_levels = [level for level in merged.excluded_energy_levels
                                          if level != fresh.energy_level]
    merged.negation_warning = fresh.negation_warning
    if fresh.scenario:
        merged.scenario = fresh.scenario
        merged.scenario_name = fresh.scenario_name
        merged.scenario_keywords = list(fresh.scenario_keywords)
    # 如果上一轮品类被本轮明确排除，先清掉，避免「不要冰箱」后还筛冰箱。

    # ① 品类与歧义
    if fresh.ambiguous_categories:
        merged.category = None
        merged.category_name = None
        merged.ambiguous_categories = list(fresh.ambiguous_categories)
        merged.slots = []
    elif fresh.category:
        switching = merged.category is not None and fresh.category != merged.category
        if switching:
            # 明确换品类：旧槽位和旧品类下的历史规格都不再适用。
            merged.slots = []
            past = []
        merged.category = fresh.category
        merged.category_name = fresh.category_name
        merged.ambiguous_categories = []
        # 先按时间顺序补解析历史，再解析本轮，保证最新说法覆盖旧说法。
        for text in [*past, message]:
            _merge_slots(merged, guide.parse_slots(text, fresh.category))
    else:
        # 本轮没提品类：沿用上一轮，并用上一轮品类解析槽位。
        # 但「不要冰箱」这种否定会把上一轮品类清掉，交给下一轮追问。
        merged.ambiguous_categories = []
        if merged.category and merged.category in fresh.excluded_categories:
            merged.category = None
            merged.category_name = None
            merged.slots = []
        if merged.category:
            _merge_slots(merged, guide.parse_slots(message, merged.category))

    # ② 预算
    _apply_budget(merged, fresh, message, pending)

    # ③ 能效与有货
    if fresh.energy_level:
        merged.energy_level = fresh.energy_level
    # 取消话术要先判断：「有货没货都行」本身含「有货」，
    # 若先看 fresh.in_stock 会被误判成「只要现货」，取消永远不生效。
    if any(word in message for word in CANCEL_STOCK_WORDS):
        merged.in_stock = False
    elif fresh.in_stock:
        merged.in_stock = True

    merged.message = message
    return merged, meta


# ------------------------------------------------------------
# 结构化追问
# ------------------------------------------------------------

def _category_options(categories: list[dict],
                      names: list[str] | None = None) -> list[dict]:
    """品类追问选项：优先用用户刚提到的歧义品类，否则给全部在售品类。"""
    if names:
        return [{"label": name, "value": name} for name in names]
    return [{"label": c["name"], "value": c["name"]} for c in categories]


def build_clarification(constraints: guide.Constraints, result: dict,
                        asked: list[str], categories: list[dict]) -> dict | None:
    """决定这一轮要不要追问、问什么，返回结构化问题或 None。

    规则：
        · 已经有 2 次追问 → 不再问；
        · 品类歧义 / 没识别出品类 → 问品类（这属于前置条件，先问）；
        · 没有候选 → 只给放宽建议，不继续追问；
        · 有候选但没预算 → 问预算（选项式）；
        · 有候选、有预算但没规格 → 问尺寸/容量（选项式）；
        · 用户跳过过的话题不再问。

    返回结构：
        {topic, question, options: [{label, value}]}
    """
    if len(asked) >= 2:
        return None

    if result.get("mode") == "recommend" and result.get("refused"):
        if constraints.ambiguous_categories:
            return {
                "topic": "category",
                "question": "这两个品类先看哪一个？",
                "options": _category_options(categories,
                                             constraints.ambiguous_categories),
            }
        if not constraints.category:
            return {
                "topic": "category",
                "question": "你想看哪类家电？",
                "options": _category_options(categories),
            }
        # 有品类但无候选：放宽建议比追问更有用，不占用追问次数。
        return None

    if result.get("mode") != "recommend" or result.get("refused"):
        return None

    if (constraints.budget_min is None and constraints.budget_max is None
            and "budget" not in asked):
        return {
            "topic": "budget",
            "question": "预算大概在哪个区间？我可以按上限缩小范围。",
            "options": BUDGET_OPTIONS,
        }

    slot_kind = CATEGORY_SLOT_KIND.get(constraints.category or "")
    if slot_kind and not constraints.slots and "slot" not in asked:
        spec = SLOT_OPTIONS.get(constraints.category or "")
        if spec:
            return {"topic": "slot", "question": spec["question"],
                    "options": spec["options"]}
    return None


def _is_skip(message: str) -> bool:
    """用户是否在跳过追问（「不限」「跳过」「就这些」）。

    只用于把追问主题记为已问，不修改已有约束。
    """
    text = (message or "").strip()
    return (any(word in text for word in SKIP_WORDS)
            or any(word in text for word in SLOT_UNLIMITED_WORDS))


# ------------------------------------------------------------
# 单轮处理
# ------------------------------------------------------------

def _constraints_from_state(state: dict) -> guide.Constraints | None:
    """从会话 state 还原上一轮约束；没有则返回 None。"""
    data = state.get("constraints")
    return guide.Constraints.from_dict(data) if data else None


def _history_payload(result: dict) -> dict:
    """助手消息入库时只存摘要，不存完整候选卡片。

    为什么：卡片里带参数、出处、理由，几十条消息后会让 JSONB 膨胀；
    历史渲染只需要「这轮说了什么、是否拒答、有哪些候选」。
    """
    return {
        "mode": result.get("mode"),
        "refused": bool(result.get("refused")),
        "candidate_ids": [c.get("product_id") for c in result.get("candidates") or []],
        "clarification": result.get("clarification"),
        "relaxations": result.get("relaxations") or [],
    }


def handle_message(session_id: str, message: str, limit: int = 3,
                   extractor: str = "rule", user_id: str | None = None) -> dict | None:
    """处理一轮对话：合并约束 → 分流 → 追问 → 落库。

    返回给前端的结构 = 单轮 answer（与 /guide 相同）+ 两个附加字段：
        clarification  结构化追问（可能为 None）
        session        {id, turn, asked, pending}

    会话不存在或不属于 user_id 返回 None（HTTP 404）；
    message 为空按单轮规则追问，不写会话状态。
    """
    message = (message or "").strip()
    with pg.connect() as conn, conn.cursor() as cur:
        row = _fetch_session(cur, session_id)
        if row is None or (user_id is not None and row[1] != user_id):
            return None
        state = row[3] or _empty_state()
        # 兼容旧状态/手工写入：缺字段时补默认值，避免 KeyError。
        for key, default in _empty_state().items():
            state.setdefault(key, default)

        if not message:
            result = guide.guide("", limit, "rule")
            result["clarification"] = None
            result["session"] = {"id": session_id, "user_id": row[1],
                                 "turn": state["turn"],
                                 "asked": state["asked"], "pending": state["pending"]}
            return result

        categories = store.categories()
        previous = _constraints_from_state(state)
        pending = state.get("pending") or ""
        # 只带最近 3 条用户原话：够覆盖「规格先说、品类后说」，又不会无限增长。
        history = list(state.get("recent_user") or [])[-3:]
        constraints, meta = merge_constraints(previous, message, extractor,
                                              pending, history)

        # 回答/跳过一次追问后，pending 清空；asked 保留「问过」的记录。
        if pending and (_is_skip(message)
                        or (pending == "budget"
                            and (constraints.budget_max is not None
                                 or constraints.budget_min is not None))
                        or (pending == "category" and constraints.category)
                        or (pending == "slot" and constraints.slots)):
            pending = ""

        result = guide.respond(constraints, message, limit, meta)

        asked = list(state.get("asked") or [])
        clarification = build_clarification(constraints, result, asked, categories)
        if clarification:
            asked.append(clarification["topic"])
            pending = clarification["topic"]
            # 单轮回复里的自由文本追问换成结构化问题，避免同一件事问两遍。
            result["next_question"] = clarification["question"]
        elif _is_skip(message):
            # 用户明确跳过：把当前 pending 记为已问，下一轮不再重复。
            pending = ""
        result["clarification"] = clarification
        result["session"] = {"id": session_id, "user_id": row[1],
                             "turn": state["turn"] + 1,
                             "asked": asked, "pending": pending}

        # 落库：先写用户消息，再写工具消息（每条 trace 一条），最后写助手回复。
        cur.execute("""
            INSERT INTO conv_message (session_id, role, content, payload)
            VALUES (%s, 'user', %s, %s::jsonb)
        """, (session_id, message,
              json.dumps({"extractor": meta}, ensure_ascii=False)))
        for entry in result.get("trace") or []:
            cur.execute("""
                INSERT INTO conv_message (session_id, role, content, payload)
                VALUES (%s, 'tool', %s, %s::jsonb)
            """, (session_id, entry.get("tool", "tool"),
                  json.dumps(entry, ensure_ascii=False, default=str)))
        cur.execute("""
            INSERT INTO conv_message (session_id, role, content, payload)
            VALUES (%s, 'assistant', %s, %s::jsonb)
        """, (session_id, result.get("reply", ""),
              json.dumps(_history_payload(result), ensure_ascii=False, default=str)))

        new_state = {
            "version": 2,
            "constraints": constraints.to_dict(),
            "asked": asked,
            "pending": pending,
            "turn": state["turn"] + 1,
            # 保留最近 3 条，供下一轮在品类确定后补解析迟到的规格。
            "recent_user": [*history, message][-3:],
        }
        cur.execute("""
            UPDATE conv_session SET state = %s::jsonb, updated_at = now()
             WHERE id = %s
        """, (json.dumps(new_state, ensure_ascii=False, default=str), session_id))
    return result
