"""账户、地址、收藏与优惠券（P9）。

为什么单独一个模块
------------------
P4 的 ``identity.py`` 只是「请求头选一个演示身份」，不承担密码与注册。
本模块补齐真实账户能力，同时保留 ``X-Demo-User`` 回落，确保 P4–P8 的
离线回归仍能按原方式运行。

安全边界
--------
- 密码只存 PBKDF2-SHA256 哈希，不存明文，也不出现在日志里；
- 登录令牌是 ``secrets.token_urlsafe`` 随机串，落库带过期时间；
- 本模块不返回 ``password_hash``，所有对外用户对象都经过 ``_public_user``。
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from datetime import datetime, timedelta, timezone

from ..storage import pg
from . import identity

PHONE_RE = re.compile(r"^1[3-9]\d{9}$")          # 中国大陆手机号，虚构号码也遵守格式
USER_ID_RE = re.compile(r"^U[A-F0-9]{10}$")       # 注册用户标识格式
PBKDF2_ITERATIONS = 200_000                       # 迭代次数：兼顾安全与登录延迟
SESSION_DAYS = 30                                 # 登录有效期
DEMO_PASSWORD = "xl123456"                        # 演示账号密码，仅写入种子与文档


class AuthError(Exception):
    """登录/注册类错误；status 供 HTTP 层翻译。"""

    status = 400


class Unauthorized(AuthError):
    """令牌缺失或已过期。"""

    status = 401


# ============================================================
# 密码与用户标识
# ============================================================

def hash_password(password: str) -> str:
    """PBKDF2-SHA256；格式 ``pbkdf2$迭代数$盐$哈希``，便于以后升级迭代数。"""
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt,
                                 PBKDF2_ITERATIONS)
    return f"pbkdf2${PBKDF2_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """常量时间校验密码；格式不合法直接返回 False，不抛异常。"""
    try:
        scheme, iterations, salt_hex, digest_hex = stored.split("$")
        if scheme != "pbkdf2":
            return False
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                                     bytes.fromhex(salt_hex), int(iterations))
        return secrets.compare_digest(digest.hex(), digest_hex)
    except (ValueError, TypeError):
        return False


def _new_user_id() -> str:
    """生成 ``U`` + 10 位十六进制的业务用户标识。"""
    return "U" + secrets.token_hex(5).upper()


def _public_user(row) -> dict:
    """把 shop_user 一行转成对外对象，绝不包含 password_hash。"""
    (user_id, phone, nickname, avatar_seed, member_level, points, status,
     created_at) = row
    return {
        "user_id": user_id,
        "phone": phone,
        "phone_masked": phone[:3] + "****" + phone[-4:] if len(phone) == 11 else phone,
        "nickname": nickname or "星澜用户",
        "avatar_seed": avatar_seed or user_id,
        "member_level": member_level,
        "points": int(points),
        "status": status,
        "created_at": created_at.isoformat() if created_at else None,
    }


_USER_COLUMNS = ("user_id, phone, nickname, avatar_seed, member_level, points, "
                 "status, created_at")


def get_user(user_id: str) -> dict | None:
    """按业务用户标识读取公开用户对象。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute(f"SELECT {_USER_COLUMNS} FROM shop_user WHERE user_id=%s",
                    (user_id,))
        row = cur.fetchone()
    return _public_user(row) if row else None


