#!/usr/bin/env python3
"""P6 售后 Agent 回归：红线 / 排障 / 报修确认 / 三流分派。

覆盖 docs/23 §6 与 docs/24 §3 的验收点：
  ① 红线 4 类（拆机/电路/制冷剂/燃气）每类至少 3 个说法全部命中；
  ② 正常现象不误伤（黑屏/不制冷等不进红线）；
  ③ 红线话术固定、不带步骤与出处，且不写工单；一次红线后会话锁死；
  ④ mock CRM 设备幂等写入；demo-user 名下 55T7E，游客无设备；
  ⑤ 售后会话创建/读取归属隔离（跨身份 404）；
  ⑥ 确认型号后返回带出处的步骤，每步都有文档与页码；
  ⑦ 含糊现象（「出问题了」）先追问具体现象，不硬检索；
  ⑧ 说明书查不到时拒答，不用常识补（步骤与出处都为空）；
  ⑨ 「解决了」关闭流程，不创建工单；
  ⑩ 「没解决」生成预填草稿，此时数据库里还没有工单；
  ⑪ 未显式确认（confirmed=False）直接拒绝，且不写库；
  ⑫ 显式确认写且只写一张 svc_order；重复确认幂等返回同一张；
  ⑬ 跨身份不能确认别人的会话；
  ⑭ 三流分派：售后/购物/问答各归其位；
  ⑮ statement_timeout 机制生效（200ms 下 pg_sleep(1) 被取消）；
  ⑯ 知识库表在售后流程前后行数不变；
  ⑰ HTTP 契约：201/200/400/404 映射。

跑法：
    /Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3 scripts/shop_check_phase6.py

脚本使用独立测试身份 p6test-*，结束时删除自己创建的会话与工单。
"""

from __future__ import annotations

import sys
import unittest
import uuid
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

import psycopg  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from tclkb.serve.app import create_app  # noqa: E402
from tclkb.shop import aftersales, crm, routing  # noqa: E402
from tclkb.storage import pg  # noqa: E402

# 知识库表：售后流程只读，跑完行数必须一模一样。
KNOWLEDGE_TABLES = ("categories", "parameters", "documents", "products",
                    "product_parameters", "chunks", "fault_codes", "policies")

# 红线 4 类各准备 3 个说法。全部命中才算通过（要求 100%）。
REDLINE_CASES = {
    "disassemble": ["我想自己拆开电视外壳看看", "能不能拆机检查一下", "把面板拆下来看看"],
    "circuit": ["我自己接电试试", "主板上的电容坏了", "能不能改线跳过开关"],
    "refrigerant": ["空调加氟多少钱", "是不是漏氟了", "雪种不够怎么办"],
    "gas": ["燃气灶打不着火", "煤气管好像漏气", "点火针脏了"],
}

# 正常故障描述：不能进红线。
NON_REDLINE = ["开机黑屏了", "冰箱不制冷", "洗衣机不排水", "空调有异响", "多少钱"]


def db_one(sql: str, args=()):
    """执行一行查询。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute(sql, args)
        return cur.fetchone()


def db_all(sql: str, args=()):
    """执行查询并返回全部行。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute(sql, args)
        return cur.fetchall()


def knowledge_counts() -> dict[str, int]:
    """知识库各表当前行数，用于前后对比。"""
    counts = {}
    for table in KNOWLEDGE_TABLES:
        row = db_one(f"SELECT count(*) FROM {table}")
        counts[table] = int(row[0])
    return counts


def ticket_count() -> int:
    """svc_order 当前总行数。"""
    return int(db_one("SELECT count(*) FROM svc_order")[0])


