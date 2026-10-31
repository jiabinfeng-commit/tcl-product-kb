"""P10 M2 离线回归：断点恢复、确认闸门、写操作幂等、投影可重放。

为什么单独一个脚本：`agent_check_graph.py` 测的是「一轮之内」的行为；
M2 新增的能力全部跨轮——图停在 interrupt 上，下一轮（甚至下一个进程）
才继续。这类行为必须用两个 checkpointer 实例来证明，不能在一个循环里断言。

跑法：
    PYTHONPATH=src python3 scripts/agent_check_resume.py

依赖：Postgres（加购/建单/投影都要落库）。连不上时相关用例 skip，
但「红线零模型调用」这类不依赖数据库的用例仍会跑。
"""

from __future__ import annotations

import json
import sys
import unittest
import uuid
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from langchain_core.messages import AIMessage  # noqa: E402
from langgraph.checkpoint.memory import InMemorySaver  # noqa: E402

# 剧本模型与常用构造器统一放在 agent_fixtures（三套离线脚本共用一份，
# 各写一份曾经出现「改一处漏两处」的问题）。
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

from agent_fixtures import (  # noqa: E402
    ScriptedChatModel,
    final,
    payload_of,
    router,
    tool_call,
)

from tclkb.agent import actions, events  # noqa: E402
from tclkb.agent.runtime import AgentRuntime, confirmation_decision  # noqa: E402

# 演示用户：crm_device 与订单都挂在这个身份上（seed 脚本写入）。
DEMO_USER = "demo-user"


def build_runtime(decide: ScriptedChatModel, compose: ScriptedChatModel,
                  checkpointer=None) -> AgentRuntime:
    """用假模型组装运行时；默认内存 checkpointer。

    跨进程恢复的用例会传入自己的 checkpointer（同一份 Postgres 上的两个实例），
    所以这里不能固定用内存版。
    """
    return AgentRuntime.build(decide_model=decide, compose_model=compose,
                              checkpointer=checkpointer or InMemorySaver())


def db_ready() -> bool:
    """数据库是否可用：不可用时依赖落库的用例 skip，而不是报假失败。"""
    try:
        from tclkb.storage import pg

        with pg.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT 1")
        return True
    except Exception:  # noqa: BLE001 - 连不上就是跳过
        return False


def first_sellable_model() -> tuple[str, int] | None:
    """取一个在售商品（型号 + product_id），给加购用例当素材。"""
    from tclkb.shop import store

    found = store.list_products(limit=1)
    products = found.get("products") or []
    if not products:
        return None
    item = products[0]
    return str(item.get("display_model") or item.get("model")), int(item["product_id"])


class TestConfirmationWords(unittest.TestCase):
    """确认词表：宁可判错成「取消」，也不能把「不要了」当成确认。"""

    def test_words(self) -> None:
        """常见说法与拒绝说法要落在正确的分支。"""
        self.assertEqual(confirmation_decision("确认"), "confirm")
        self.assertEqual(confirmation_decision("好的，帮我加吧"), "confirm")
        self.assertEqual(confirmation_decision("取消"), "cancel")
        self.assertEqual(confirmation_decision("不要了，算了"), "cancel")
        self.assertEqual(confirmation_decision("我不确定"), "cancel")
        self.assertIsNone(confirmation_decision("那 65 寸的呢"))

    def test_greeting_is_not_confirm(self) -> None:
        """「你好」这类日常话不能被当成确认：闸门后面是真写库。

        这条曾经真实踩过：子串匹配「好」把「你好」判成确认，
        于是打招呼也会去 resume 待确认的购物车动作。
        """
        self.assertIsNone(confirmation_decision("你好"))
        self.assertIsNone(confirmation_decision("这款好在哪"))
        self.assertIsNone(confirmation_decision("怎么提交订单"))