def user_exists(user_id: str) -> bool:
    """判断用户标识是否已注册；用于身份回落时的合法性检查。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT 1 FROM shop_user WHERE user_id=%s", (user_id,))
        return cur.fetchone() is not None


# ============================================================
# 注册 / 登录 / 会话
# ============================================================

def register(phone: str, password: str, nickname: str = "") -> dict:
    """手机号注册：校验格式与唯一性，写入 crm_profile 供售后使用。"""
    phone = (phone or "").strip()
    if not PHONE_RE.match(phone):
        raise AuthError("请输入 11 位手机号")
    if len(password or "") < 6:
        raise AuthError("密码至少 6 位")
    nickname = (nickname or "").strip()[:20]
    password_hash = hash_password(password)
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT 1 FROM shop_user WHERE phone=%s", (phone,))
        if cur.fetchone() is not None:
            raise AuthError("这个手机号已经注册，请直接登录")
        user_id = _new_user_id()
        # 极小概率撞号时重试；用户标识是随机 16 进制，碰撞概率可忽略。
        for _ in range(5):
            cur.execute("SELECT 1 FROM shop_user WHERE user_id=%s", (user_id,))
            if cur.fetchone() is None:
                break
            user_id = _new_user_id()
        cur.execute("""
            INSERT INTO shop_user
                (user_id, phone, password_hash, nickname, avatar_seed,
                 member_level, points)
            VALUES (%s,%s,%s,%s,%s,'普通会员',0)
            RETURNING user_id, phone, nickname, avatar_seed, member_level,
                      points, status, created_at
        """, (user_id, phone, password_hash, nickname or "星澜用户", user_id[:6]))
        row = cur.fetchone()
        # 售后 Agent 依赖 crm_profile；注册即建档案，设备为空是正常状态。
        cur.execute("""
            INSERT INTO crm_profile (user_id, name, phone, address, is_mock)
            VALUES (%s,%s,%s,'{}'::jsonb,FALSE)
            ON CONFLICT (user_id) DO UPDATE
               SET name = EXCLUDED.name, phone = EXCLUDED.phone
        """, (user_id, nickname or "星澜用户", phone))
    return _public_user(row)


def login(phone: str, password: str) -> tuple[str, dict]:
    """手机号 + 密码登录，返回 (令牌, 用户对象)。"""
    phone = (phone or "").strip()
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT user_id, phone, nickname, avatar_seed, member_level, points,
                   status, created_at, password_hash
              FROM shop_user WHERE phone=%s
        """, (phone,))
        row = cur.fetchone()
        # 列顺序：0 user_id … 6 status, 7 created_at, 8 password_hash。
        if row is None or row[6] != "active":
            raise AuthError("手机号或密码不正确")
        if not verify_password(password, row[8]):
            raise AuthError("手机号或密码不正确")
        token = secrets.token_urlsafe(32)
        cur.execute("""
            INSERT INTO shop_user_session (token, user_id, expires_at)
            VALUES (%s,%s,now() + make_interval(days => %s))
        """, (token, row[0], SESSION_DAYS))
    return token, _public_user(row[:8])


def logout(token: str) -> None:
    """删除令牌；令牌不存在按幂等处理。"""
    if not token:
        return
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM shop_user_session WHERE token=%s", (token,))


def user_by_token(token: str | None) -> dict | None:
    """按令牌读取有效用户；过期会话顺手删除。"""
    if not token:
        return None
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute(f"""
            SELECT u.{_USER_COLUMNS.replace(', ', ', u.')}, s.expires_at
              FROM shop_user_session s
              JOIN shop_user u ON u.user_id = s.user_id
             WHERE s.token=%s
        """, (token,))
        row = cur.fetchone()
        if row is None:
            return None
        if row[8] <= datetime.now(timezone.utc):
            cur.execute("DELETE FROM shop_user_session WHERE token=%s", (token,))
            return None
        cur.execute("UPDATE shop_user_session SET last_seen_at=now() WHERE token=%s",
                    (token,))
    return _public_user(row[:8])


def bearer_token(authorization: str | None) -> str:
    """从 ``Authorization: Bearer xxx`` 中取出令牌；格式不对返回空串。"""
    value = (authorization or "").strip()
    if value.lower().startswith("bearer "):
        return value[7:].strip()
    return ""


def resolve_identity(authorization: str | None,
                     demo_user: str | None) -> dict:
    """统一身份解析：优先 Bearer 令牌，其次 X-Demo-User，最后默认演示用户。

    返回 ``{user_id, user, authenticated}``。令牌存在但无效时抛
    ``Unauthorized``，避免「令牌过期却悄悄回落到演示用户」这种串号。
    """
    token = bearer_token(authorization)
    if token:
        user = user_by_token(token)
        if user is None:
            raise Unauthorized("登录已过期，请重新登录")
        return {"user_id": user["user_id"], "user": user, "authenticated": True}
    user_id = identity.resolve_user_id(demo_user)
    return {"user_id": user_id, "user": get_user(user_id),
            "authenticated": user_id in identity.DEMO_USER_IDS}


