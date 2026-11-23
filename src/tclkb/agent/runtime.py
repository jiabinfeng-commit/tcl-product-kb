"""运行时：把图接到 HTTP、SSE 与 ``conv_*`` 投影上。

职责边界
--------
    · 会话生命周期（建会话、查会话、按身份隔离）；
    · 图外的前置守卫（红线不模型、不检索）；
    · 把图的中间更新翻译成 SSE 事件（前端时间线）；
    · 一轮结束后把结果投影进 ``conv_message`` / ``conv_session.state``。

一条硬规则：**图状态是唯一真相，``conv_*`` 只是只读投影**（docs/31 §11）。
所以这里只做「读图状态 → 写投影」，任何地方都不允许反向改图状态；
投影失败只告警，不影响用户已经看到的回答。
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Iterator

from langgraph.errors import GraphRecursionError

from . import events
from .verify import collect_final_evidence

# 新会话的欢迎语。固定模板，不含任何商品事实，因此不需要证据校验。
GREETING = ("你好，我是星澜智能客服。可以帮你选型号、查参数与说明书、看订单和售后。"
            "直接说需求就行，比如「4000 以内的 55 寸电视」。")

# 会话表 agent 列的取值。conv_session.agent 有 CHECK 约束（shopping/aftersales/qa），
# 走 Agent 的会话仍记为 shopping，用 state 里的 p10 标记区分，避免改约束影响旧数据。
SESSION_AGENT = "shopping"


@dataclass(slots=True)
class RuntimeConfig:
    """运行参数，全部来自 config/settings.yaml 的 agent 段（不写死）。"""

    enabled: bool = True            # 总开关；关掉后接口返回 503
    max_steps: int = 6              # 单轮工具预算
    turn_timeout: float = 20.0      # 单轮软超时（秒）
    recursion_limit: int = 20       # 图递归上限；一个工具步消耗 2 个 superstep
    max_messages: int = 12          # 上下文条数上限
    checkpoint: str = "memory"      # memory | postgres
    model_decision: str = ""        # 决策模型名；空串沿用 models.generator
    model_compose: str = ""         # 表达模型名；空串沿用 models.generator


def load_runtime_config() -> RuntimeConfig:
    """从 settings.yaml 读取 Agent 配置；配置缺失时用默认值。"""
    from ..config.loader import load_settings

    agent = getattr(load_settings(), "agent", None)
    if agent is None:  # 老配置文件没有 agent 段
        return RuntimeConfig()
    return RuntimeConfig(enabled=bool(agent.enabled), max_steps=int(agent.max_steps),
                         turn_timeout=float(agent.turn_timeout),
                         recursion_limit=int(agent.recursion_limit),
                         max_messages=int(agent.max_messages),
                         checkpoint=str(agent.checkpoint),
                         model_decision=str(agent.model_decision or ""),
                         model_compose=str(agent.model_compose or ""))


def _dsn() -> str:
    """从配置与环境变量拼出 PostgresSaver 用的 DSN（密码不落盘）。"""
    from ..storage import pg

    info = pg.pg_info()
    return info.dsn(pg._password())  # noqa: SLF001 - 复用同一处密码读取逻辑


# checkpointer 的四张表由 ``PostgresSaver.setup()`` 自动创建，**不带任何注释**。
# 它们恰恰是排查「会话为什么续不上 / 状态为什么丢了」的第一现场，必须在库里
# 直接看得懂，而不是让人去翻 LangGraph 源码。结构固定（字符串/JSONB/bytea），
# 所以注释写死在代码里，启动时幂等刷一遍。
CHECKPOINT_COMMENTS: tuple[tuple[str, str, dict[str, str]], ...] = (
    (
        "checkpoints",
        "LangGraph 检查点：每个线程在每个节点执行后的状态快照（会话续跑的真相来源）",
        {
            "thread_id": "会话线程号；与 conv_session.agent_thread_id 一一对应",
            "checkpoint_ns": "命名空间；单图对话为空串，子图会带命名前缀",
            "checkpoint_id": "检查点 id；每次节点执行后追加，按字典序递增",
            "parent_checkpoint_id": "上一个检查点 id；回溯与时间旅行用",
            "type": "快照的序列化类型（msgpack/json）",
            "checkpoint": "状态快照本体：messages / observations / pending_action 等",
            "metadata": "写入方元数据：来源节点、步数、写入时间等",
        },
    ),
    (
        "checkpoint_blobs",
        "LangGraph 检查点的大字段分片：channel 的版本化二进制值（消息、工具输出等）",
        {
            "thread_id": "会话线程号；与 checkpoints 对应",
            "checkpoint_ns": "命名空间；与 checkpoints.checkpoint_ns 对应",
            "channel": "状态通道名，如 messages / observations / answer",
            "version": "该通道的版本号；多个 checkpoint 复用同一份 blob 时用",
            "type": "值的序列化类型（msgpack/json 等）",
            "blob": "序列化后的值本体（bytea）",
        },
    ),
    (
        "checkpoint_writes",
        "LangGraph 检查点的待提交写入：记录每个任务对通道的写入，用于崩溃后恢复",
        {
            "thread_id": "会话线程号；与 checkpoints 对应",
            "checkpoint_ns": "命名空间；与 checkpoints.checkpoint_ns 对应",
            "checkpoint_id": "所属检查点 id",
            "task_id": "产生这次写入的图任务 id",
            "idx": "同一任务内多次写入的序号",
            "channel": "被写入的状态通道名",
            "type": "值的序列化类型",
            "blob": "序列化后的写入值（bytea）",
            "task_path": "任务在图中的路径（子图/并行分支定位用）",
        },
    ),
    (
        "checkpoint_migrations",
        "LangGraph 检查点表结构的迁移版本记录（由 PostgresSaver 维护）",
        {"v": "已执行的迁移版本号；升级 LangGraph 后据此判断是否要补迁移"},
    ),
)


def annotate_checkpoint_tables(conn) -> None:
    """给 checkpointer 自建的四张表补注释（幂等，可重复执行）。

    参数 conn 是 ``PostgresSaver`` 使用的同一条 autocommit 连接。
    注释失败只告警、不影响检查点读写——注释是给人看的元数据，
    不该因为它让「会话续跑」这个核心能力降级。
    """
    from psycopg import sql

    try:
        with conn.cursor() as cur:
            for table, table_comment, columns in CHECKPOINT_COMMENTS:
                # COMMENT 语句不接受 %s 占位符（它要的是字面量），
                # 只能用 psycopg.sql 的 Identifier/Literal 拼，防注入也保持一致。
                cur.execute(sql.SQL("COMMENT ON TABLE {} IS {}").format(
                    sql.Identifier(table), sql.Literal(table_comment)))
                for column, column_comment in columns.items():
                    cur.execute(sql.SQL("COMMENT ON COLUMN {}.{} IS {}").format(
                        sql.Identifier(table), sql.Identifier(column),
                        sql.Literal(column_comment)))
    except Exception as exc:  # noqa: BLE001 - 注释失败不阻断
        print(f"[warn] checkpointer 表注释写入失败：{exc}")


# 确认/取消的判定词表。只用于图处于暂停态时解读用户这句话的意思：
#   · 命中取消词 → 取消；命中确认词 → 提交；都不是 → 视为「取消并重新提问」
# 整句判定用的短语：去掉标点与空格后「完全相等」才算命中。
# 为什么不用子串匹配「好」「对」这类单字：用户说「你好」「这款好在哪」都会被误判成确认，
# 而确认闸门后面是真写库，误判一次就是多下一单。
STRICT_CONFIRM = ("确认", "确定", "好", "好的", "好吧", "行", "可以", "是", "是的", "对",
                  "嗯", "没问题", "同意", "ok", "okay", "提交", "下单", "加吧", "报修吧")
STRICT_CANCEL = ("取消", "不要", "不要了", "不用", "不用了", "算了", "先不", "别", "否",
                 "不对", "不是", "不确认", "不确定", "不行", "不可以")
# 句子里出现就算取消：否定优先，宁可让用户重说一遍，也不能把「不要」当确认。
CANCEL_PHRASES = ("不要了", "取消", "算了", "不用了", "先不", "别加", "不确认", "不确定",
                  "不是这个", "不对")
# 句子里出现就算确认，但只对短句生效：避免「怎么提交订单」被当成「提交」。
CONFIRM_PHRASES = ("确认", "确定", "同意", "帮我加", "加吧", "下单吧", "报修吧")
# 整句确认的长度上限：只有「一句话就是在表态」才允许真正提交。
# 定在 6 是因为「好的帮我加吧」正好 6 个字，而「算了，先说说保修多久」有 11 个字——
# 后者虽然命中取消词，但用户其实在问新问题，必须按改口处理。
MAX_CONFIRM_LEN = 6


def _interrupt_of(snapshot: Any) -> dict | None:
    """从图快照里取确认闸门的载荷；没有暂停返回 None。

    LangGraph 把它挂在 ``snapshot.tasks[*].interrupts[*].value``；不同小版本
    字段位置偶有差异，所以全部用 getattr 兜底，取不到就当没暂停。
    """
    for task in getattr(snapshot, "tasks", ()) or ():
        for item in getattr(task, "interrupts", ()) or ():
            value = getattr(item, "value", None)
            if isinstance(value, dict):
                return value
    return None


def _normalize_reply(text: str) -> str:
    """去掉空白与标点，供整句比对使用（「好的。」与「好的」应等价）。"""
    value = (text or "").strip().lower()
    for char in " \t\r\n，。！？!?、,.~～…·:：;；":
        value = value.replace(char, "")
    return value


def confirmation_decision(text: str) -> str | None:
    """解读用户对确认卡片的回答：confirm / cancel / None（说了别的事）。

    判断顺序：整句取消 → 句内否定 → 整句确认 → 短句确认。
    先判取消，是因为用户说「不要了，取消」时不能因为句子里含有别的词就落到 None。
    """
    value = _normalize_reply(text)
    if not value:
        return None
    if value in STRICT_CANCEL:
        return "cancel"
    if any(phrase in value for phrase in CANCEL_PHRASES):
        return "cancel"
    if value in STRICT_CONFIRM:
        return "confirm"
    if len(value) <= MAX_CONFIRM_LEN and any(phrase in value for phrase in CONFIRM_PHRASES):
        return "confirm"
    return None


def is_bare_reply(text: str) -> bool:
    """这句话是不是「只在表态」：短到不可能夹带新问题。

    提交与撤销只认这种短句。写操作误判一次就是多下一单，
    宁可让用户把要求再说一遍，也不要把长句里的取消词当成闸门命令。
    """
    return len(_normalize_reply(text)) <= MAX_CONFIRM_LEN


class AgentRuntime:
    """一张图 + 一个会话存储，进程内单例。

    字段：
        graph        编译后的 LangGraph 图
        tools        工具清单（给 SSE 摘要与测试用）
        config       运行参数
        checkpointer 会话状态存储（M1 内存，M2 换 PostgresSaver）
    """

    def __init__(self, graph, tools: list, config: RuntimeConfig, checkpointer: Any = None):
        self.graph = graph
        self.tools = tools
        self.config = config
        self.checkpointer = checkpointer

    # ---------------- 构建 ----------------

    @classmethod
    def build(cls, *, decide_model=None, compose_model=None,
              checkpointer: Any = None) -> "AgentRuntime":
        """按配置组装运行时。

        参数都可注入：离线回归传假模型 + MemorySaver，线上走真实模型。
        """
        from .graph import build_graph
        from .models import build_chat_model
        from .tools import build_tools

        config = load_runtime_config()
        tools = build_tools()
        # 决策与表达可以分模型：决策要选得准，表达要写得快。配置为空时
        # 两者都沿用 models.generator，行为与改造前一致。
        if decide_model is None:
            decide_model = build_chat_model(config.model_decision)
        if compose_model is None:
            # 表达只需要 2–4 句，上限压到 500 tokens：既防止模型偶发写长，
            # 也避免异常长输出把单轮延迟推到 10 秒以上（实测 1200 时的长尾）。
            compose_model = build_chat_model(config.model_compose, max_tokens=500)
        if checkpointer is None:
            checkpointer = cls._build_checkpointer(config)

        graph = build_graph(
            decide_model=decide_model,
            compose_model=compose_model,
            tools=tools,
            checkpointer=checkpointer,
            max_steps=config.max_steps,
            max_messages=config.max_messages,
            recursion_limit=config.recursion_limit,
        )
        return cls(graph=graph, tools=tools, config=config, checkpointer=checkpointer)

    @staticmethod
    def _build_checkpointer(config: RuntimeConfig) -> Any:
        """构造 checkpointer：M1 用内存，M2 用 Postgres。

        postgres 模式失败时**退回内存**并打印告警：演示环境里
        「会话不能续跑」比「服务起不来」好得多；告警让人知道要跑迁移。
        """
        from langgraph.checkpoint.memory import InMemorySaver

        if config.checkpoint != "postgres":
            return InMemorySaver()
        try:
            import psycopg
            from langgraph.checkpoint.postgres import PostgresSaver

            # 显式建长连接并自己持有：from_conn_string 是上下文管理器，
            # 出了 with 就断开，checkpointer 会在下一次请求时报连接已关闭。
            # autocommit=True 是 PostgresSaver 的要求（它自己管理事务边界）。
            conn = psycopg.connect(_dsn(), autocommit=True)
            saver = PostgresSaver(conn)
            # setup() 建 checkpoint_* 四张表（幂等，可重复执行）。
            saver.setup()
            # 自动建的表没有注释，这里补上（幂等，失败只告警）。
            annotate_checkpoint_tables(conn)
            return saver
        except Exception as exc:  # noqa: BLE001 - 降级而不是阻断
            print(f"[warn] PostgresSaver 不可用，退回到内存 checkpointer：{exc}")
            return InMemorySaver()

    # ---------------- 会话 ----------------

    def create_session(self, user_id: str) -> dict:
        """新建 Agent 会话，返回 {session_id, thread_id, greeting, messages}。

        thread_id 直接复用 session_id：两者一一对应，投影与续跑都不需要
        额外映射；`agent_thread_id` 列显式记下它，方便以后解耦。
        """
        from ..storage import pg

        session_id = uuid.uuid4().hex
        state = {"p10": True, "version": 1}
        with pg.connect() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO conv_session (id, user_id, agent, state, agent_thread_id)
                VALUES (%s, %s, %s, %s::jsonb, %s)
                """,
                (session_id, user_id, SESSION_AGENT, json.dumps(state), session_id),
            )
        return {"session_id": session_id, "thread_id": session_id,
                "greeting": GREETING, "messages": [], "notice": self._demo_notice()}

    def get_session(self, session_id: str, user_id: str) -> dict | None:
        """读取会话与最近消息；不属于当前身份返回 None（接口层转 404）。

        只读 ``conv_*``，不碰图状态：图是真相，但页面只需要展示投影。
        """
        from ..storage import pg

        with pg.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT agent_thread_id FROM conv_session WHERE id = %s AND user_id = %s",
                        (session_id, user_id))
            row = cur.fetchone()
            if row is None:
                return None
            thread_id = row[0] or session_id
            cur.execute("""
                SELECT role, content, payload, created_at
                  FROM conv_message WHERE session_id = %s ORDER BY id DESC LIMIT 40
            """, (session_id,))
            rows = cur.fetchall()
        messages = [{"role": role, "content": content,
                     "payload": payload or {},
                     "created_at": created.isoformat()}
                    for role, content, payload, created in reversed(rows)]
        return {"session_id": session_id, "thread_id": thread_id,
                "messages": messages, "notice": self._demo_notice()}

    def pending_action(self, session_id: str, user_id: str) -> dict | None:
        """当前线程是否停在确认闸门；是则返回前端渲染按钮需要的信息。

        为什么要有这个查询：确认卡片是「上一轮结束时画出来的」，
        刷新页面后投影里只有那句话、没有按钮。用户明明还能输入「确认」提交，
        但界面上找不到入口，看起来像卡住了。这里直接读图状态（真相在 checkpointer），
        不额外存一份到投影表里——存两份迟早不一致。

        返回 ``{kind, summary, ask}``，与 SSE 里 ``confirm.request`` 的载荷同构，
        前端复用同一个渲染分支。
        """
        session = self.get_session(session_id, user_id)
        if session is None:
            return None
        config = {"configurable": {"thread_id": session["thread_id"]}}
        payload = self._pending_interrupt(config)
        if payload is None:
            return None
        return {"kind": payload.get("kind"), "summary": payload.get("summary"),
                "ask": payload.get("ask")}

    @staticmethod
    def _demo_notice() -> str:
        """演示数据提示，和商城其它接口保持同一句话。"""
        from ..shop import store

        return store.DEMO_NOTICE

    # ---------------- 一轮对话 ----------------

    def iter_turn(self, session_id: str, message: str, user_id: str,
                  cart_token: str = "",
                  cancelled: "threading.Event | None" = None
                  ) -> Iterator[tuple[str, dict]]:
        """跑一轮，产出 (事件名, 载荷)。

        顺序：turn.start → (红线拦截 | 图事件) → answer.delta… → answer.final → turn.end。
        这里不写 HTTP，纯迭代器，方便 API 层、测试和离线回放共用。

        M2 起多了一种入口状态：上一轮停在确认闸门（interrupt）时，
        这句话要么是「确认/取消」，要么是用户改了口。前两种直接恢复图，
        最后一种先静默取消旧动作，再按新问题跑一轮。
        """
        started = time.perf_counter()
        session = self.get_session(session_id, user_id)
        if session is None:
            yield events.ERROR, {"code": "not_found", "message": "会话不存在",
                                 "recoverable": False}
            return

        text = (message or "").strip()
        if not text:
            yield events.ERROR, {"code": "invalid_args", "message": "消息不能为空",
                                 "recoverable": True}
            return

        turn_id = uuid.uuid4().hex
        thread_id = session["thread_id"]
        config = {"configurable": {"thread_id": thread_id},
                  "recursion_limit": self.config.recursion_limit}
        yield events.TURN_START, {"turn_id": turn_id, "session_id": session_id}

        # ---- 图外守卫：红线不进图、不调模型（docs/31 §9） ----
        handoff = self._guard(text)
        if handoff:
            yield events.PHASE, {"name": "thinking"}
            yield events.ANSWER_FINAL, {
                "text": handoff, "evidence": [], "compose": "handoff",
                "degraded": False, "notice": self._demo_notice(),
            }
            yield events.TURN_END, {"turn_id": turn_id, "steps": 0,
                                    "latency_ms": int((time.perf_counter() - started) * 1000)}
            self._project(session_id, turn_id, text, handoff, [], steps=0, degraded=False)
            return

        events_out: list[tuple[str, dict]] = []
        summary: dict = {}
        pending = self._pending_interrupt(config)
        decision = confirmation_decision(text)
        # 整句就是一句「确认/取消」吗？只有这种短句才会真正提交或撤销；
        # 夹带了别的问题（「算了，先说说保修」）一律按改口处理。
        brief = is_bare_reply(text)

        # ---- 没有待确认动作却回了「确认 / 取消」：上一步已经处理完了 ----
        # 为什么在进图前拦下：这时图里没有草稿，模型只能靠猜；真实模型会答出
        # 「麻烦把型号再发一下」这类与事实相反的话。确定性回答既便宜又不会说错。
        if pending is None and decision is not None and brief:
            note = ("这一步已经处理完了，没有重复提交。还需要我做别的吗？"
                    if decision == "confirm" else "当前没有等你确认的操作。需要我做点什么？")
            yield events.PHASE, {"name": "thinking"}
            yield events.ANSWER_FINAL, {
                "text": note, "evidence": [], "compose": "fallback",
                "degraded": False, "notice": self._demo_notice(),
                "verify_note": "", "confirm": None, "cart_token": cart_token,
            }
            yield events.TURN_END, {"turn_id": turn_id, "steps": 0,
                                    "latency_ms": int((time.perf_counter() - started) * 1000)}
            self._project(session_id, turn_id, text, note, [], steps=0, degraded=False)
            return

        if pending is not None:
            if decision is None or not brief:
                # 用户没说「确认/取消」，或者一边说「算了」一边问了新问题：
                # 先静默取消旧动作（不发事件），再把这句话当成普通问题跑一轮。
                # 取消这轮的回答不展示，避免两段回答互相打断。
                self._run(config, turn_id, user_id, cart_token, resume="cancel",
                          cancelled=cancelled)
            else:
                events_out, summary = self._run(config, turn_id, user_id, cart_token,
                                                resume=decision, cancelled=cancelled)

        if not events_out:
            # 普通一轮（含「静默取消后重新提问」）：新的用户消息进 state.messages。
            events_out, summary = self._run(config, turn_id, user_id, cart_token,
                                            message=text, cancelled=cancelled)

        final_answer = summary.get("answer") or ""
        final_observations = summary.get("observations") or []
        final_steps = int(summary.get("steps") or 0)
        final_degraded = bool(summary.get("degraded"))
        final_note = str(summary.get("verify_note") or "")

        # 客户端已经断开：不再推送事件，但投影照常写——用户刷新页面时
        # 还能看到这一轮的结果，只是当时没有收到。
        if cancelled is not None and cancelled.is_set():
            try:
                self._project(session_id, turn_id, text, final_answer,
                              final_observations, steps=final_steps,
                              degraded=final_degraded, confirm=summary.get("confirm"))
            except Exception as exc:  # noqa: BLE001
                print(f"[warn] 断连后的会话投影失败：{exc}")
            return

        for event_name, payload in events_out:
            yield event_name, payload

        for chunk in events.chunk_text(final_answer):
            yield events.ANSWER_DELTA, {"text": chunk}

        yield events.ANSWER_FINAL, {
            "text": final_answer,
            "evidence": collect_final_evidence(final_observations),
            "compose": "fallback" if final_degraded else "agent",
            "degraded": final_degraded,
            "notice": self._demo_notice(),
            "verify_note": final_note,
            # 待确认动作：前端据此渲染「确认 / 取消」两个按钮。
            "confirm": summary.get("confirm"),
            # 新建购物车时把令牌带回去，前端存进 localStorage 才能看到同一辆车。
            "cart_token": summary.get("cart_token") or "",
        }

        latency = int((time.perf_counter() - started) * 1000)
        yield events.TURN_END, {"turn_id": turn_id, "steps": final_steps, "latency_ms": latency}

        # ---- 投影（失败只告警，不影响已经发出的回答） ----
        try:
            self._project(session_id, turn_id, text, final_answer,
                          final_observations, steps=final_steps, degraded=final_degraded,
                          confirm=summary.get("confirm"))
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] Agent 会话投影失败：{exc}")

    def _run(self, config: dict, turn_id: str, user_id: str, cart_token: str,
             *, message: str = "", resume: str | None = None,
             cancelled: "threading.Event | None" = None
             ) -> tuple[list[tuple[str, dict]], dict]:
        """执行图并收集事件，返回 (事件列表, 状态摘要)。

        为什么先收集再发出：暂停（interrupt）与「静默取消」都需要在**跑完之后**
        才知道这一轮要不要发事件；边跑边发就收不回来了。
        事件都是小字典，一轮最多几十条，收集的代价可以忽略。

        参数：
            message  本轮用户消息；resume 为空时用它构造初始状态
            resume   "confirm"/"cancel"；非空时用 Command(resume=...) 恢复暂停的图
        """
        from langgraph.types import Command

        from .state import initial_state

        # 已经发过 tool.result 的观测条数，作为切分「新观测」的基线。
        # 新的一轮：initial_state 把 observations 重置成 []（state.py 的约定：
        #   证据域只覆盖本轮），所以基线必须是 0；若沿用上一轮残留的条数，
        #   本轮唯一的工具结果会被切掉，前端时间线上看不到任何 step。
        # 恢复的一轮（Command(resume=...)）：状态原样保留，基线取当前累积条数，
        #   否则会把上一轮已经发过的 tool.result 再发一遍。
        observed = self._observation_count(config) if resume else 0
        out: list[tuple[str, dict]] = [(events.PHASE, {"name": "thinking"})]
        deadline = time.perf_counter() + self.config.turn_timeout

        payload_in = (Command(resume=resume) if resume
                      else initial_state(message, user_id=user_id, turn_id=turn_id,
                                         cart_token=cart_token))
        try:
            # 开始前就断开：连第一个节点都不跑，模型调用次数为 0。
            if cancelled is None or not cancelled.is_set():
                for update in self.graph.stream(payload_in, config=config,
                                                stream_mode="updates"):
                    # 执行中断开：模型调用已经在飞，无法撤回；但不再进入后续节点，
                    # 也不继续执行工具。状态照常可读，下一轮从 checkpointer 继续。
                    if cancelled is not None and cancelled.is_set():
                        break
                    for node, payload in (update or {}).items():
                        if node == "__interrupt__":
                            # 暂停也会出现在 updates 里；真正的载荷下面从 snapshot 统一读。
                            continue
                        out.extend(self._translate(node, payload, observed))
                        observed = self._count_observations(node, payload, observed)
                    if time.perf_counter() > deadline:
                        # 软超时：不再等后续节点，直接读当前状态收尾。
                        break
        except GraphRecursionError:
            # 兜底：预算/死循环判断失效时，图递归上限仍能拦住；
            # 此时按当前状态收尾，用户拿到的可能是空正文 → 由调用方兜底话术接住。
            print("[warn] Agent 图触发递归上限，按当前状态收尾")

        try:
            snapshot = self.graph.get_state(config)
        except Exception:  # noqa: BLE001 - 读状态失败不影响已经产生的事件
            snapshot = None
        values = getattr(snapshot, "values", None) or {}
        interrupt_payload = _interrupt_of(snapshot)

        answer = str(values.get("answer") or "").strip()
        confirm = None
        if interrupt_payload is not None:
            # 暂停：这一轮的「回答」就是确认卡片上那句话。
            confirm = {
                "kind": interrupt_payload.get("kind"),
                "summary": interrupt_payload.get("summary"),
                "ask": interrupt_payload.get("ask"),
            }
            answer = str(confirm.get("ask") or "").strip() or \
                "这一步需要你确认后我才能继续。"
            out.append((events.CONFIRM_REQUEST, confirm))
        if not answer:
            answer = "这个问题我暂时没能查到可靠依据，请换个说法，或转人工客服继续处理。"

        observations = values.get("observations") or []
        # 购物车令牌：commit_add_to_cart 的返回里带新令牌，取最后一条即可。
        cart_token_out = ""
        for observation in reversed(observations):
            value = (observation.get("data") or {}).get("cart_token")
            if value:
                cart_token_out = str(value)
                break

        summary = {
            "answer": answer,
            "observations": observations,
            "steps": int(values.get("step_count") or 0),
            "degraded": bool(values.get("degraded")),
            # verify_note 只在最后一次校验失败时非空，随 answer.final 一起下发；
            # 不展示给用户，但排障与评测都需要它。
            "verify_note": str(values.get("verify_note") or ""),
            "confirm": confirm,
            "cart_token": cart_token_out,
        }
        return out, summary

    def _observation_count(self, config: dict) -> int:
        """本轮开始前状态里已有的观测条数（新线程为 0）。

        读不到状态时返回 0：宁可多发一条，也不要吞掉本轮的结果。
        """
        try:
            snapshot = self.graph.get_state(config)
        except Exception:  # noqa: BLE001 - 没有 checkpointer 或线程不存在
            return 0
        values = getattr(snapshot, "values", None) or {}
        return len(values.get("observations") or [])

    def _pending_interrupt(self, config: dict) -> dict | None:
        """图是否停在确认闸门；是则返回闸门载荷（取消/确认按钮要显示的内容）。"""
        try:
            snapshot = self.graph.get_state(config)
        except Exception:  # noqa: BLE001 - 没有 checkpointer/线程不存在时当作没暂停
            return None
        return _interrupt_of(snapshot)

    @staticmethod
    def _count_observations(node: str, payload: dict, observed: int) -> int:
        """记录已经发出过 tool.result 的观测条数。

        commit 节点也会追加一条观测（提交/取消的结果），同样要计入，
        否则下一轮时间线里会把旧观测重复发一遍。
        """
        # M3 起工具节点按域命名（tools_guide / tools_order …），统一按前缀判断。
        if not (node.startswith("tools") or node == "commit"):
            return observed
        return len(payload.get("observations") or [])

    @staticmethod
    def _translate(node: str, payload: dict, observed: int):
        """把一个节点的增量翻译成 SSE 事件（工具调用/结果/阶段）。

        单独抽出来是为了让主循环只负责「读流」，事件映射可以单测。
        """
        if node.startswith("plan"):
            for item in payload.get("messages") or []:
                for call in getattr(item, "tool_calls", None) or []:
                    yield events.TOOL_CALL, {
                        "id": call.get("id"),
                        "name": call.get("name"),
                        "args_summary": AgentRuntime._summarize_args(call),
                    }
        elif node.startswith("tools"):
            yield events.PHASE, {"name": "tool"}
            observations = payload.get("observations") or []
            for observation in observations[observed:]:
                yield events.TOOL_RESULT, {
                    "id": observation.get("call_id"),
                    "ok": bool(observation.get("ok")),
                    "summary": AgentRuntime._summarize_result(observation),
                    "evidence_count": len(observation.get("evidence") or []),
                    "tool": observation.get("tool"),
                }
        elif node in {"compose", "verify"}:
            # verify 返回 verify_note 表示打回重写，前端阶段条要重新显示「正在组织回答」。
            if node == "compose" or payload.get("verify_note") or payload.get("degraded"):
                yield events.PHASE, {"name": "composing"}
        elif node == "commit":
            # 提交/取消的结果也进时间线：用户点完确认要看到「已提交」这一行。
            observations = payload.get("observations") or []
            for observation in observations[observed:]:
                yield events.TOOL_RESULT, {
                    "id": observation.get("call_id"),
                    "ok": bool(observation.get("ok")),
                    "summary": AgentRuntime._summarize_result(observation),
                    "evidence_count": len(observation.get("evidence") or []),
                    "tool": observation.get("tool"),
                }


    @staticmethod
    def _summarize_args(call: dict) -> str:
        """工具参数的一行摘要（时间线展示用）。"""
        from .tools import summarize_args

        return summarize_args(call.get("name") or "", call.get("args") or {})

    @staticmethod
    def _summarize_result(observation: dict) -> str:
        """工具结果的一行摘要（时间线展示用）。"""
        from .tools import summarize_result

        return summarize_result(observation)

    @staticmethod
    def _guard(message: str) -> str:
        """图外前置守卫：红线命中就直接转人工，返回固定话术。

        放在图外是刻意的：命中红线时连 router 都不该跑，模型没有机会
        对「拆机」「加制冷剂」这类问题发表任何建议（docs/31 §9）。
        """
        from ..shop.aftersales import redline_hit

        hit = redline_hit(message)
        if not hit:
            return ""
        return (f"你提到的情况涉及「{hit['label']}」，属于必须由专业师傅上门处理的范围，"
                "我不能指导你自己操作。已经记录你的问题，转人工客服会尽快联系你。")

    # ---------------- 投影 ----------------

    def _project(self, session_id: str, turn_id: str, user_message: str, answer: str,
                 observations: list[dict], *, steps: int, degraded: bool,
                 confirm: dict | None = None) -> None:
        """把一轮结果投影进 conv_message / conv_session.state（单事务、幂等）。

        幂等键是 payload->>'turn_id'：同一个 turn 重复投影（重试、流式重放）
        只会有第一份，不会出现两条一样的回复。
        """
        from ..storage import pg

        evidence = collect_final_evidence(observations, limit=20)
        payload = {
            "turn_id": turn_id,
            "evidence": evidence,
            "degraded": degraded,
            "steps": steps,
            "tools": [item.get("tool") for item in observations],
            # 待确认动作随投影一起存：刷新页面后还能继续点确认（图状态里有真令牌）。
            "confirm": confirm,
        }
        with pg.connect() as conn, conn.cursor() as cur:
            cur.execute("""
                SELECT 1 FROM conv_message
                 WHERE session_id = %s AND role = 'assistant'
                   AND payload->>'turn_id' = %s LIMIT 1
            """, (session_id, turn_id))
            if cur.fetchone() is not None:
                return
            cur.execute("""
                INSERT INTO conv_message (session_id, role, content, payload)
                VALUES (%s, 'user', %s, %s::jsonb)
            """, (session_id, user_message, json.dumps({"turn_id": turn_id})))
            cur.execute("""
                INSERT INTO conv_message (session_id, role, content, payload)
                VALUES (%s, 'assistant', %s, %s::jsonb)
            """, (session_id, answer, json.dumps(payload, ensure_ascii=False)))
            cur.execute("""
                UPDATE conv_session
                   SET state = coalesce(state, '{}'::jsonb) || %s::jsonb,
                       updated_at = now()
                 WHERE id = %s
            """, (json.dumps({"steps": steps, "degraded": degraded}), session_id))

    async def astream_turn(self, session_id: str, message: str,
                           user_id: str, cart_token: str = "") -> Any:
        """异步版迭代器：把同步图执行挪到线程，事件经队列回到事件循环。

        为什么不用 `await graph.ainvoke`：图里的工具是同步 psycopg 调用，
        直接在事件循环里跑会噎住所有 SSE 连接（docs/31 §16 风险表）。
        """
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue()
        # 客户端断开时由本协程置位，worker 在图的下一个节点边界退出。
        cancel = threading.Event()

        def worker() -> None:
            """后台线程：跑同步迭代器，把每条事件塞进队列，最后放哨兵。"""
            try:
                for event_name, payload in self.iter_turn(
                        session_id, message, user_id,
                        cart_token=cart_token, cancelled=cancel):
                    loop.call_soon_threadsafe(queue.put_nowait, (event_name, payload))
            except Exception as exc:  # noqa: BLE001 - 异常要变成 error 事件
                if not cancel.is_set():
                    loop.call_soon_threadsafe(queue.put_nowait, (
                        events.ERROR,
                        {"code": "unavailable",
                         "message": f"服务内部错误：{type(exc).__name__}",
                         "recoverable": True},
                    ))
            finally:
                loop.call_soon_threadsafe(queue.put_nowait, None)

        thread = asyncio.to_thread(worker)
        task = asyncio.ensure_future(thread)
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                yield item
        finally:
            # 用户关掉页面或网络断开时，StreamingResponse 会取消这个生成器。
            # 置位后 worker 不再执行新的图节点；本轮已产生的状态与投影仍保留。
            cancel.set()
        await task


_RUNTIME: AgentRuntime | None = None


def get_runtime() -> AgentRuntime:
    """进程内单例：图与 checkpointer 都很重，不能每个请求重新构造。

    第一次调用失败会直接抛出（配置/环境问题应该早点暴露），但异常信息
    不含密钥；构造成功后缓存在模块级变量里。
    """
    global _RUNTIME
    if _RUNTIME is None:
        _RUNTIME = AgentRuntime.build()
    return _RUNTIME


def reset_runtime(runtime: AgentRuntime | None = None) -> AgentRuntime | None:
    """替换/清空单例，供离线测试注入假模型使用。"""
    global _RUNTIME
    _RUNTIME = runtime
    return _RUNTIME
