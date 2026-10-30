"""P5 交易写路径：购物车、下单、mock 支付、取消与超时释放。

为什么单独一个模块
------------------
``toolkit`` 的四个工具是只读的，并且有机器断言（调用前后行数不变）。
交易写入如果混进工具层，要么破坏断言，要么诱使后来的人改断言。
所以写路径物理隔离在这里，只被 ``serve/shop_api.py`` 调用。

库存口径
--------
可用库存 = ``quantity - reserved``，唯一实现在 ``store.available_stock()``。
下单只增加 ``reserved``（预留），支付时才同时减少 ``reserved`` 与 ``quantity``
（预留转实扣），取消/超时只减少 ``reserved``。

并发正确性
----------
预留用条件 UPDATE（docs/24 D6）：``quantity - reserved >= n`` 与扣减在同一条
SQL 里完成，返回 0 行即库存不足。不要把「先查再改」拆成两步，那会产生时窗。

订单状态机
----------
created --支付--> paid --发货--> shipped --完成--> completed
   ├--用户取消--> cancelled
   └--30 分钟未支付--> expired
拼写以 DDL 为准：cancelled 是双 l。
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import threading
import time
from datetime import datetime, timezone

from ..storage import pg
from . import identity, store

# 订单超时时间（秒）。默认 30 分钟；测试用 ORDER_TTL_SECONDS=3 缩短等待。
ORDER_TTL_SECONDS = int(os.environ.get("ORDER_TTL_SECONDS", "1800"))

# 下单幂等窗口（秒）：同一 (user, cart_token, address_hash) 在此窗口内只出一单。
IDEMPOTENCY_WINDOW_SECONDS = int(os.environ.get("ORDER_IDEMPOTENCY_SECONDS", "300"))

# 状态 → 中文说明，前端直接展示，不在页面里维护映射。
STATUS_TEXT = {
    "created": "待支付",
    "paid": "已支付",
    "shipped": "已发货",
    "completed": "已完成",
    "cancelled": "已取消",
    "expired": "已超时",
}

# 进程内幂等表：key=(user_id, cart_token, address_hash)，value=(order_id, 时间戳)。
# 单进程演示环境够用；多实例部署时要换成数据库唯一键（docs/24 A2）。
_IDEMPOTENCY: dict[tuple[str, str, str], tuple[int, float]] = {}
_IDEMPOTENCY_LOCK = threading.Lock()


class OrderError(Exception):
    """交易类错误的基类；status 是建议的 HTTP 状态码。"""

    status = 400


class CartEmptyError(OrderError):
    """购物车为空（或令牌不属于当前身份），无法下单。"""

    status = 409


class StockError(OrderError):
    """库存不足；带 sku_id 与当前可用数量，便于前端给出准确提示。"""

    status = 409

    def __init__(self, sku_id: int, available: int, requested: int):
        self.sku_id = sku_id
        self.available = available
        self.requested = requested
        super().__init__(f"库存不足：SKU {sku_id} 当前可用 {available} 件，需要 {requested} 件")


class OrderStateError(OrderError):
    """当前状态不允许该操作，例如支付已取消的订单。"""

    status = 409


# ------------------------------------------------------------
# 购物车
# ------------------------------------------------------------

def _cart_item_rows(cur, cart_id: int) -> list[dict]:
    """读取购物车条目，并带上 SKU 展示信息与实时可用库存。

    返回的字段刻意兼容 P2 前端的购物车卡片：price.sale / image_url / model。
    """
    cur.execute("""
        SELECT ci.id, ci.sku_id, ci.quantity,
               s.product_id, s.sku_code, s.title, s.image_url,
               s.category_id, c.display_name, p.model,
               s.sale_price, s.list_price, s.currency, s.price_source, s.is_mock,
               COALESCE(inv.quantity, 0) - COALESCE(inv.reserved, 0) AS available
          FROM shop_cart_item ci
          JOIN shop_sku s ON s.id = ci.sku_id
          JOIN products p ON p.id = s.product_id
          JOIN categories c ON c.id = s.category_id
          LEFT JOIN (
              SELECT sku_id, SUM(quantity) AS quantity, SUM(reserved) AS reserved
                FROM shop_inventory GROUP BY sku_id
          ) inv ON inv.sku_id = s.id
         WHERE ci.cart_id = %s
         ORDER BY ci.added_at, ci.id
    """, (cart_id,))
    items = []
    for row in cur.fetchall():
        (item_id, sku_id, quantity, product_id, sku_code, title, image_url,
         category_id, category_name, model, sale, list_price, currency,
         price_source, price_mock, available) = row
        available = max(0, int(available))
        items.append({
            "id": item_id,
            "sku_id": sku_id,
            "product_id": product_id,
            "sku_code": sku_code,
            "title": title,
            "model": model,
            "category_id": category_id,
            "category_name": category_name,
            "image_url": image_url,
            "price": {"sale": float(sale), "list": float(list_price),
                      "currency": currency, "source": price_source,
                      "is_mock": bool(price_mock)},
            "quantity": quantity,
            "available_stock": available,
            "in_stock": available >= quantity,
            "line_total": round(float(sale) * quantity, 2),
        })
    return items


def _cart_payload(token: str | None, items: list[dict]) -> dict:
    """组装购物车响应：令牌、条目、件数、小计与演示提示。"""
    total_quantity = sum(item["quantity"] for item in items)
    subtotal = round(sum(item["line_total"] for item in items), 2)
    return {
        "cart_token": token,
        "items": items,
        "total_quantity": total_quantity,
        "subtotal": subtotal,
        "is_mock": True,
        "notice": store.DEMO_NOTICE,
    }


def _find_cart(cur, user_id: str, token: str | None):
    """按令牌 + 身份查找购物车；令牌为空或不属于该身份都返回 None。"""
    if not token:
        return None
    cur.execute("SELECT id, token FROM shop_cart WHERE token = %s AND user_id = %s",
                (token, user_id))
    return cur.fetchone()


def get_cart(user_id: str, token: str | None = None) -> dict:
    """读取购物车。没有令牌时返回空车，不写任何行。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cart = _find_cart(cur, user_id, token)
        if cart is None:
            return _cart_payload(None, [])
        return _cart_payload(cart[1], _cart_item_rows(cur, cart[0]))