# ============================================================
# 个人资料
# ============================================================

def update_profile(user_id: str, nickname: str | None = None,
                   avatar_seed: str | None = None) -> dict:
    """更新昵称/头像种子；空值表示不改。"""
    fields, args = [], []
    if nickname is not None:
        nickname = nickname.strip()[:20]
        if not nickname:
            raise AuthError("昵称不能为空")
        fields.append("nickname=%s")
        args.append(nickname)
    if avatar_seed is not None:
        fields.append("avatar_seed=%s")
        args.append(avatar_seed.strip()[:20])
    if not fields:
        return get_user(user_id) or {}
    args.append(user_id)
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE shop_user SET {', '.join(fields)}, updated_at=now() "
                    f"WHERE user_id=%s", args)
    return get_user(user_id) or {}


# ============================================================
# 收货地址
# ============================================================

def _address_row(row) -> dict:
    (address_id, receiver, phone, province, city, district, detail, tag,
     is_default) = row
    return {
        "id": address_id, "receiver": receiver, "phone": phone,
        "phone_masked": phone[:3] + "****" + phone[-4:] if len(phone) == 11 else phone,
        "province": province, "city": city, "district": district,
        "detail": detail, "tag": tag, "is_default": bool(is_default),
        "full": f"{province}{city}{district}{detail}",
    }


_ADDRESS_COLUMNS = ("id, receiver, phone, province, city, district, detail, tag, "
                    "is_default")


def list_addresses(user_id: str) -> list[dict]:
    """按默认地址优先、创建时间倒序返回地址簿。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute(f"""
            SELECT {_ADDRESS_COLUMNS} FROM shop_user_address
             WHERE user_id=%s ORDER BY is_default DESC, id DESC
        """, (user_id,))
        return [_address_row(row) for row in cur.fetchall()]


def default_address(user_id: str) -> dict | None:
    """读取默认地址；没有默认地址时取最近一条。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute(f"""
            SELECT {_ADDRESS_COLUMNS} FROM shop_user_address
             WHERE user_id=%s ORDER BY is_default DESC, id DESC LIMIT 1
        """, (user_id,))
        row = cur.fetchone()
    return _address_row(row) if row else None


def create_address(user_id: str, receiver: str, phone: str, province: str,
                   city: str, district: str, detail: str, tag: str = "家",
                   is_default: bool = False) -> dict:
    """新增地址；第一条地址自动设为默认。"""
    receiver, phone, detail = (receiver or "").strip(), (phone or "").strip(), (detail or "").strip()
    if not receiver:
        raise AuthError("请填写收货人")
    if not PHONE_RE.match(phone):
        raise AuthError("请填写 11 位收货电话")
    if not detail:
        raise AuthError("请填写详细地址")
    tag = tag if tag in {"家", "公司", "学校", "其他"} else "家"
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM shop_user_address WHERE user_id=%s", (user_id,))
        first = cur.fetchone()[0] == 0
        if first or is_default:
            cur.execute("UPDATE shop_user_address SET is_default=FALSE WHERE user_id=%s",
                        (user_id,))
        cur.execute(f"""
            INSERT INTO shop_user_address
                (user_id, receiver, phone, province, city, district, detail, tag,
                 is_default)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
            RETURNING {_ADDRESS_COLUMNS}
        """, (user_id, receiver, phone, province, city, district, detail, tag,
              first or is_default))
        row = cur.fetchone()
    return _address_row(row)


def update_address(user_id: str, address_id: int, **fields) -> dict:
    """修改地址；只允许改白名单字段。设为默认时会清掉其他默认地址。"""
    allowed = {"receiver", "phone", "province", "city", "district", "detail",
               "tag", "is_default"}
    updates = {key: value for key, value in fields.items() if key in allowed}
    if not updates:
        raise AuthError("没有可更新的字段")
    if "phone" in updates and not PHONE_RE.match(str(updates["phone"]).strip()):
        raise AuthError("请填写 11 位收货电话")
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT 1 FROM shop_user_address WHERE id=%s AND user_id=%s",
                    (address_id, user_id))
        if cur.fetchone() is None:
            raise LookupError("地址不存在")
        if updates.get("is_default"):
            cur.execute("UPDATE shop_user_address SET is_default=FALSE WHERE user_id=%s",
                        (user_id,))
        assignments = ", ".join(f"{key}=%s" for key in updates)
        cur.execute(f"""
            UPDATE shop_user_address SET {assignments}, updated_at=now()
             WHERE id=%s AND user_id=%s
        """, [*updates.values(), address_id, user_id])
        cur.execute(f"SELECT {_ADDRESS_COLUMNS} FROM shop_user_address WHERE id=%s",
                    (address_id,))
        row = cur.fetchone()
    return _address_row(row)