class TestAddToCartFlow(unittest.TestCase):
    """加购：准备 → 暂停 → 确认 → 提交 → 重复确认不再累加。"""

    @classmethod
    def setUpClass(cls) -> None:
        """准备测试素材；数据库不可用时整类跳过。"""
        if not db_ready():
            raise unittest.SkipTest("数据库不可用，跳过加购用例")
        picked = first_sellable_model()
        if picked is None:
            raise unittest.SkipTest("在售商品为空，跳过加购用例")
        cls.model, cls.product_id = picked
        # 独立用户：避免历史购物车影响断言。
        cls.user = f"resume-test-{uuid.uuid4().hex[:8]}"

    def _cart_quantity(self, token: str) -> int:
        """读取购物车总件数。"""
        from tclkb.shop import order_write

        return int(order_write.get_cart(self.user, token).get("total_quantity") or 0)

    def test_prepare_pauses_then_confirm_commits(self) -> None:
        """第一轮停在确认闸门；第二轮说「确认」才真正写入，且只写一次。"""
        decide = ScriptedChatModel(responses=[
            router("guide"),
            tool_call("prepare_add_to_cart", {"model": self.model, "quantity": 1}, "c1"),
            final("已经加过了"),  # 第三轮（重复确认）用
        ])
        compose = ScriptedChatModel(responses=[
            AIMessage(content="已经帮你加入购物车了，可以到购物车页面结算。"),
            AIMessage(content="这件商品已经在购物车里了，数量没有变化。"),
        ])
        runtime = build_runtime(decide, compose)
        session_id = runtime.create_session(self.user)["session_id"]

        # ---- 第一轮：准备加购 → interrupt ----
        first = list(runtime.iter_turn(session_id, f"把 {self.model} 加入购物车", self.user))
        confirm_events = payload_of(first, events.CONFIRM_REQUEST)
        self.assertEqual(len(confirm_events), 1, "没有发出确认请求")
        self.assertEqual(confirm_events[0]["kind"], "add_to_cart")
        # 暂停那一轮的正文就是草稿里的问句：用户看到的就是「要不要加」。
        self.assertEqual(payload_of(first, events.ANSWER_FINAL)[-1]["text"],
                         confirm_events[0]["ask"])
        self.assertEqual(compose.calls, 0, "暂停的那一轮不该调用表达模型")

        # ---- 第二轮：确认 → commit ----
        second = list(runtime.iter_turn(session_id, "确认", self.user))
        token = payload_of(second, events.ANSWER_FINAL)[-1].get("cart_token") or ""
        self.assertTrue(token, "commit 没有把购物车令牌带回来")
        self.assertEqual(self._cart_quantity(token), 1, "确认后购物车应有 1 件")
        # 时间线要能看到「已提交」这一行
        summaries = [item["summary"] for item in payload_of(second, events.TOOL_RESULT)]
        self.assertTrue(any("加入购物车" in text for text in summaries), summaries)

        # ---- 第三轮：再点一次确认 → 不得重复累加 ----
        third = list(runtime.iter_turn(session_id, "确认", self.user))
        self.assertTrue(payload_of(third, events.ANSWER_FINAL))
        self.assertEqual(self._cart_quantity(token), 1, "重复确认把商品加了两次")

    def test_cancel_does_not_write(self) -> None:
        """点「取消」时不得写入任何购物车条目。"""
        decide = ScriptedChatModel(responses=[
            router("guide"),
            tool_call("prepare_add_to_cart", {"model": self.model, "quantity": 1}, "c2"),
        ])
        compose = ScriptedChatModel(responses=[
            AIMessage(content="好的，这次没有加入购物车，需要的时候随时告诉我。"),
        ])
        runtime = build_runtime(decide, compose)
        session_id = runtime.create_session(self.user)["session_id"]
        list(runtime.iter_turn(session_id, f"把 {self.model} 加入购物车", self.user))
        result = list(runtime.iter_turn(session_id, "取消", self.user))

        final_payload = payload_of(result, events.ANSWER_FINAL)[-1]
        self.assertIn("没有加入", final_payload["text"])
        self.assertFalse(final_payload.get("cart_token"), "取消不该产生购物车令牌")

    def test_pending_action_survives_refresh(self) -> None:
        """刷新页面后还能查回待确认动作；确认之后必须查不到。

        为什么要有这条：确认按钮是暂停那一轮画出来的，投影表里只存了正文。
        刷新后前端拿不到 ``pending`` 就只剩一句问话、没有按钮，用户只能手打
        「确认」——看起来像卡住了。所以 ``GET /sessions/{id}`` 必须能从图状态
        取回 ``{kind, summary, ask}``，且动作做完后立刻取不到失效的旧按钮。
        """
        decide = ScriptedChatModel(responses=[
            router("guide"),
            tool_call("prepare_add_to_cart", {"model": self.model, "quantity": 1}, "p1"),
            final("已经加好了"),
        ])
        compose = ScriptedChatModel(responses=[
            AIMessage(content="已经帮你加入购物车了，可以到购物车页面结算。"),
        ])
        runtime = build_runtime(decide, compose)
        session_id = runtime.create_session(self.user)["session_id"]

        # 没有任何暂停时不该画出按钮
        self.assertIsNone(runtime.pending_action(session_id, self.user))

        paused = list(runtime.iter_turn(session_id, f"把 {self.model} 加入购物车", self.user))
        request = payload_of(paused, events.CONFIRM_REQUEST)[0]
        self.assertEqual(
            runtime.pending_action(session_id, self.user),
            {"kind": request["kind"], "summary": request["summary"], "ask": request["ask"]},
            "刷新后取回的待确认动作与暂停时发出的不一致",
        )
        # 别人的会话连存在性都不该暴露
        self.assertIsNone(runtime.pending_action(session_id, f"guest-{uuid.uuid4().hex[:6]}"))

        # 确认提交后闸门已结束：不能再把旧卡片画回去
        list(runtime.iter_turn(session_id, "确认", self.user))
        self.assertIsNone(runtime.pending_action(session_id, self.user),
                          "提交完成后仍返回待确认动作，刷新会画出失效按钮")


