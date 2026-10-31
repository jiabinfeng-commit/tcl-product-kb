"""mock 登录身份（P4）：三个演示账号，不做密码与真实注册。

身份只解决「同一个人看到自己的会话/购物车/订单」，不承担鉴权。
请求头 ``X-Demo-User`` 传身份 id；未知值回落到 ``demo-user``，避免
任意字符串被当成新用户写进商业表。

演示账号
--------
- demo-user   普通用户，有基础档案；
- demo-vip    VIP 用户，档案齐全（历史订单由 ``demo_orders.ensure_orders`` 补齐）；
- demo-guest  游客，不写 crm_profile，用来演示「无档案」路径。
"""

from __future__ import annotations

import json
import re

from ..storage import pg

DEFAULT_USER_ID = "demo-user"

# P9 注册用户的业务标识：U + 10 位十六进制。允许这类 id 通过请求头回落，
# 使登录后的页面无需改所有旧接口的签名；令牌校验在 accounts 层完成。
REGISTERED_ID_RE = re.compile(r"^U[A-F0-9]{10}$")

# 演示身份白名单。id 同时是 conv_session/shop_cart/shop_order 的 user_id。
DEMO_USERS = [
    {
        "id": "demo-user",
        "name": "演示用户",
        "note": "普通用户，有基础档案",
        "phone": "13800000001",
        "address": {"city": "上海", "district": "浦东新区", "detail": "演示路 1 号"},
    },
    {
        "id": "demo-vip",
        "name": "演示 VIP",
        "note": "VIP 用户，档案齐全",
        "phone": "13800000002",
        "address": {"city": "北京", "district": "朝阳区", "detail": "演示路 2 号"},
    },
    {
        "id": "demo-guest",
        "name": "演示游客",
        "note": "游客，无档案",
        "phone": "",
        "address": {},
    },
]

DEMO_USER_IDS = {user["id"] for user in DEMO_USERS}


def resolve_user_id(raw: str | None) -> str:
    """把请求头里的身份 id 规范成合法值。

    - P4 演示身份白名单内的值原样返回；
    - P9 注册用户（U + 10 位十六进制）在数据库中确实存在时原样返回；
    - 空值/未知值回落到 demo-user，保证旧回归脚本不带令牌也能跑。

    令牌校验由 ``accounts.resolve_identity`` 负责；这里只处理请求头回落。
    """
    value = (raw or "").strip()
    if value in DEMO_USER_IDS:
        return value
    if REGISTERED_ID_RE.match(value):
        try:
            from . import accounts
            if accounts.user_exists(value):
                return value
        except Exception:  # noqa: BLE001 - 迁移未执行时按未知用户处理
            pass
    return DEFAULT_USER_ID


def ensure_demo_profiles() -> dict:
    """幂等写入演示档案：demo-user / demo-vip 各一条，demo-guest 不建。

    使用 ON CONFLICT (user_id) DO UPDATE，重复启动不会产生重复行。
    返回 {inserted, updated, skipped} 便于排查。
    """
    inserted = updated = skipped = 0
    with pg.connect() as conn, conn.cursor() as cur:
        for user in DEMO_USERS:
            if user["id"] == "demo-guest":
                skipped += 1
                continue
            cur.execute("""
                INSERT INTO crm_profile (user_id, name, phone, address, is_mock)
                VALUES (%s, %s, %s, %s::jsonb, TRUE)
                ON CONFLICT (user_id) DO UPDATE
                   SET name = EXCLUDED.name,
                       phone = EXCLUDED.phone,
                       address = EXCLUDED.address,
                       is_mock = TRUE
                RETURNING (xmax = 0) AS inserted
            """, (user["id"], user["name"], user["phone"],
                  json.dumps(user["address"], ensure_ascii=False)))
            row = cur.fetchone()
            if row and row[0]:
                inserted += 1
            else:
                updated += 1
    return {"inserted": inserted, "updated": updated, "skipped": skipped}


def profile(user_id: str) -> dict | None:
    """读取演示档案；demo-guest 返回 None（没有档案是它的定义）。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT user_id, name, phone, address FROM crm_profile WHERE user_id=%s",
            (user_id,))
        row = cur.fetchone()
    if row is None:
        return None
    return {"user_id": row[0], "name": row[1], "phone": row[2],
            "address": row[3] or {}}