def delete_address(user_id: str, address_id: int) -> None:
    """删除地址；删掉默认地址后自动补一个默认，避免下单时没有默认地址。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM shop_user_address WHERE id=%s AND user_id=%s",
                    (address_id, user_id))
        cur.execute("""
            UPDATE shop_user_address SET is_default=TRUE
             WHERE id = (SELECT id FROM shop_user_address WHERE user_id=%s
                          ORDER BY id DESC LIMIT 1)
               AND NOT EXISTS (SELECT 1 FROM shop_user_address
                                WHERE user_id=%s AND is_default=TRUE)
        """, (user_id, user_id))


# ============================================================
# 收藏
# ============================================================

def favorite_ids(user_id: str) -> set[int]:
    """当前用户收藏的产品 id 集合。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT product_id FROM shop_favorite WHERE user_id=%s", (user_id,))
        return {row[0] for row in cur.fetchall()}


def toggle_favorite(user_id: str, product_id: int) -> dict:
    """收藏/取消收藏，返回 {favorited, count}。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT 1 FROM shop_sku WHERE product_id=%s AND status='on_sale'",
                    (product_id,))
        if cur.fetchone() is None:
            raise LookupError("商品不存在或已下架")
        cur.execute("""
            DELETE FROM shop_favorite WHERE user_id=%s AND product_id=%s
            RETURNING product_id
        """, (user_id, product_id))
        removed = cur.fetchone()
        favorited = removed is None
        if favorited:
            cur.execute("""
                INSERT INTO shop_favorite (user_id, product_id)
                VALUES (%s,%s) ON CONFLICT DO NOTHING
            """, (user_id, product_id))
        cur.execute("SELECT count(*) FROM shop_favorite WHERE user_id=%s", (user_id,))
        count = cur.fetchone()[0]
    return {"favorited": favorited, "count": count}


def list_favorites(user_id: str) -> dict:
    """收藏列表：返回商品卡片与总数。"""
    from . import store
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT product_id FROM shop_favorite
             WHERE user_id=%s ORDER BY created_at DESC
        """, (user_id,))
        ids = [row[0] for row in cur.fetchall()]
    products = []
    for product_id in ids:
        found = store.product_card(product_id)
        if found is not None:
            products.append(found)
    return {"products": products, "total": len(products)}


# ============================================================
# 优惠券
# ============================================================

def _coupon_row(row) -> dict:
    (promotion_id, code, title, amount, threshold, category_id, ends_at,
     status) = row
    expired = ends_at is not None and ends_at <= datetime.now(timezone.utc)
    return {
        "id": promotion_id, "code": code, "title": title,
        "amount": float(amount),
        "threshold": float(threshold) if threshold is not None else 0,
        "category_id": category_id,
        "ends_at": ends_at.isoformat() if ends_at else None,
        "status": "expired" if expired and status == "unused" else status,
    }


def available_coupons(user_id: str) -> list[dict]:
    """可领取的优惠券：当前有效、该用户尚未领取。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT p.id, p.code, p.title, p.amount, p.threshold, p.category_id,
                   p.ends_at, 'available' AS status
              FROM shop_promotion p
             WHERE p.kind='coupon'
               AND now() BETWEEN p.starts_at AND p.ends_at
               AND NOT EXISTS (
                   SELECT 1 FROM shop_user_coupon c
                    WHERE c.user_id=%s AND c.promotion_id=p.id)
             ORDER BY p.amount DESC, p.code
        """, (user_id,))
        return [_coupon_row(row) for row in cur.fetchall()]