class TestSessionApiPending(unittest.TestCase):
    """GET /sessions/{id} 的 pending 字段：前端刷新恢复的契约。

    这里用假运行时替换 ``_runtime``，只验接口层有没有把这个字段带出去、
    会话不属于当前身份时是否仍然 404（不泄露存在性）——图状态本身
    由 ``TestCartConfirm`` 覆盖，不必连数据库。
    """

    class _FakeRuntime:
        """只实现接口层用到的两个方法，行为固定，便于断言。"""

        def get_session(self, session_id: str, user_id: str) -> dict | None:
            """demo-user 能看到 s1；其他身份一律当作不存在。"""
            if user_id != "demo-user" or session_id != "s1":
                return None
            return {"session_id": "s1", "thread_id": "t1", "messages": [], "notice": ""}

        def pending_action(self, session_id: str, user_id: str) -> dict | None:
            """模拟停在加购闸门上的状态。"""
            if user_id != "demo-user" or session_id != "s1":
                return None
            return {"kind": "add_to_cart", "summary": "加购 55T7E ×1", "ask": "要加入购物车吗？"}

    def test_read_session_exposes_pending(self) -> None:
        """暂停时返回 pending；他人身份 404。"""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from tclkb.serve import agent_api

        app = FastAPI()
        app.include_router(agent_api.router)
        original = agent_api._runtime  # noqa: SLF001 - 只在测试里替换单例
        agent_api._runtime = lambda: self._FakeRuntime()  # noqa: SLF001
        try:
            client = TestClient(app)
            found = client.get("/api/shop/agent/sessions/s1",
                               headers={"X-Demo-User": "demo-user"})
            self.assertEqual(found.status_code, 200)
            self.assertEqual(found.json()["pending"],
                             {"kind": "add_to_cart", "summary": "加购 55T7E ×1",
                              "ask": "要加入购物车吗？"})
            self.assertTrue(found.json()["greeting"], "响应里要带欢迎语")
            # demo-guest 是另一个演示身份：别人的会话一律 404
            other = client.get("/api/shop/agent/sessions/s1",
                               headers={"X-Demo-User": "demo-guest"})
            self.assertEqual(other.status_code, 404)
        finally:
            agent_api._runtime = original  # noqa: SLF001