def add_item(user_id: str, token: str | None, sku_id: int, quantity: int = 1) -> dict:
    """加入购物车；没有令牌时先创建匿名购物车。

    数量夹在 1–99。已有同 SKU 就累加，累加后超过可用库存直接拒绝，
    避免把注定下单失败的条目留在车里。
    """
    amount = max(1, min(99, int(quantity or 1)))
    with pg.connect() as conn, conn.cursor() as cur:
        sku = store.sku_snapshot(sku_id)
        if sku is None:
            raise LookupError(f"商品不存在或已下架：{sku_id}")

        cart = _find_cart(cur, user_id, token)
        if cart is None:
            # 令牌为空、已失效或属于其他身份时都新开一辆车。
            # 不复用未知令牌：令牌是随机的，但「猜中别人的令牌」不应有任何效果。
            cur.execute("""
                INSERT INTO shop_cart (token, user_id) VALUES (%s, %s)
                RETURNING id, token
            """, (secrets.token_urlsafe(16), user_id))
            cart = cur.fetchone()
        cart_id, cart_token = cart

        cur.execute("SELECT quantity FROM shop_cart_item WHERE cart_id=%s AND sku_id=%s",
                    (cart_id, sku_id))
        existing = cur.fetchone()
        current = existing[0] if existing else 0
        target = min(99, current + amount)
        available = store.available_stock(sku_id, cur)
        if target > available:
            raise StockError(sku_id, available, target)

        cur.execute("""
            INSERT INTO shop_cart_item (cart_id, sku_id, quantity)
            VALUES (%s, %s, %s)
            ON CONFLICT (cart_id, sku_id)
            DO UPDATE SET quantity = EXCLUDED.quantity
        """, (cart_id, sku_id, target))
        cur.execute("UPDATE shop_cart SET updated_at = now() WHERE id = %s", (cart_id,))
        return _cart_payload(cart_token, _cart_item_rows(cur, cart_id))