def my_coupons(user_id: str) -> list[dict]:
    """我的卡包：未使用在前，已过期按时间排后。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT p.id, p.code, p.title, p.amount, p.threshold, p.category_id,
                   p.ends_at, c.status
              FROM shop_user_coupon c
              JOIN shop_promotion p ON p.id = c.promotion_id
             WHERE c.user_id=%s
             ORDER BY CASE c.status WHEN 'unused' THEN 0 WHEN 'used' THEN 1 ELSE 2 END,
                      p.ends_at
        """, (user_id,))
        return [_coupon_row(row) for row in cur.fetchall()]


def claim_coupon(user_id: str, code: str) -> dict:
    """领取优惠券；重复领取幂等返回已领取的券。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT id FROM shop_promotion
             WHERE code=%s AND kind='coupon'
               AND now() BETWEEN starts_at AND ends_at
        """, (code,))
        row = cur.fetchone()
        if row is None:
            raise LookupError("优惠券不存在或已过期")
        promotion_id = row[0]
        cur.execute("""
            INSERT INTO shop_user_coupon (user_id, promotion_id)
            VALUES (%s,%s)
            ON CONFLICT (user_id, promotion_id) DO NOTHING
        """, (user_id, promotion_id))
        cur.execute("""
            SELECT p.id, p.code, p.title, p.amount, p.threshold, p.category_id,
                   p.ends_at, c.status
              FROM shop_user_coupon c
              JOIN shop_promotion p ON p.id = c.promotion_id
             WHERE c.user_id=%s AND c.promotion_id=%s
        """, (user_id, promotion_id))
        return _coupon_row(cur.fetchone())