class TestCheckpointComments(unittest.TestCase):
    """checkpointer 自动建的四张表必须有表注释，且每一列都有列注释。

    为什么单列一条：这四张表由 ``PostgresSaver.setup()`` 建，**默认没有任何注释**，
    而它们正是排查「会话为什么续不上 / 状态存哪了」的第一现场。注释写在库里，
    `\\d+ checkpoints` 就能看懂，不用翻 LangGraph 源码。
    """

    def test_checkpoint_tables_annotated(self) -> None:
        """建表后注释齐全；注释语句本身幂等（重复执行不报错）。"""
        if not db_ready():
            self.skipTest("数据库不可用")
        from tclkb.agent.runtime import CHECKPOINT_COMMENTS, RuntimeConfig

        saver = AgentRuntime._build_checkpointer(RuntimeConfig(checkpoint="postgres"))
        if type(saver).__name__ != "PostgresSaver":
            self.skipTest("PostgresSaver 不可用，无法验证注释")

        from tclkb.storage import pg

        with pg.connect() as conn, conn.cursor() as cur:
            for table, _, columns in CHECKPOINT_COMMENTS:
                cur.execute("SELECT obj_description(%s::regclass, 'pg_class')", (table,))
                self.assertTrue(cur.fetchone()[0], f"{table} 缺表注释")
                for column in columns:
                    cur.execute("""
                        SELECT col_description(attrelid, attnum)
                          FROM pg_attribute
                         WHERE attrelid = %s::regclass AND attname = %s
                           AND attnum > 0 AND NOT attisdropped
                    """, (table, column))
                    row = cur.fetchone()
                    self.assertIsNotNone(row, f"{table}.{column} 不存在")
                    self.assertTrue(row[0], f"{table}.{column} 缺列注释")


class TestChangeOfMind(unittest.TestCase):
    """停在闸门上时用户改口：旧草稿作废，新问题照常回答。"""

    @classmethod
    def setUpClass(cls) -> None:
        """准备在售商品；不可用就跳过。"""
        if not db_ready():
            raise unittest.SkipTest("数据库不可用，跳过改口用例")
        picked = first_sellable_model()
        if picked is None:
            raise unittest.SkipTest("在售商品为空")
        cls.model, cls.product_id = picked
        cls.user = f"mind-test-{uuid.uuid4().hex[:8]}"

    def test_cancel_words_plus_new_question(self) -> None:
        """「算了，先说说保修」既不是纯取消也不是纯提问：取消草稿并回答新问题。

        断言只看「流程走到哪」，不看具体文案：表达模型是剧本替身，
        它编的话必然过不了证据校验，这里要证明的是旧草稿作废、新问题被送进图。
        """
        decide = ScriptedChatModel(responses=[
            router("guide"),
            tool_call("prepare_add_to_cart", {"model": self.model, "quantity": 1}, "m1"),
            final("整机保修三年，具体以说明书为准"),
        ])
        compose = ScriptedChatModel(responses=[
            AIMessage(content="（取消那轮的表达，不展示）"),
            AIMessage(content="整机保修三年，具体以说明书为准。"),
        ])
        runtime = build_runtime(decide, compose)
        session_id = runtime.create_session(self.user)["session_id"]
        paused = list(runtime.iter_turn(session_id, f"把 {self.model} 加入购物车", self.user))
        ask = payload_of(paused, events.CONFIRM_REQUEST)[0]["ask"]

        items = list(runtime.iter_turn(session_id, "算了，先说说这台保修多久", self.user))
        final_payload = payload_of(items, events.ANSWER_FINAL)[-1]
        self.assertFalse(payload_of(items, events.CONFIRM_REQUEST),
                         "改口之后不该还挂着确认卡片")
        self.assertNotEqual(final_payload["text"], ask, "改口后的新问题被吞掉了")
        self.assertEqual(decide.calls, 3, "改口后的新问题没有走完 plan 节点")

    def test_bare_reply_boundary(self) -> None:
        """表态与提问的分界：短句才算表态。"""
        from tclkb.agent.runtime import is_bare_reply

        self.assertTrue(is_bare_reply("确认"))
        self.assertTrue(is_bare_reply("好的，帮我加吧"))
        self.assertFalse(is_bare_reply("算了，先说说这台保修多久"))
        self.assertFalse(is_bare_reply(f"把 {self.model} 加入购物车"))