def update_item(user_id: str, token: str | None, item_id: int, quantity: int) -> dict:
    """修改条目数量；quantity=0 等价删除。条目必须属于当前身份的购物车。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cart = _find_cart(cur, user_id, token)
        if cart is None:
            raise CartEmptyError("购物车不存在")
        cart_id, cart_token = cart
        cur.execute("SELECT sku_id FROM shop_cart_item WHERE id=%s AND cart_id=%s",
                    (item_id, cart_id))
        row = cur.fetchone()
        if row is None:
            raise LookupError("购物车条目不存在")
        sku_id = row[0]

        target = max(0, min(99, int(quantity or 0)))
        if target == 0:
            cur.execute("DELETE FROM shop_cart_item WHERE id=%s AND cart_id=%s",
                        (item_id, cart_id))
        else:
            available = store.available_stock(sku_id, cur)
            if target > available:
                raise StockError(sku_id, available, target)
            cur.execute("UPDATE shop_cart_item SET quantity=%s WHERE id=%s AND cart_id=%s",
                        (target, item_id, cart_id))
        cur.execute("UPDATE shop_cart SET updated_at = now() WHERE id = %s", (cart_id,))
        return _cart_payload(cart_token, _cart_item_rows(cur, cart_id))


def remove_item(user_id: str, token: str | None, item_id: int) -> dict:
    """删除购物车条目；不存在时按幂等处理，返回当前购物车。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cart = _find_cart(cur, user_id, token)
        if cart is None:
            raise CartEmptyError("购物车不存在")
        cart_id, cart_token = cart
        cur.execute("DELETE FROM shop_cart_item WHERE id=%s AND cart_id=%s",
                    (item_id, cart_id))
        cur.execute("UPDATE shop_cart SET updated_at = now() WHERE id = %s", (cart_id,))
        return _cart_payload(cart_token, _cart_item_rows(cur, cart_id))


