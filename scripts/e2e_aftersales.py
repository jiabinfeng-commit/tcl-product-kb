#!/usr/bin/env python3
"""P8 售后端到端：三流分派 → 型号 → 说明书步骤 → 草稿 → 确认报修 → 红线。

通过 FastAPI TestClient 走完整 HTTP 栈（路由 → 售后会话 → 检索 → 工单），
不需要预先启动 8010；脚本只创建自己的会话与工单，结束时删除。
任何一步失败都会继续跑完并打印失败项，最后以非零退出码结束。

跑法：
    PYTHONPATH=src python3 scripts/e2e_aftersales.py
"""

from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from fastapi.testclient import TestClient  # noqa: E402

from tclkb.serve.app import create_app  # noqa: E402
from tclkb.storage import pg  # noqa: E402

# 演示身份：demo-user 名下有 55T7E（电视）设备档案。
USER = "demo-user"
# demo-vip 名下有冰箱与洗衣机，用于验证设备只属于本人。
OTHER_USER = "demo-vip"


class Checks:
    """极简断言收集器：记录每步结果，最后统一汇总退出码。"""

    def __init__(self) -> None:
        """初始化通过/失败计数。"""
        self.passed = 0
        self.failed: list[str] = []

    def check(self, condition: bool, label: str, detail: str = "") -> bool:
        """记录一条断言；失败时保留标签与详情，供最后汇总。"""
        if condition:
            self.passed += 1
            print(f"PASS {label}")
        else:
            self.failed.append(f"{label} {detail}".strip())
            print(f"FAIL {label} {detail}".strip())
        return bool(condition)


def cleanup(session_ids: list[str], ticket_ids: list[int]) -> None:
    """删除本次脚本创建的工单与会话（消息随会话级联删除）。"""
    with pg.connect() as conn, conn.cursor() as cur:
        if ticket_ids:
            cur.execute("DELETE FROM svc_order WHERE id = ANY(%s)", (ticket_ids,))
        if session_ids:
            cur.execute("DELETE FROM conv_session WHERE id = ANY(%s)", (session_ids,))