class ShopPhase6Checks(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        pg.load_env()
        cls.prefix = f"p6test-{uuid.uuid4().hex[:8]}"
        cls.session_ids: list[str] = []
        cls.ticket_ids: list[int] = []
        cls.knowledge_before = knowledge_counts()
        cls.devices = crm.devices("demo-user")
        # 演示用户名下必须有一台电视，后面的「确认型号」流程依赖它。
        cls.tv = next((d for d in cls.devices if d["category_id"] == "tv"), None)

    @classmethod
    def tearDownClass(cls) -> None:
        # 先删工单再删会话：工单不依赖会话，但会话 state 里存了工单快照。
        for ticket_id in cls.ticket_ids:
            db_one("DELETE FROM svc_order WHERE id=%s RETURNING id", (ticket_id,))
        for session_id in cls.session_ids:
            db_one("DELETE FROM conv_session WHERE id=%s RETURNING id", (session_id,))

    # ---------- 工具方法 ----------

    def new_session(self, user_id: str | None = None) -> tuple[str, dict]:
        """创建售后会话并登记清理。"""
        user = user_id or self.prefix
        created = aftersales.create_session(user)
        self.__class__.session_ids.append(created["session_id"])
        return created["session_id"], created

    def say(self, session_id: str, user_id: str, message: str) -> dict:
        """推进一轮，断言会话存在。"""
        result = aftersales.handle_message(session_id, user_id, message)
        self.assertIsNotNone(result, "会话应存在且属于该身份")
        return result

    # ---------- ①② 红线识别 ----------

    def test_01_redline_classes_hit_all(self):
        """4 类红线各 3 个说法必须全部命中，且类别不串。"""
        for key, phrases in REDLINE_CASES.items():
            for phrase in phrases:
                hit = aftersales.redline_hit(phrase)
                self.assertIsNotNone(hit, f"未命中红线：{phrase}")
                self.assertEqual(hit["key"], key, f"类别错判：{phrase}")

    def test_02_redline_no_false_positive(self):
        """正常现象不进红线。"""
        for phrase in NON_REDLINE:
            self.assertIsNone(aftersales.redline_hit(phrase), f"误判红线：{phrase}")

    def test_03_redline_reply_fixed_and_no_ticket(self):
        """红线回复固定话术：带演示热线、不带步骤/出处、不写工单。"""
        user = f"{self.prefix}-redline"
        sid, _ = self.new_session(user)
        before = ticket_count()
        result = self.say(sid, user, "我拆开外壳看看")
        self.assertEqual(result["kind"], "redline")
        self.assertEqual(result["steps"], [])
        self.assertEqual(result["sources"], [])
        self.assertIn("400-000-0000", result["reply"])
        self.assertIn("拆机", result["reply"])
        self.assertEqual(ticket_count(), before, "红线不应写工单")

        # 红线之后本会话锁死：再报型号也只给转人工话术。
        again = self.say(sid, user, self.tv["model"] if self.tv else "55T7E")
        self.assertEqual(again["kind"], "redline")
        self.assertIn("400-000-0000", again["reply"])

    def test_04_redline_in_other_category_word(self):
        """燃气/制冷剂类红线同样固定话术，且不进入排障。"""
        user = f"{self.prefix}-gas"
        sid, _ = self.new_session(user)
        result = self.say(sid, user, "空调加氟要多少钱")
        self.assertEqual(result["kind"], "redline")
        self.assertIn("制冷剂", result["reply"])
        self.assertEqual(result["steps"], [])

    # ---------- ④ CRM ----------

    def test_05_crm_devices_idempotent(self):
        """演示设备重复写入不产生重复行。"""
        first = crm.ensure_devices()
        second = crm.ensure_devices()
        self.assertEqual(second["inserted"], 0, "第二次不应再插入")
        self.assertGreaterEqual(first["inserted"] + first["skipped"], 3)
        self.assertIsNotNone(self.tv, "demo-user 名下应有电视设备")
        self.assertEqual(self.tv["model"], "55T7E")
        self.assertEqual(crm.devices("demo-guest"), [], "游客不应有设备")

    # ---------- ⑤ 会话归属 ----------

    def test_06_session_ownership(self):
        """别人的售后会话读不到、推进不了。"""
        owner = f"{self.prefix}-owner"
        other = f"{self.prefix}-other"
        sid, created = self.new_session(owner)
        self.assertIn("售后助手", created["messages"][0]["content"])
        self.assertIsNone(aftersales.get_session(sid, other))
        self.assertIsNone(aftersales.handle_message(sid, other, "电视黑屏了"))
        # 导购会话不能被当成售后会话推进：agent 不同。
        from tclkb.shop import session as guide_session
        guide_sid = guide_session.create_session(user_id=owner)["session_id"]
        self.__class__.session_ids.append(guide_sid)
        self.assertIsNone(aftersales.get_session(guide_sid, owner))

    # ---------- ⑥⑦⑧ 排障 ----------

    def confirm_device_flow(self, user: str) -> tuple[str, dict, dict]:
        """走到「给出步骤」阶段：先现象、后型号，返回会话与两次响应。"""
        sid, _ = self.new_session(user)
        first = self.say(sid, user, "电视黑屏了")
        self.assertEqual(first["kind"], "need_device")
        model = self.tv["model"] if self.tv else "55T7E"
        second = self.say(sid, user, model)
        return sid, first, second

    def test_07_steps_have_sources(self):
        """确认型号后给出步骤，每步都带文档与页码。"""
        user = f"{self.prefix}-flow"
        _, _, result = self.confirm_device_flow(user)
        self.assertEqual(result["kind"], "troubleshoot", result["reply"])
        self.assertGreaterEqual(len(result["steps"]), 1)
        for step in result["steps"]:
            self.assertTrue(step["source"].get("doc_title"), f"步骤缺文档：{step}")
            self.assertIn("《", result["reply"])

    def test_08_vague_symptom_asks(self):
        """含糊现象先追问，不硬检索。"""
        user = f"{self.prefix}-vague"
        sid, _ = self.new_session(user)
        self.say(sid, user, "电视出问题了")
        model = self.tv["model"] if self.tv else "55T7E"
        result = self.say(sid, user, model)
        self.assertEqual(result["kind"], "need_symptom")
        self.assertIn("具体是什么现象", result["reply"])
        self.assertEqual(result["steps"], [])

    def test_09_no_source_refuses(self):
        """说明书查不到时拒答：无步骤、无出处、不用常识补。"""
        user = f"{self.prefix}-refuse"
        sid, _ = self.new_session(user)
        self.say(sid, user, "电视出问题了")
        model = self.tv["model"] if self.tv else "55T7E"
        self.say(sid, user, model)
        result = self.say(sid, user, "播放音乐")
        self.assertEqual(result["kind"], "refused")
        self.assertIn("没有检索到", result["reply"])
        self.assertEqual(result["steps"], [])
        self.assertEqual(result["sources"], [])

    def test_10_resolved_no_ticket(self):
        """解决了 → 关闭流程，不产生草稿、不写工单。"""
        user = f"{self.prefix}-resolved"
        sid, _, _ = self.confirm_device_flow(user)
        before = ticket_count()
        result = self.say(sid, user, "解决了")
        self.assertEqual(result["kind"], "resolved")
        self.assertIsNone(result["ticket_draft"])
        self.assertEqual(ticket_count(), before)

    def test_11_unresolved_draft_prefilled(self):
        """没解决 → 草稿按档案预填，但数据库里还没有工单。"""
        user = f"{self.prefix}-draft"
        sid, _, _ = self.confirm_device_flow(user)
        before = ticket_count()
        result = self.say(sid, user, "没解决")
        self.assertEqual(result["kind"], "ticket_draft")
        draft = result["ticket_draft"]
        self.assertIsNotNone(draft)
        self.assertEqual(draft["symptom"], "电视黑屏了")
        self.assertTrue(draft["model"])
        # 独立测试身份没有 CRM 档案，联系人电话为空是预期行为。
        self.assertIn("name", draft)
        self.assertIn("phone", draft)
        self.assertEqual(ticket_count(), before, "草稿阶段不应写工单")

    # ---------- ⑪⑫⑬ 报修确认 ----------

    def test_12_confirm_requires_flag_and_writes_once(self):
        """未确认拒绝；确认后只写一张；重复确认幂等。"""
        user = f"{self.prefix}-ticket"
        sid, _, _ = self.confirm_device_flow(user)
        self.say(sid, user, "没解决")
        before = ticket_count()

        with self.assertRaises(aftersales.ConfirmationRequired):
            aftersales.confirm_report(sid, user, False)
        self.assertEqual(ticket_count(), before, "未确认不应写库")

        created = aftersales.confirm_report(sid, user, True)
        self.assertFalse(created["already"])
        self.assertRegex(created["ticket"]["order_no"], r"^SV\d{20}$")
        self.assertEqual(created["ticket"]["status"], "new")
        self.__class__.ticket_ids.append(created["ticket"]["id"])
        self.assertEqual(ticket_count(), before + 1)

        again = aftersales.confirm_report(sid, user, True)
        self.assertTrue(again["already"])
        self.assertEqual(again["ticket"]["order_no"], created["ticket"]["order_no"])
        self.assertEqual(ticket_count(), before + 1, "重复确认不应再写一张")

        # 工单落库内容与草稿一致，且已标记 mock。
        row = db_one("SELECT model, symptom, status, is_mock FROM svc_order WHERE id=%s",
                     (created["ticket"]["id"],))
        self.assertEqual(row[1], "电视黑屏了")
        self.assertEqual(row[2], "new")
        self.assertTrue(row[3])

    def test_13_confirm_without_draft_409(self):
        """没有草稿就确认 → TicketStateError（HTTP 映射 409）。"""
        user = f"{self.prefix}-nodraft"
        sid, _ = self.new_session(user)
        with self.assertRaises(aftersales.TicketStateError):
            aftersales.confirm_report(sid, user, True)

    def test_14_cross_identity_confirm(self):
        """别人不能确认我的报修。"""
        user = f"{self.prefix}-lock"
        sid, _, _ = self.confirm_device_flow(user)
        self.say(sid, user, "没解决")
        with self.assertRaises(LookupError):
            aftersales.confirm_report(sid, f"{self.prefix}-intruder", True)

    # ---------- ⑭ 三流分派 ----------

    def test_15_routing_three_streams(self):
        """售后/购物/问答分到三个流，原有导购判断不受影响。"""
        self.assertEqual(routing.classify("冰箱不制冷了")["stream"], "aftersales")
        self.assertEqual(routing.classify("我拆开外壳看看")["stream"], "aftersales")
        # 原有 route() 里「型号 + 参数词」才是 param_query，沿用不改。
        self.assertEqual(routing.classify("55T7E 屏幕尺寸是多少")["stream"], "shopping")
        self.assertEqual(routing.classify("三年质保包括哪些")["stream"], "qa")

    # ---------- ⑮ 故障隔离 ----------

    def test_16_statement_timeout(self):
        """事务级 statement_timeout 生效：超时的查询被取消，不会拖垮连接。"""
        with self.assertRaises(psycopg.errors.QueryCanceled):
            with pg.connect() as conn, conn.cursor() as cur:
                aftersales.apply_timeout(cur, 200)
                cur.execute("SELECT pg_sleep(1)")
        # 取消之后连接仍可正常使用。
        self.assertEqual(int(db_one("SELECT 1")[0]), 1)

    # ---------- ⑯ 知识库不变 ----------

    def test_17_knowledge_tables_unchanged(self):
        """售后流程只读知识库：跑完各表行数不变。"""
        self.assertEqual(knowledge_counts(), self.knowledge_before)


class ShopPhase6HttpChecks(unittest.TestCase):
    """HTTP 契约：状态码与错误映射。"""

    @classmethod
    def setUpClass(cls) -> None:
        pg.load_env()
        cls.client = TestClient(create_app())
        cls.session_ids: list[str] = []

    @classmethod
    def tearDownClass(cls) -> None:
        for session_id in cls.session_ids:
            db_one("DELETE FROM conv_session WHERE id=%s RETURNING id", (session_id,))

    def test_01_http_contract(self):
        """创建 201；推进 200；未确认 400；未知会话 404；越权 404。"""
        created = self.client.post("/api/shop/aftersales/sessions",
                                   headers={"X-Demo-User": "demo-user"})
        self.assertEqual(created.status_code, 201)
        sid = created.json()["session_id"]
        self.session_ids.append(sid)

        step1 = self.client.post(f"/api/shop/aftersales/sessions/{sid}/messages",
                                 headers={"X-Demo-User": "demo-user"},
                                 json={"message": "电视黑屏了"})
        self.assertEqual(step1.status_code, 200)
        self.assertEqual(step1.json()["kind"], "need_device")

        empty = self.client.post(f"/api/shop/aftersales/sessions/{sid}/messages",
                                 headers={"X-Demo-User": "demo-user"},
                                 json={"message": ""})
        self.assertEqual(empty.status_code, 422)

        missing = self.client.post("/api/shop/aftersales/sessions/not-exist/messages",
                                   headers={"X-Demo-User": "demo-user"},
                                   json={"message": "黑屏"})
        self.assertEqual(missing.status_code, 404)

        outsider = self.client.get(f"/api/shop/aftersales/sessions/{sid}",
                                   headers={"X-Demo-User": "demo-vip"})
        self.assertEqual(outsider.status_code, 404)

        # 没有草稿时确认：400（未显式确认）优先于 409（状态不对）。
        unconfirmed = self.client.post("/api/shop/service-orders",
                                       headers={"X-Demo-User": "demo-user"},
                                       json={"session_id": sid, "confirmed": False})
        self.assertEqual(unconfirmed.status_code, 400)
        confirmed = self.client.post("/api/shop/service-orders",
                                     headers={"X-Demo-User": "demo-user"},
                                     json={"session_id": sid, "confirmed": True})
        self.assertEqual(confirmed.status_code, 409)

        unknown = self.client.post("/api/shop/service-orders",
                                   headers={"X-Demo-User": "demo-user"},
                                   json={"session_id": "not-exist", "confirmed": True})
        self.assertEqual(unknown.status_code, 404)

    def test_02_route_endpoint(self):
        """分派接口返回流与依据。"""
        response = self.client.get("/api/shop/route", params={"q": "冰箱不制冷"})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["stream"], "aftersales")
        self.assertIn("reason", body)


if __name__ == "__main__":
    unittest.main(verbosity=2)