def clear_items(user_id: str, token: str | None) -> dict:
    """清空购物车条目（保留购物车行，令牌继续有效）。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cart = _find_cart(cur, user_id, token)
        if cart is None:
            return _cart_payload(None, [])
        cart_id, cart_token = cart
        cur.execute("DELETE FROM shop_cart_item WHERE cart_id=%s", (cart_id,))
        cur.execute("UPDATE shop_cart SET updated_at = now() WHERE id = %s", (cart_id,))
        return _cart_payload(cart_token, [])


# ------------------------------------------------------------
# 订单读取
# ------------------------------------------------------------

def _order_items(cur, order_ids: list[int]) -> dict[int, list[dict]]:
    """批量读取订单明细，按 order_id 分组；商品已删除时保留标题快照。"""
    if not order_ids:
        return {}
    cur.execute("""
        SELECT oi.order_id, oi.sku_id, oi.title, oi.unit_price, oi.quantity,
               s.product_id, s.sku_code, s.image_url, p.model
          FROM shop_order_item oi
          LEFT JOIN shop_sku s ON s.id = oi.sku_id
          LEFT JOIN products p ON p.id = s.product_id
         WHERE oi.order_id = ANY(%s)
         ORDER BY oi.order_id, oi.id
    """, (order_ids,))
    grouped: dict[int, list[dict]] = {order_id: [] for order_id in order_ids}
    for (order_id, sku_id, title, unit_price, quantity, product_id,
         sku_code, image_url, model) in cur.fetchall():
        grouped[order_id].append({
            "sku_id": sku_id,
            "product_id": product_id,
            "sku_code": sku_code,
            "title": title,
            "model": model,
            "image_url": image_url,
            "quantity": quantity,
            "unit_price": float(unit_price),
            # 兼容 P2 订单页模板：价格仍放在 price.sale。
            "price": {"sale": float(unit_price), "is_mock": True},
        })
    return grouped


def _order_dict(row, items: list[dict]) -> dict:
    """把订单主表一行与明细组装成 API 结构。"""
    (order_id, order_no, user_id, status, total_amount, address,
     is_mock, created_at, paid_at, expire_at) = row
    return {
        "id": order_id,
        "order_no": order_no,
        "user_id": user_id,
        "status": status,
        "status_text": STATUS_TEXT.get(status, status),
        "total": float(total_amount),
        "total_amount": float(total_amount),
        "address": address or {},
        "items": items,
        "is_mock": bool(is_mock),
        "created_at": created_at.isoformat() if created_at else None,
        "paid_at": paid_at.isoformat() if paid_at else None,
        "expire_at": expire_at.isoformat() if expire_at else None,
    }


_ORDER_COLUMNS = ("id, order_no, user_id, status, total_amount, address, "
                  "is_mock, created_at, paid_at, expire_at")


def get_order(user_id: str, order_id: int) -> dict | None:
    """读取当前身份的一笔订单；不存在或不属于该身份返回 None。"""
    expire_orders()
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute(f"SELECT {_ORDER_COLUMNS} FROM shop_order WHERE id=%s AND user_id=%s",
                    (order_id, user_id))
        row = cur.fetchone()
        if row is None:
            return None
        items = _order_items(cur, [order_id]).get(order_id, [])
    return _order_dict(row, items)


def list_orders(user_id: str, limit: int = 20, offset: int = 0) -> dict:
    """分页列出当前身份订单，最新在前。"""
    expire_orders()
    limit = max(1, min(50, int(limit)))
    offset = max(0, int(offset))
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM shop_order WHERE user_id=%s", (user_id,))
        total = cur.fetchone()[0]
        cur.execute(f"""
            SELECT {_ORDER_COLUMNS} FROM shop_order
             WHERE user_id=%s ORDER BY created_at DESC, id DESC
             LIMIT %s OFFSET %s
        """, (user_id, limit, offset))
        rows = cur.fetchall()
        items = _order_items(cur, [row[0] for row in rows])
    return {
        "orders": [_order_dict(row, items.get(row[0], [])) for row in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
        "is_mock": True,
        "notice": store.DEMO_NOTICE,
    }


# ------------------------------------------------------------
# 预留、释放与超时
# ------------------------------------------------------------

def _reserve(cur, sku_id: int, quantity: int) -> None:
    """条件 UPDATE 预留库存；返回 0 行即库存不足。

    判断与扣减在同一条 SQL 完成，并发事务会在行锁上排队，
    等前一个事务提交后重新按最新 reserved 判断，因此不会超卖。
    """
    cur.execute("""
        UPDATE shop_inventory
           SET reserved = reserved + %s, updated_at = now()
         WHERE sku_id = %s AND quantity - reserved >= %s
        RETURNING reserved
    """, (quantity, sku_id, quantity))
    if cur.fetchone() is None:
        raise StockError(sku_id, store.available_stock(sku_id, cur), quantity)


def _release(cur, sku_id: int, quantity: int) -> None:
    """取消/超时释放预留：只减 reserved，quantity 从未变过。"""
    cur.execute("""
        UPDATE shop_inventory
           SET reserved = reserved - %s, updated_at = now()
         WHERE sku_id = %s AND reserved >= %s
    """, (quantity, sku_id, quantity))
    if cur.rowcount == 0:
        # 数据不一致必须暴露：静默忽略会让 reserved 永远偏高，最后变成虚假缺货。
        raise OrderStateError(f"释放预留失败：SKU {sku_id} 的 reserved 小于 {quantity}")


def _consume(cur, sku_id: int, quantity: int) -> None:
    """支付成功：预留转实扣，reserved 与 quantity 同时减少。"""
    cur.execute("""
        UPDATE shop_inventory
           SET reserved = reserved - %s,
               quantity = quantity - %s,
               updated_at = now()
         WHERE sku_id = %s AND reserved >= %s AND quantity >= %s
    """, (quantity, quantity, sku_id, quantity, quantity))
    if cur.rowcount == 0:
        raise OrderStateError(f"实扣失败：SKU {sku_id} 的预留或库存不足 {quantity}")


def _release_order(cur, order_id: int) -> None:
    """按订单明细逐条释放预留。"""
    cur.execute("SELECT sku_id, quantity FROM shop_order_item WHERE order_id=%s",
                (order_id,))
    for sku_id, quantity in cur.fetchall():
        if sku_id is not None:
            _release(cur, sku_id, quantity)


def expire_orders(now=None) -> dict:
    """把已超时的 created 订单标记为 expired，并释放预留。

    惰性清理：启动时、下单前、支付前、查询订单前各调一次，
    不引入 cron / APScheduler（docs/24 A3）。
    """
    expired_ids: list[int] = []
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT id FROM shop_order
             WHERE status = 'created'
               AND expire_at IS NOT NULL
               AND expire_at < COALESCE(%s, now())
             FOR UPDATE SKIP LOCKED
        """, (now,))
        ids = [row[0] for row in cur.fetchall()]
        for order_id in ids:
            _release_order(cur, order_id)
            cur.execute("""
                UPDATE shop_order SET status='expired' WHERE id=%s AND status='created'
            """, (order_id,))
            expired_ids.append(order_id)
    return {"expired": len(expired_ids), "order_ids": expired_ids}