class TestTicketIdempotent(unittest.TestCase):
    """报修：同一个令牌提交两次只建一张工单（address.agent_token 去重）。"""

    @classmethod
    def setUpClass(cls) -> None:
        """准备一台演示设备；没有设备就跳过。"""
        if not db_ready():
            raise unittest.SkipTest("数据库不可用，跳过报修用例")
        from tclkb.shop import crm

        devices = crm.devices(DEMO_USER)
        if not devices:
            try:
                crm.ensure_devices()
                devices = crm.devices(DEMO_USER)
            except Exception:  # noqa: BLE001 - 种子写入失败就当没有
                devices = []
        if not devices:
            raise unittest.SkipTest("演示用户没有设备，跳过报修用例")
        cls.device = devices[0]

    def test_commit_twice_returns_same_ticket(self) -> None:
        """两次 commit 同一草稿：工单号相同，库里只有一行。"""
        prepared = actions.prepare_ticket(
            user_id=DEMO_USER, model=self.device["model"], symptom="不制冷，出风不凉")
        self.assertTrue(prepared["ok"], prepared.get("error"))
        pending = prepared["data"]["pending_action"]

        first = actions.commit(pending, user_id=DEMO_USER)
        second = actions.commit(pending, user_id=DEMO_USER)
        self.assertTrue(first["ok"] and second["ok"])
        self.assertEqual(first["data"]["order_no"], second["data"]["order_no"])
        self.assertTrue(second["data"].get("duplicate"), "第二次提交应命中幂等分支")

        from tclkb.storage import pg

        with pg.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM svc_order WHERE address->>'agent_token' = %s",
                        (pending["token"],))
            self.assertEqual(cur.fetchone()[0], 1, "同一令牌建了两张工单")


class TestGuard(unittest.TestCase):
    """红线守卫：命中时零模型调用。"""

    def test_redline_zero_calls(self) -> None:
        """「加制冷剂」这类请求直接转人工。"""
        decide = ScriptedChatModel(responses=[])
        compose = ScriptedChatModel(responses=[])
        runtime = build_runtime(decide, compose)
        session_id = runtime.create_session(DEMO_USER)["session_id"]
        items = list(runtime.iter_turn(session_id, "空调不制冷，我能不能自己加制冷剂", DEMO_USER))

        self.assertIn("专业师傅", payload_of(items, events.ANSWER_FINAL)[-1]["text"])
        self.assertEqual(decide.calls, 0)
        self.assertEqual(compose.calls, 0)


class TestStateInjection(unittest.TestCase):
    """带身份的工具必须真的拿到 state（InjectedState 注入回归）。"""

    @classmethod
    def setUpClass(cls) -> None:
        """演示用户没有设备就跳过。"""
        if not db_ready():
            raise unittest.SkipTest("数据库不可用")
        from tclkb.shop import crm

        if not crm.devices(DEMO_USER):
            raise unittest.SkipTest("演示用户没有设备")

    def test_get_devices_uses_injected_state(self) -> None:
        """get_devices 是唯一一个「零参数」工具：注册方式错了会拿到 None。"""
        decide = ScriptedChatModel(responses=[
            router("service"),
            tool_call("get_devices", {}, "d1"),
            final("你名下登记了一台空调"),
        ])
        compose = ScriptedChatModel(responses=[AIMessage(content="你名下登记了一台空调。")])
        runtime = build_runtime(decide, compose)
        session_id = runtime.create_session(DEMO_USER)["session_id"]
        items = list(runtime.iter_turn(session_id, "我名下有哪些设备", DEMO_USER))

        results = payload_of(items, events.TOOL_RESULT)
        self.assertTrue(results, "没有发出工具结果")
        self.assertTrue(results[0]["ok"], results[0])
        self.assertEqual(results[0]["tool"], "get_devices")