def main() -> int:
    """跑售后全流程；返回进程退出码（0 表示全部通过）。"""
    pg.load_env()
    checks = Checks()
    client = TestClient(create_app())
    headers = {"X-Demo-User": USER}
    sessions: list[str] = []
    tickets: list[int] = []

    try:
        # ① 三流分派：售后 / 问答 / 导购各归各的流
        aftersales_route = client.get("/api/shop/route", params={"q": "电视黑屏了"}).json()
        qa_route = client.get("/api/shop/route", params={"q": "今天天气怎么样"}).json()
        shopping_route = client.get("/api/shop/route", params={"q": "55T7E 屏幕尺寸是多少"}).json()
        checks.check(aftersales_route.get("stream") == "aftersales", "故障句进售后",
                     str(aftersales_route.get("stream")))
        checks.check(qa_route.get("stream") == "qa", "闲聊进问答", str(qa_route.get("stream")))
        checks.check(shopping_route.get("stream") == "shopping", "参数句进导购",
                     str(shopping_route.get("stream")))

        # ② 新建售后会话，名下设备可见
        created = client.post("/api/shop/aftersales/sessions", headers=headers)
        checks.check(created.status_code == 201, "新建售后会话 201", str(created.status_code))
        session = created.json()
        session_id = session["session_id"]
        sessions.append(session_id)
        devices = session.get("devices", [])
        checks.check(any(d.get("model") == "55T7E" for d in devices), "设备列表含 55T7E")
        checks.check(session.get("stage") == "need_device", "初始阶段等待确认型号")

        # ③ 确认型号 → 要求描述现象
        model_turn = client.post(f"/api/shop/aftersales/sessions/{session_id}/messages",
                                 headers=headers, json={"message": "55T7E"}).json()
        checks.check(model_turn.get("kind") == "need_symptom", "确认型号后追问现象",
                     str(model_turn.get("kind")))

        # ④ 具体现象 → 说明书步骤，每步带出处
        symptom_turn = client.post(f"/api/shop/aftersales/sessions/{session_id}/messages",
                                   headers=headers, json={"message": "电视黑屏了"}).json()
        steps = symptom_turn.get("steps", [])
        checks.check(symptom_turn.get("kind") == "troubleshoot", "给出排障步骤",
                     str(symptom_turn.get("kind")))
        checks.check(bool(steps), "步骤非空")
        checks.check(all(s.get("source", {}).get("doc_title") and
                         s.get("source", {}).get("page") and
                         s.get("source", {}).get("open_url") for s in steps),
                     "每步带文档、页码与打开链接")
        checks.check(bool(symptom_turn.get("sources")), "附带说明书原文来源")

        # ⑤ 没解决 → 预填报修草稿（不写工单）
        draft_turn = client.post(f"/api/shop/aftersales/sessions/{session_id}/messages",
                                 headers=headers, json={"message": "没解决"}).json()
        draft = draft_turn.get("ticket_draft") or {}
        checks.check(draft_turn.get("kind") == "ticket_draft", "进入报修确认",
                     str(draft_turn.get("kind")))
        checks.check(draft.get("model") == "55T7E", "草稿带型号")
        checks.check("黑屏" in (draft.get("symptom") or ""), "草稿带现象")

        # ⑥ 显式 confirmed=true 才写工单
        filtered = client.post("/api/shop/service-orders", headers=headers,
                               json={"session_id": session_id, "confirmed": False})
        checks.check(filtered.status_code == 400, "未确认不建单", str(filtered.status_code))
        order = client.post("/api/shop/service-orders", headers=headers,
                            json={"session_id": session_id, "confirmed": True})
        checks.check(order.status_code == 200, "确认后建单 200", str(order.status_code))
        ticket = order.json().get("ticket", {})
        tickets.append(ticket.get("id"))
        checks.check(ticket.get("model") == "55T7E", "工单型号正确")
        checks.check(ticket.get("status") == "new" and ticket.get("is_mock") is True,
                     "工单为 mock 且待受理")

        # ⑦ 重复确认幂等：同一张工单，不产生第二张
        again = client.post("/api/shop/service-orders", headers=headers,
                            json={"session_id": session_id, "confirmed": True}).json()
        checks.check(again.get("already") is True, "重复确认返回 already")
        checks.check(again.get("ticket", {}).get("id") == ticket.get("id"), "重复确认同一张工单")

        # ⑧ 红线：拆机 → 固定转人工、无步骤、无草稿、不能建单
        redline_session = client.post("/api/shop/aftersales/sessions", headers=headers).json()
        redline_id = redline_session["session_id"]
        sessions.append(redline_id)
        redline = client.post(f"/api/shop/aftersales/sessions/{redline_id}/messages",
                              headers=headers, json={"message": "我想拆开外壳看看"}).json()
        checks.check(redline.get("kind") == "redline", "拆机命中红线", str(redline.get("kind")))
        checks.check(redline.get("steps") == [], "红线不给步骤")
        checks.check(redline.get("ticket_draft") is None, "红线不给草稿")
        followed = client.post(f"/api/shop/aftersales/sessions/{redline_id}/messages",
                               headers=headers, json={"message": "那怎么办"}).json()
        checks.check(followed.get("kind") == "redline", "红线会话锁死", str(followed.get("kind")))
        blocked = client.post("/api/shop/service-orders", headers=headers,
                              json={"session_id": redline_id, "confirmed": True})
        checks.check(blocked.status_code == 409, "红线不能建单", str(blocked.status_code))

        # ⑨ 身份隔离：另一个身份看不到 demo-user 的设备
        other = client.post("/api/shop/aftersales/sessions",
                            headers={"X-Demo-User": OTHER_USER}).json()
        sessions.append(other["session_id"])
        other_models = {d.get("model") for d in other.get("devices", [])}
        checks.check("55T7E" not in other_models, "设备按身份隔离", str(other_models))

        # ⑩ 会话落库：售后消息可回读
        stored = client.get(f"/api/shop/aftersales/sessions/{session_id}", headers=headers).json()
        checks.check(len(stored.get("messages", [])) >= 5, "售后会话已落库",
                     f"messages={len(stored.get('messages', []))}")
    finally:
        cleanup(sessions, [t for t in tickets if t])

    print(f"\n{checks.passed} 通过，{len(checks.failed)} 失败")
    for item in checks.failed:
        print(f"  FAIL: {item}")
    return 0 if not checks.failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