# ------------------------------------------------------------
# 下单、支付、取消
# ------------------------------------------------------------

def _address_hash(address: dict) -> str:
    """地址归一化哈希：键排序后取 md5，作为幂等键的一部分。"""
    payload = json.dumps(address or {}, ensure_ascii=False, sort_keys=True)
    return hashlib.md5(payload.encode("utf-8")).hexdigest()


def _order_no() -> str:
    """生成对外订单号：SO + 秒级时间 + 6 位随机，避免并发下重号。"""
    return f"SO{datetime.now(timezone.utc):%Y%m%d%H%M%S}{secrets.randbelow(1_000_000):06d}"


def _remember_idempotent(user_id: str, token: str, address_hash: str,
                         order_id: int) -> None:
    """记录幂等键与订单号，并顺手清掉过窗口的旧记录。"""
    now = time.time()
    key = (user_id, token or "", address_hash)
    with _IDEMPOTENCY_LOCK:
        for old_key, (_, stamp) in list(_IDEMPOTENCY.items()):
            if now - stamp > IDEMPOTENCY_WINDOW_SECONDS:
                del _IDEMPOTENCY[old_key]
        _IDEMPOTENCY[key] = (order_id, now)


def _idempotent_hit(user_id: str, token: str, address_hash: str) -> int | None:
    """查幂等表；窗口内命中返回已有订单 id。"""
    key = (user_id, token or "", address_hash)
    with _IDEMPOTENCY_LOCK:
        value = _IDEMPOTENCY.get(key)
        if value is None:
            return None
        order_id, stamp = value
        if time.time() - stamp > IDEMPOTENCY_WINDOW_SECONDS:
            del _IDEMPOTENCY[key]
            return None
        return order_id