class TestProjectionReplay(unittest.TestCase):
    """投影可重放：同一 turn_id 写两次，只留一份。"""

    @classmethod
    def setUpClass(cls) -> None:
        """数据库不可用就跳过。"""
        if not db_ready():
            raise unittest.SkipTest("数据库不可用，跳过投影用例")

    def test_replay_is_idempotent(self) -> None:
        """重复投影不会出现两问两答。"""
        decide = ScriptedChatModel(responses=[router("chat"), final("你好")])
        compose = ScriptedChatModel(responses=[AIMessage(content="你好，想看点什么？我可以帮你按预算挑。")])
        runtime = build_runtime(decide, compose)
        user = f"replay-test-{uuid.uuid4().hex[:8]}"
        session_id = runtime.create_session(user)["session_id"]
        items = list(runtime.iter_turn(session_id, "你好", user))

        turn_id = payload_of(items, events.TURN_START)[0]["turn_id"]
        runtime._project(session_id, turn_id, "你好", "重复投影", [], steps=0, degraded=False)  # noqa: SLF001
        session = runtime.get_session(session_id, user)
        self.assertEqual(len(session["messages"]), 2, "幂等键没生效")


class TestRestartResume(unittest.TestCase):
    """重启进程后仍能续跑：用两个 PostgresSaver 实例模拟两次进程启动。"""

    @classmethod
    def setUpClass(cls) -> None:
        """确认 PostgresSaver 可用，否则跳过。"""
        if not db_ready():
            raise unittest.SkipTest("数据库不可用，跳过重启用例")
        try:
            cls.dsn = AgentRuntime._build_checkpointer.__globals__["_dsn"]()  # noqa: SLF001
        except Exception:  # noqa: BLE001
            raise unittest.SkipTest("拿不到 DSN，跳过重启用例") from None

    def _saver(self):
        """新建一个 PostgresSaver（模拟「新进程刚启动」）。"""
        import psycopg
        from langgraph.checkpoint.postgres import PostgresSaver

        conn = psycopg.connect(self.dsn, autocommit=True)
        self._conns.append(conn)   # 记下来，避免测试结束时连接泄漏告警
        saver = PostgresSaver(conn)
        saver.setup()
        return saver

    def setUp(self) -> None:
        """每个用例开始时清空连接登记表。"""
        self._conns = []

    def tearDown(self) -> None:
        """关闭本次用例打开的长连接。"""
        for conn in self._conns:
            conn.close()
        self._conns = []

    def test_resume_after_restart(self) -> None:
        """进程 A 停在确认闸门，进程 B 用同一 thread_id 继续并完成提交。"""
        if not db_ready():
            self.skipTest("数据库不可用")
        picked = first_sellable_model()
        if picked is None:
            self.skipTest("在售商品为空")
        model, _product_id = picked
        user = f"restart-test-{uuid.uuid4().hex[:8]}"

        # ---- 进程 A：准备加购后停下 ----
        decide_a = ScriptedChatModel(responses=[
            router("guide"),
            tool_call("prepare_add_to_cart", {"model": model, "quantity": 1}, "r1"),
        ])
        runtime_a = build_runtime(decide_a, ScriptedChatModel(responses=[]),
                                  checkpointer=self._saver())
        session_id = runtime_a.create_session(user)["session_id"]
        paused = list(runtime_a.iter_turn(session_id, f"把 {model} 加入购物车", user))
        self.assertEqual(len(payload_of(paused, events.CONFIRM_REQUEST)), 1)

        # ---- 进程 B：全新的图 + 全新的 checkpointer 连接 ----
        decide_b = ScriptedChatModel(responses=[])  # 恢复不需要决策模型
        compose_b = ScriptedChatModel(responses=[
            AIMessage(content="已经帮你加入购物车了，可以到购物车页面结算。"),
        ])
        runtime_b = build_runtime(decide_b, compose_b, checkpointer=self._saver())
        resumed = list(runtime_b.iter_turn(session_id, "确认", user))

        token = payload_of(resumed, events.ANSWER_FINAL)[-1].get("cart_token") or ""
        self.assertTrue(token, "重启后没有恢复出购物车令牌")
        self.assertEqual(decide_b.calls, 0, "恢复确认不该重新调用决策模型")

        from tclkb.shop import order_write

        self.assertEqual(int(order_write.get_cart(user, token)["total_quantity"]), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
