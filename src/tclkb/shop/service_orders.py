"""维修工单写入的唯一实现。

为什么单独抽出来：确定性售后（``aftersales.confirm_report``）与 Agent
（``agent.actions.commit``）各有一条写单路径，但「校验档案、生成工单号、
插入 ``svc_order``」这三步是同一件事。放在这里之后，两条路径只保留各自
的幂等策略（会话状态 vs 一次性令牌），不再各写一份 INSERT。

约定：
    · 本模块只接收调用方已经打开的 cursor，事务边界由调用方决定；
    · 不校验「用户是否确认过」——那是调用方的前置条件，这里只管把行写对；
    · 返回结构是普通 dict，不套信封，避免两个上层各自再解一层。
"""

from __future__ import annotations

import secrets
from datetime import datetime, timezone


def new_ticket_no() -> str:
    """工单号：SV + UTC 秒级时间 + 6 位随机，降低并发重号概率。"""
    return f"SV{datetime.now(timezone.utc):%Y%m%d%H%M%S}{secrets.randbelow(1_000_000):06d}"


def insert_service_order(cur, *, user_id: str, device_id, category_id, model,
                         symptom: str, address: dict) -> dict:
    """插入一条待受理工单，返回工单号与主键。

    参数：
        cur          调用方事务里的 cursor；函数不 commit，也不开新连接；
        user_id      身份；用来查 ``crm_profile``，查不到时 profile_id 为 NULL；
        device_id    关联的用户设备 id，可为空；
        category_id  品类 id，可为空；
        model        型号；
        symptom      故障现象；
        address      写进 JSONB 的附加信息；两条路径分别放各自的幂等键。

    返回：
        {"ticket_id": int, "order_no": str, "profile_id": int | None,
         "created_at": datetime}
    """
    cur.execute("SELECT id FROM crm_profile WHERE user_id=%s", (user_id,))
    row = cur.fetchone()
    profile_id = row[0] if row else None

    order_no = new_ticket_no()
    from psycopg.types.json import Jsonb

    cur.execute("""
        INSERT INTO svc_order (order_no, profile_id, device_id, category_id,
                               model, symptom, status, address, is_mock)
        VALUES (%s, %s, %s, %s, %s, %s, 'new', %s, TRUE)
        RETURNING id, created_at
    """, (order_no, profile_id, device_id, category_id, model, symptom,
          Jsonb(address)))
    ticket_id, created_at = cur.fetchone()
    return {"ticket_id": ticket_id, "order_no": order_no,
            "profile_id": profile_id, "created_at": created_at}