def coupon_discount(user_id: str, code: str, subtotal: float,
                    category_ids: set[str] | None = None) -> dict:
    """校验并计算优惠券折扣，供购物车预览与下单共用。

    返回 ``{ok, code, amount, message}``；不满足门槛、品类不符或已领取但
    已使用都会返回 ok=False，而不是抛异常，页面可直接展示原因。
    """
    if not code:
        return {"ok": False, "code": "", "amount": 0.0, "message": ""}
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT p.id, p.title, p.amount, p.threshold, p.category_id,
                   p.ends_at, c.status
              FROM shop_promotion p
              LEFT JOIN shop_user_coupon c
                     ON c.promotion_id = p.id AND c.user_id = %s
             WHERE p.code=%s AND p.kind='coupon'
        """, (user_id, code))
        row = cur.fetchone()
    if row is None:
        return {"ok": False, "code": code, "amount": 0.0, "message": "优惠券不存在"}
    _, title, amount, threshold, category_id, ends_at, status = row
    if ends_at is not None and ends_at <= datetime.now(timezone.utc):
        return {"ok": False, "code": code, "amount": 0.0, "message": "优惠券已过期"}
    if status is None:
        return {"ok": False, "code": code, "amount": 0.0, "message": "请先领取这张券"}
    if status != "unused":
        return {"ok": False, "code": code, "amount": 0.0, "message": "优惠券已使用"}
    if category_id and category_ids is not None and category_id not in category_ids:
        return {"ok": False, "code": code, "amount": 0.0,
                "message": "该券不适用于当前商品"}
    threshold_value = float(threshold or 0)
    if subtotal < threshold_value:
        return {"ok": False, "code": code, "amount": 0.0,
                "message": f"满 ¥{threshold_value:,.0f} 可用"}
    return {"ok": True, "code": code, "amount": round(min(float(amount), subtotal), 2),
            "message": f"已减 ¥{float(amount):,.0f}", "title": title}


def mark_coupon_used(cur, user_id: str, code: str, order_id: int) -> None:
    """下单成功后核销优惠券；没有领取记录时不做任何事。"""
    if not code:
        return
    cur.execute("""
        UPDATE shop_user_coupon c
           SET status='used', used_at=now(), used_order_id=%s
          FROM shop_promotion p
         WHERE c.promotion_id = p.id AND c.user_id=%s AND p.code=%s
           AND c.status='unused'
    """, (order_id, user_id, code))


def restore_coupon(cur, order_id: int) -> None:
    """取消/超时/退款时把券退回卡包。"""
    cur.execute("""
        UPDATE shop_user_coupon
           SET status='unused', used_at=NULL, used_order_id=NULL
         WHERE used_order_id=%s
    """, (order_id,))


# ============================================================
# 演示账号与购物车合并
# ============================================================

def ensure_demo_users() -> dict:
    """幂等写入演示账号：demo-user / demo-vip，并各给一条收货地址。

    演示账号沿用 P4 的 user_id，因此原有会话、购物车、订单不需要迁移。
    """
    rows = [
        ("demo-user", "13800000001", "林晓", "上海", "上海市", "浦东新区",
         "海桐路 88 弄 6 号 1202 室"),
        ("demo-vip", "13800000002", "周岚", "北京", "北京市", "朝阳区",
         "望京西路 12 号院 3 号楼 801 室"),
    ]
    inserted = updated = 0
    with pg.connect() as conn, conn.cursor() as cur:
        for user_id, phone, nickname, province, city, district, detail in rows:
            password_hash = hash_password(DEMO_PASSWORD)
            cur.execute("""
                INSERT INTO shop_user
                    (user_id, phone, password_hash, nickname, avatar_seed,
                     member_level, points)
                VALUES (%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (user_id) DO UPDATE SET
                    phone = EXCLUDED.phone,
                    password_hash = EXCLUDED.password_hash,
                    nickname = EXCLUDED.nickname,
                    avatar_seed = EXCLUDED.avatar_seed,
                    member_level = EXCLUDED.member_level,
                    points = EXCLUDED.points,
                    updated_at = now()
                RETURNING (xmax = 0) AS inserted
            """, (user_id, phone, password_hash, nickname, user_id[:6],
                  "银卡会员" if user_id == "demo-vip" else "普通会员",
                  2680 if user_id == "demo-vip" else 320))
            row = cur.fetchone()
            if row and row[0]:
                inserted += 1
            else:
                updated += 1
            cur.execute("""
                SELECT count(*) FROM shop_user_address WHERE user_id=%s
            """, (user_id,))
            if cur.fetchone()[0] == 0:
                cur.execute("""
                    INSERT INTO shop_user_address
                        (user_id, receiver, phone, province, city, district,
                         detail, tag, is_default)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,'家',TRUE)
                """, (user_id, nickname, phone, province, city, district, detail))
    return {"inserted": inserted, "updated": updated}


def merge_guest_cart(user_id: str, guest_token: str | None) -> dict:
    """登录后把游客购物车并入账户购物车。

    - 游客车不存在 / 已属于该用户：直接返回；
    - 账户已有同 SKU：数量相加（上限 99）；
    - 合并后删除游客车，令牌不再有效。
    """
    if not guest_token:
        return {"merged": 0}
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT id, user_id FROM shop_cart WHERE token=%s", (guest_token,))
        guest = cur.fetchone()
        if guest is None:
            return {"merged": 0}
        guest_id, owner = guest
        if owner == user_id:
            return {"merged": 0, "cart_token": guest_token}
        cur.execute("""
            SELECT id FROM shop_cart WHERE user_id=%s ORDER BY updated_at DESC LIMIT 1
        """, (user_id,))
        existing = cur.fetchone()
        if existing is None:
            cur.execute("UPDATE shop_cart SET user_id=%s, updated_at=now() WHERE id=%s",
                        (user_id, guest_id))
            return {"merged": 1, "cart_token": guest_token}
        target_id = existing[0]
        cur.execute("SELECT sku_id, quantity FROM shop_cart_item WHERE cart_id=%s",
                    (guest_id,))
        for sku_id, quantity in cur.fetchall():
            cur.execute("""
                INSERT INTO shop_cart_item (cart_id, sku_id, quantity)
                VALUES (%s,%s,%s)
                ON CONFLICT (cart_id, sku_id)
                DO UPDATE SET quantity = LEAST(99, shop_cart_item.quantity + EXCLUDED.quantity)
            """, (target_id, sku_id, quantity))
        cur.execute("DELETE FROM shop_cart WHERE id=%s", (guest_id,))
        cur.execute("UPDATE shop_cart SET updated_at=now() WHERE id=%s", (target_id,))
        cur.execute("SELECT token FROM shop_cart WHERE id=%s", (target_id,))
        return {"merged": 1, "cart_token": cur.fetchone()[0]}