def create_order(user_id: str, token: str | None, address: dict | None = None) -> dict:
    """从购物车创建订单：预留库存、写订单快照、清空购物车条目。

    地址为空时回落到 ``crm_profile.address``（游客则为空对象）。
    同一 (身份, 购物车令牌, 地址哈希) 在 5 分钟内只出一单。
    """
    profile = identity.profile(user_id)
    address = dict(address or (profile or {}).get("address") or {})
    address_hash = _address_hash(address)

    # 幂等检查放在最前：连点第二下时购物车已经空了，但应返回同一笔订单。
    existing = _idempotent_hit(user_id, token or "", address_hash)
    if existing is not None:
        found = get_order(user_id, existing)
        if found is not None:
            return found

    expire_orders()

    with pg.connect() as conn, conn.cursor() as cur:
        cart = _find_cart(cur, user_id, token)
        if cart is None:
            raise CartEmptyError("购物车为空或已失效，请重新加购")
        cart_id, cart_token = cart

        # 锁住购物车行：同一辆车的并发结算排队执行，第二笔会看到空车。
        cur.execute("SELECT id FROM shop_cart WHERE id=%s FOR UPDATE", (cart_id,))
        cur.execute("""
            SELECT ci.sku_id, ci.quantity, s.title, s.sale_price
              FROM shop_cart_item ci
              JOIN shop_sku s ON s.id = ci.sku_id
             WHERE ci.cart_id=%s
             ORDER BY ci.id
        """, (cart_id,))
        lines = cur.fetchall()
        if not lines:
            existing = _idempotent_hit(user_id, cart_token, address_hash)
            if existing is not None:
                found = get_order(user_id, existing)
                if found is not None:
                    return found
            raise CartEmptyError("购物车为空，无法下单")

        # 逐条预留；任何一条失败，上下文管理器整体回滚，前面的预留一起撤销。
        for sku_id, quantity, _title, _price in lines:
            _reserve(cur, sku_id, quantity)

        total = round(sum(float(price) * quantity for _, quantity, _, price in lines), 2)
        cur.execute("""
            INSERT INTO shop_order
                (order_no, user_id, status, total_amount, address, is_mock, expire_at)
            VALUES (%s, %s, 'created', %s, %s::jsonb, TRUE,
                    now() + make_interval(secs => %s))
            RETURNING id
        """, (_order_no(), user_id, total,
              json.dumps(address, ensure_ascii=False), ORDER_TTL_SECONDS))
        order_id = cur.fetchone()[0]

        for sku_id, quantity, title, price in lines:
            cur.execute("""
                INSERT INTO shop_order_item
                    (order_id, sku_id, title, unit_price, quantity)
                VALUES (%s, %s, %s, %s, %s)
            """, (order_id, sku_id, title, price, quantity))

        cur.execute("DELETE FROM shop_cart_item WHERE cart_id=%s", (cart_id,))
        cur.execute("UPDATE shop_cart SET updated_at = now() WHERE id=%s", (cart_id,))

    _remember_idempotent(user_id, cart_token, address_hash, order_id)
    return get_order(user_id, order_id)


def pay_order(user_id: str, order_id: int) -> dict:
    """mock 支付：created → paid，预留转实扣。已支付订单幂等返回。"""
    expire_orders()
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT id, status, expire_at FROM shop_order
             WHERE id=%s AND user_id=%s FOR UPDATE
        """, (order_id, user_id))
        row = cur.fetchone()
        if row is None:
            raise LookupError("订单不存在")
        _, status, expire_at = row
        if status == "paid":
            return get_order(user_id, order_id)
        if status != "created":
            raise OrderStateError(f"订单当前状态为「{STATUS_TEXT.get(status, status)}」，不能支付")
        if expire_at is not None and expire_at <= datetime.now(timezone.utc):
            _release_order(cur, order_id)
            cur.execute("UPDATE shop_order SET status='expired' WHERE id=%s", (order_id,))
            raise OrderStateError("订单已超时，请重新下单")

        cur.execute("SELECT sku_id, quantity FROM shop_order_item WHERE order_id=%s",
                    (order_id,))
        for sku_id, quantity in cur.fetchall():
            if sku_id is not None:
                _consume(cur, sku_id, quantity)
        cur.execute("""
            UPDATE shop_order SET status='paid', paid_at=now() WHERE id=%s
        """, (order_id,))
    return get_order(user_id, order_id)


def cancel_order(user_id: str, order_id: int) -> dict:
    """用户取消：created → cancelled，释放预留。已取消/已超时幂等返回。"""
    expire_orders()
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT status FROM shop_order WHERE id=%s AND user_id=%s FOR UPDATE
        """, (order_id, user_id))
        row = cur.fetchone()
        if row is None:
            raise LookupError("订单不存在")
        status = row[0]
        if status in {"cancelled", "expired"}:
            return get_order(user_id, order_id)
        if status != "created":
            raise OrderStateError("已支付订单不支持取消（演示环境不接退款）")

        _release_order(cur, order_id)
        cur.execute("UPDATE shop_order SET status='cancelled' WHERE id=%s", (order_id,))
    return get_order(user_id, order_id)
