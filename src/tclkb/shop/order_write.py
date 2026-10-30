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
from . import accounts, identity, store

# 订单超时时间（秒）。默认 30 分钟；测试用 ORDER_TTL_SECONDS=3 缩短等待。
ORDER_TTL_SECONDS = int(os.environ.get("ORDER_TTL_SECONDS", "1800"))

# 下单幂等窗口（秒）：同一 (user, cart_token, address_hash) 在此窗口内只出一单。
IDEMPOTENCY_WINDOW_SECONDS = int(os.environ.get("ORDER_IDEMPOTENCY_SECONDS", "300"))

# 状态 → 中文说明，前端直接展示，不在页面里维护映射。
STATUS_TEXT = {
    "created": "待付款",
    "paid": "待发货",
    "shipped": "待收货",
    "completed": "已完成",
    "cancelled": "已取消",
    "expired": "已关闭",
    "refunding": "退款中",
    "refunded": "已退款",
}

# 支付方式白名单与展示文案；未知值回落到 wechat。
PAYMENT_METHODS = {
    "wechat": "微信支付",
    "alipay": "支付宝",
    "unionpay": "云闪付",
    "cod": "货到付款",
}

# 配送方式：标准 / 次日达 / 送装一体；运费规则集中在这里，避免前后端各写一份。
SHIPPING_METHODS = {
    "standard": {"name": "标准配送", "fee": 0, "free_over": 299},
    "express": {"name": "次日达", "fee": 29, "free_over": 2999},
    "install": {"name": "送装一体", "fee": 99, "free_over": 9999},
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

    返回的字段刻意兼容 P2 前端的购物车卡片：price.sale / image_url / model；
    P9 追加 selected（是否参与结算）、display_model 与 subtitle。
    """
    cur.execute("""
        SELECT ci.id, ci.sku_id, ci.quantity, ci.selected,
               s.product_id, s.sku_code, s.title, s.image_url,
               s.category_id, c.display_name, p.model,
               pc.display_model, pc.subtitle, pc.main_image,
               s.sale_price, s.list_price, s.currency, s.price_source, s.is_mock,
               COALESCE(inv.quantity, 0) - COALESCE(inv.reserved, 0) AS available
          FROM shop_cart_item ci
          JOIN shop_sku s ON s.id = ci.sku_id
          JOIN products p ON p.id = s.product_id
          JOIN categories c ON c.id = s.category_id
          LEFT JOIN shop_product_content pc ON pc.product_id = s.product_id
          LEFT JOIN (
              SELECT sku_id, SUM(quantity) AS quantity, SUM(reserved) AS reserved
                FROM shop_inventory GROUP BY sku_id
          ) inv ON inv.sku_id = s.id
         WHERE ci.cart_id = %s
         ORDER BY ci.added_at, ci.id
    """, (cart_id,))
    items = []
    for row in cur.fetchall():
        (item_id, sku_id, quantity, selected, product_id, sku_code, title, image_url,
         category_id, category_name, model, display_model, subtitle, main_image,
         sale, list_price, currency, price_source, price_mock, available) = row
        available = max(0, int(available))
        items.append({
            "id": item_id,
            "sku_id": sku_id,
            "product_id": product_id,
            "sku_code": sku_code,
            "title": title,
            "model": model,
            "display_model": display_model or model,
            "subtitle": subtitle or "",
            "category_id": category_id,
            "category_name": category_name,
            "image_url": main_image or image_url,
            "selected": bool(selected),
            "price": {"sale": float(sale), "list": float(list_price),
                      "currency": currency, "source": price_source,
                      "is_mock": bool(price_mock)},
            "quantity": quantity,
            "available_stock": available,
            "in_stock": available >= quantity,
            "line_total": round(float(sale) * quantity, 2),
        })
    return items


def shipping_fee(subtotal: float, method: str = "standard") -> float:
    """运费规则：达到门槛免运费，否则按配送方式收取固定运费。"""
    rule = SHIPPING_METHODS.get(method) or SHIPPING_METHODS["standard"]
    if subtotal <= 0:
        return 0.0
    if subtotal >= rule["free_over"]:
        return 0.0
    return float(rule["fee"])


def _cart_payload(token: str | None, items: list[dict]) -> dict:
    """组装购物车响应：令牌、条目、件数、小计与选中商品合计。"""
    total_quantity = sum(item["quantity"] for item in items)
    subtotal = round(sum(item["line_total"] for item in items), 2)
    selected = [item for item in items if item["selected"]]
    selected_quantity = sum(item["quantity"] for item in selected)
    selected_subtotal = round(sum(item["line_total"] for item in selected), 2)
    return {
        "cart_token": token,
        "items": items,
        "total_quantity": total_quantity,
        "subtotal": subtotal,
        "selected_quantity": selected_quantity,
        "selected_subtotal": selected_subtotal,
        "all_selected": bool(items) and len(selected) == len(items),
        "shipping_fee": shipping_fee(selected_subtotal),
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


def set_selected(user_id: str, token: str | None, item_id: int,
                 selected: bool) -> dict:
    """勾选/取消勾选单个购物车条目。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cart = _find_cart(cur, user_id, token)
        if cart is None:
            raise CartEmptyError("购物车不存在")
        cart_id, cart_token = cart
        cur.execute("""
            UPDATE shop_cart_item SET selected=%s WHERE id=%s AND cart_id=%s
        """, (bool(selected), item_id, cart_id))
        if cur.rowcount == 0:
            raise LookupError("购物车条目不存在")
        cur.execute("UPDATE shop_cart SET updated_at = now() WHERE id = %s", (cart_id,))
        return _cart_payload(cart_token, _cart_item_rows(cur, cart_id))


def select_all(user_id: str, token: str | None, selected: bool) -> dict:
    """全选/全不选。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cart = _find_cart(cur, user_id, token)
        if cart is None:
            raise CartEmptyError("购物车不存在")
        cart_id, cart_token = cart
        cur.execute("UPDATE shop_cart_item SET selected=%s WHERE cart_id=%s",
                    (bool(selected), cart_id))
        cur.execute("UPDATE shop_cart SET updated_at = now() WHERE id = %s", (cart_id,))
        return _cart_payload(cart_token, _cart_item_rows(cur, cart_id))


# ------------------------------------------------------------
# 订单读取
# ------------------------------------------------------------

def _order_items(cur, order_ids: list[int]) -> dict[int, list[dict]]:
    """批量读取订单明细，按 order_id 分组；商品已删除时保留标题快照。"""
    if not order_ids:
        return {}
    cur.execute("""
        SELECT oi.order_id, oi.sku_id, oi.title, oi.unit_price, oi.quantity,
               s.product_id, COALESCE(oi.sku_code, s.sku_code) AS sku_code,
               COALESCE(oi.image_url, pc.main_image, s.image_url) AS image_url,
               p.model, pc.display_model, oi.specs
          FROM shop_order_item oi
          LEFT JOIN shop_sku s ON s.id = oi.sku_id
          LEFT JOIN products p ON p.id = s.product_id
          LEFT JOIN shop_product_content pc ON pc.product_id = s.product_id
         WHERE oi.order_id = ANY(%s)
         ORDER BY oi.order_id, oi.id
    """, (order_ids,))
    grouped: dict[int, list[dict]] = {order_id: [] for order_id in order_ids}
    for (order_id, sku_id, title, unit_price, quantity, product_id,
         sku_code, image_url, model, display_model, specs) in cur.fetchall():
        grouped[order_id].append({
            "sku_id": sku_id,
            "product_id": product_id,
            "sku_code": sku_code,
            "title": title,
            "model": model,
            "display_model": display_model or model,
            "image_url": image_url,
            "quantity": quantity,
            "unit_price": float(unit_price),
            "specs": specs or {},
            # 兼容 P2 订单页模板：价格仍放在 price.sale。
            "price": {"sale": float(unit_price), "is_mock": True},
        })
    return grouped


def _timeline(row: dict) -> list[dict]:
    """把订单时间戳整理成前端时间线；只展示已经发生的节点。"""
    nodes = [("created", "提交订单", row.get("created_at"))]
    if row.get("paid_at"):
        nodes.append(("paid", "支付成功", row["paid_at"]))
    if row.get("shipped_at"):
        nodes.append(("shipped", "商品已发出", row["shipped_at"]))
    if row.get("completed_at"):
        nodes.append(("completed", "确认收货", row["completed_at"]))
    if row.get("cancelled_at"):
        nodes.append(("cancelled", "订单已取消", row["cancelled_at"]))
    if row.get("refunded_at"):
        nodes.append(("refunded", "退款完成", row["refunded_at"]))
    return [{"status": status, "title": title, "at": at}
            for status, title, at in nodes if at]


def _order_dict(row, items: list[dict]) -> dict:
    """把订单主表一行与明细组装成 API 结构。"""
    (order_id, order_no, user_id, status, total_amount, subtotal_amount,
     item_count, address, is_mock, created_at, paid_at, expire_at,
     payment_method, pay_channel, shipping_method, shipping_fee,
     discount_amount, coupon_code, coupon_amount, receiver, remark,
     logistics_no, carrier, shipped_at, completed_at, cancelled_at,
     refunded_at) = row
    payload = {
        "id": order_id,
        "order_no": order_no,
        "user_id": user_id,
        "status": status,
        "status_text": STATUS_TEXT.get(status, status),
        "total": float(total_amount),
        "total_amount": float(total_amount),
        "subtotal": float(subtotal_amount),
        "item_count": int(item_count),
        "address": address or {},
        "receiver": receiver or address or {},
        "items": items,
        "is_mock": bool(is_mock),
        "created_at": created_at.isoformat() if created_at else None,
        "paid_at": paid_at.isoformat() if paid_at else None,
        "expire_at": expire_at.isoformat() if expire_at else None,
        "payment_method": payment_method,
        "payment_method_text": PAYMENT_METHODS.get(payment_method or "", ""),
        "pay_channel": pay_channel,
        "shipping_method": shipping_method,
        "shipping_method_text": SHIPPING_METHODS.get(
            shipping_method or "standard", {}).get("name", "标准配送"),
        "shipping_fee": float(shipping_fee or 0),
        "discount_amount": float(discount_amount or 0),
        "coupon_code": coupon_code,
        "coupon_amount": float(coupon_amount or 0),
        "remark": remark or "",
        "logistics_no": logistics_no,
        "carrier": carrier,
        "shipped_at": shipped_at.isoformat() if shipped_at else None,
        "completed_at": completed_at.isoformat() if completed_at else None,
        "cancelled_at": cancelled_at.isoformat() if cancelled_at else None,
        "refunded_at": refunded_at.isoformat() if refunded_at else None,
    }
    payload["timeline"] = _timeline(payload)
    return payload


_ORDER_COLUMNS = (
    "id, order_no, user_id, status, total_amount, subtotal_amount, item_count, "
    "address, is_mock, created_at, paid_at, expire_at, payment_method, pay_channel, "
    "shipping_method, shipping_fee, discount_amount, coupon_code, coupon_amount, "
    "receiver, remark, logistics_no, carrier, shipped_at, completed_at, "
    "cancelled_at, refunded_at"
)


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


def list_orders(user_id: str, limit: int = 20, offset: int = 0,
                status: str | None = None) -> dict:
    """分页列出当前身份订单，最新在前；status 可选，用于订单中心分页签。"""
    expire_orders()
    limit = max(1, min(50, int(limit)))
    offset = max(0, int(offset))
    clauses = ["user_id=%s"]
    args: list = [user_id]
    if status and status in STATUS_TEXT:
        clauses.append("status=%s")
        args.append(status)
    where = " AND ".join(clauses)
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute(f"SELECT count(*) FROM shop_order WHERE {where}", args)
        total = cur.fetchone()[0]
        cur.execute(f"""
            SELECT {_ORDER_COLUMNS} FROM shop_order
             WHERE {where} ORDER BY created_at DESC, id DESC
             LIMIT %s OFFSET %s
        """, [*args, limit, offset])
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
    """按订单明细逐条释放预留，并把已核销的优惠券退回卡包。"""
    cur.execute("SELECT sku_id, quantity FROM shop_order_item WHERE order_id=%s",
                (order_id,))
    for sku_id, quantity in cur.fetchall():
        if sku_id is not None:
            _release(cur, sku_id, quantity)
    accounts.restore_coupon(cur, order_id)


def _restore_stock(cur, order_id: int) -> None:
    """退款时把已实扣的库存加回去；预留在支付时已经转实扣，不再处理 reserved。"""
    cur.execute("SELECT sku_id, quantity FROM shop_order_item WHERE order_id=%s",
                (order_id,))
    for sku_id, quantity in cur.fetchall():
        if sku_id is None:
            continue
        cur.execute("""
            UPDATE shop_inventory
               SET quantity = quantity + %s, updated_at = now()
             WHERE sku_id = %s
        """, (quantity, sku_id))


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


def _address_from_row(row) -> dict:
    """把地址表一行转成订单快照结构。"""
    (receiver, phone, province, city, district, detail, tag) = row
    return {
        "receiver": receiver, "phone": phone, "province": province, "city": city,
        "district": district, "detail": detail, "tag": tag,
        "full": f"{province}{city}{district}{detail}",
    }


def _resolve_address(cur, user_id: str, address: dict | None,
                     address_id: int | None) -> dict:
    """下单地址优先级：address_id > 请求体 address > 默认地址 > CRM 档案。"""
    if address_id is not None:
        cur.execute("""
            SELECT receiver, phone, province, city, district, detail, tag
              FROM shop_user_address WHERE id=%s AND user_id=%s
        """, (address_id, user_id))
        row = cur.fetchone()
        if row is None:
            raise LookupError("收货地址不存在")
        return _address_from_row(row)
    if address:
        snapshot = dict(address)
        if "full" not in snapshot:
            snapshot["full"] = "".join(str(snapshot.get(key, "")) for key in
                                       ("province", "city", "district", "detail"))
        return snapshot
    cur.execute("""
        SELECT receiver, phone, province, city, district, detail, tag
          FROM shop_user_address WHERE user_id=%s
         ORDER BY is_default DESC, id DESC LIMIT 1
    """, (user_id,))
    row = cur.fetchone()
    if row is not None:
        return _address_from_row(row)
    profile = identity.profile(user_id)
    if profile:
        raw = profile.get("address") or {}
        return {
            "receiver": profile.get("name", ""), "phone": profile.get("phone", ""),
            "province": raw.get("province", ""), "city": raw.get("city", ""),
            "district": raw.get("district", ""), "detail": raw.get("detail", ""),
            "tag": "家", "full": "".join(str(raw.get(key, "")) for key in
                                         ("province", "city", "district", "detail")),
        }
    return {}


def _logistics_event(cur, order_id: int, status: str, title: str,
                     detail: str = "", happened_at=None) -> None:
    """写一条物流轨迹；happened_at 为空时用数据库当前时间。"""
    if happened_at is None:
        cur.execute("""
            INSERT INTO shop_logistics_event (order_id, status, title, detail)
            VALUES (%s,%s,%s,%s)
        """, (order_id, status, title, detail))
    else:
        cur.execute("""
            INSERT INTO shop_logistics_event
                (order_id, happened_at, status, title, detail)
            VALUES (%s,%s,%s,%s,%s)
        """, (order_id, happened_at, status, title, detail))


def create_order(user_id: str, token: str | None, address: dict | None = None,
                 address_id: int | None = None, coupon_code: str | None = None,
                 payment_method: str = "wechat",
                 shipping_method: str = "standard",
                 remark: str = "") -> dict:
    """从购物车创建订单：预留库存、写订单快照、清空已结算条目。

    地址优先级：address_id > 请求体 address > 默认地址 > CRM 档案。
    只结算 ``selected=TRUE`` 的条目；优惠券在事务内重新校验，防止前端传旧值。
    同一 (身份, 令牌, 地址/优惠/配送哈希) 在 5 分钟内只出一单。
    """
    payment_method = payment_method if payment_method in PAYMENT_METHODS else "wechat"
    shipping_method = shipping_method if shipping_method in SHIPPING_METHODS else "standard"
    request_hash = _address_hash({
        "address": address or {}, "address_id": address_id or 0,
        "coupon": coupon_code or "", "payment": payment_method,
        "shipping": shipping_method,
    })

    # 幂等检查放在最前：连点第二下时购物车已经空了，但应返回同一笔订单。
    existing = _idempotent_hit(user_id, token or "", request_hash)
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
        address_snapshot = _resolve_address(cur, user_id, address, address_id)
        address_hash = _address_hash(address_snapshot)

        # 锁住购物车行：同一辆车的并发结算排队执行，第二笔会看到空车。
        cur.execute("SELECT id FROM shop_cart WHERE id=%s FOR UPDATE", (cart_id,))
        cur.execute("""
            SELECT ci.sku_id, ci.quantity, s.title, s.sale_price, s.sku_code,
                   s.category_id, COALESCE(pc.main_image, s.image_url),
                   p.model, pc.display_model
              FROM shop_cart_item ci
              JOIN shop_sku s ON s.id = ci.sku_id
              JOIN products p ON p.id = s.product_id
              LEFT JOIN shop_product_content pc ON pc.product_id = s.product_id
             WHERE ci.cart_id=%s AND ci.selected = TRUE
             ORDER BY ci.id
        """, (cart_id,))
        lines = cur.fetchall()
        if not lines:
            existing = _idempotent_hit(user_id, cart_token, request_hash)
            if existing is not None:
                found = get_order(user_id, existing)
                if found is not None:
                    return found
            raise CartEmptyError("请先选择要结算的商品")

        # 逐条预留；任何一条失败，上下文管理器整体回滚，前面的预留一起撤销。
        for sku_id, quantity, *_rest in lines:
            _reserve(cur, sku_id, quantity)

        subtotal = round(sum(float(line[3]) * line[1] for line in lines), 2)
        fee = shipping_fee(subtotal, shipping_method)
        category_ids = {line[5] for line in lines if line[5]}
        coupon = accounts.coupon_discount(user_id, coupon_code or "", subtotal,
                                          category_ids)
        discount = float(coupon.get("amount", 0)) if coupon.get("ok") else 0.0
        total = round(max(0.0, subtotal + fee - discount), 2)
        item_count = sum(int(line[1]) for line in lines)

        cur.execute("""
            INSERT INTO shop_order
                (order_no, user_id, status, total_amount, subtotal_amount,
                 item_count, address, receiver, is_mock, expire_at,
                 payment_method, shipping_method, shipping_fee, discount_amount,
                 coupon_code, coupon_amount, remark)
            VALUES (%s, %s, 'created', %s, %s, %s, %s::jsonb, %s::jsonb, TRUE,
                    now() + make_interval(secs => %s), %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
        """, (_order_no(), user_id, total, subtotal, item_count,
              json.dumps(address_snapshot, ensure_ascii=False),
              json.dumps(address_snapshot, ensure_ascii=False), ORDER_TTL_SECONDS,
              payment_method, shipping_method, fee, discount,
              coupon_code if coupon.get("ok") else None,
              discount if coupon.get("ok") else 0, (remark or "")[:200]))
        order_id = cur.fetchone()[0]

        for sku_id, quantity, title, price, sku_code, _category, image_url, model, display_model in lines:
            cur.execute("""
                INSERT INTO shop_order_item
                    (order_id, sku_id, title, unit_price, quantity, image_url,
                     sku_code, specs)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb)
            """, (order_id, sku_id, title, price, quantity, image_url, sku_code,
                  json.dumps({"display_model": display_model or model},
                             ensure_ascii=False)))

        cur.execute("DELETE FROM shop_cart_item WHERE cart_id=%s AND selected = TRUE",
                    (cart_id,))
        cur.execute("UPDATE shop_cart SET updated_at = now() WHERE id=%s", (cart_id,))

        if coupon.get("ok"):
            accounts.mark_coupon_used(cur, user_id, coupon_code or "", order_id)
        _logistics_event(cur, order_id, "created", "订单已提交",
                         "等待买家完成支付")

    _remember_idempotent(user_id, cart_token, request_hash, order_id)
    return get_order(user_id, order_id)


def pay_order(user_id: str, order_id: int, method: str | None = None,
              channel: str | None = None) -> dict:
    """支付：created → paid，预留转实扣，并写入支付方式与首条物流轨迹。

    已支付订单幂等返回；其他状态返回 409。
    """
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
        if status in {"paid", "shipped", "completed"}:
            return get_order(user_id, order_id)
        if status != "created":
            raise OrderStateError(f"订单当前状态为「{STATUS_TEXT.get(status, status)}」，不能支付")
        if expire_at is not None and expire_at <= datetime.now(timezone.utc):
            _release_order(cur, order_id)
            cur.execute("UPDATE shop_order SET status='expired', cancelled_at=now() "
                        "WHERE id=%s", (order_id,))
            raise OrderStateError("订单已超时，请重新下单")

        method = method if method in PAYMENT_METHODS else "wechat"
        cur.execute("SELECT sku_id, quantity FROM shop_order_item WHERE order_id=%s",
                    (order_id,))
        for sku_id, quantity in cur.fetchall():
            if sku_id is not None:
                _consume(cur, sku_id, quantity)
        cur.execute("""
            UPDATE shop_order
               SET status='paid', paid_at=now(), payment_method=%s,
                   pay_channel=COALESCE(%s, payment_method)
             WHERE id=%s
        """, (method, channel, order_id))
        _logistics_event(cur, order_id, "paid", "支付成功",
                         f"已通过{PAYMENT_METHODS[method]}完成支付，仓库准备中")
    return get_order(user_id, order_id)


def cancel_order(user_id: str, order_id: int) -> dict:
    """用户取消：created → cancelled，释放预留并退回优惠券。"""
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
            raise OrderStateError("已支付订单请申请退款")

        _release_order(cur, order_id)
        cur.execute("""
            UPDATE shop_order SET status='cancelled', cancelled_at=now() WHERE id=%s
        """, (order_id,))
        _logistics_event(cur, order_id, "cancelled", "订单已取消", "买家取消了订单")
    return get_order(user_id, order_id)


def ship_order(user_id: str, order_id: int) -> dict:
    """发货：paid → shipped，生成承运商与物流单号，写入两条轨迹。

    真实环境由仓库系统调用；演示环境由订单页「提醒发货」触发，
    让用户能完整走到确认收货。
    """
    expire_orders()
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT status FROM shop_order WHERE id=%s AND user_id=%s FOR UPDATE
        """, (order_id, user_id))
        row = cur.fetchone()
        if row is None:
            raise LookupError("订单不存在")
        status = row[0]
        if status in {"shipped", "completed"}:
            return get_order(user_id, order_id)
        if status != "paid":
            raise OrderStateError("只有待发货订单可以发货")
        carrier = "星澜速运"
        logistics_no = f"XL{datetime.now(timezone.utc):%y%m%d}{secrets.randbelow(10**8):08d}"
        cur.execute("""
            UPDATE shop_order
               SET status='shipped', shipped_at=now(), carrier=%s, logistics_no=%s
             WHERE id=%s
        """, (carrier, logistics_no, order_id))
        _logistics_event(cur, order_id, "picked_up", "商品已出库",
                         f"{carrier} 已揽收，单号 {logistics_no}")
        _logistics_event(cur, order_id, "in_transit", "运输中",
                         "包裹已到达区域分拨中心，预计 1–2 天送达")
    return get_order(user_id, order_id)


def confirm_order(user_id: str, order_id: int) -> dict:
    """确认收货：shipped → completed，写入签收轨迹。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT status FROM shop_order WHERE id=%s AND user_id=%s FOR UPDATE
        """, (order_id, user_id))
        row = cur.fetchone()
        if row is None:
            raise LookupError("订单不存在")
        status = row[0]
        if status == "completed":
            return get_order(user_id, order_id)
        if status != "shipped":
            raise OrderStateError("只有待收货订单可以确认收货")
        cur.execute("""
            UPDATE shop_order SET status='completed', completed_at=now() WHERE id=%s
        """, (order_id,))
        _logistics_event(cur, order_id, "delivered", "已签收",
                         "包裹已送达，感谢您选择星澜")
    return get_order(user_id, order_id)


def refund_order(user_id: str, order_id: int, reason: str = "") -> dict:
    """退款：paid / shipped → refunded，库存回补、优惠券退回。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT status, total_amount FROM shop_order
             WHERE id=%s AND user_id=%s FOR UPDATE
        """, (order_id, user_id))
        row = cur.fetchone()
        if row is None:
            raise LookupError("订单不存在")
        status, total_amount = row
        if status == "refunded":
            return get_order(user_id, order_id)
        if status not in {"paid", "shipped"}:
            raise OrderStateError("当前状态不支持退款")
        _restore_stock(cur, order_id)
        accounts.restore_coupon(cur, order_id)
        cur.execute("""
            UPDATE shop_order
               SET status='refunded', refunded_at=now(),
                   cancelled_at=COALESCE(cancelled_at, now())
             WHERE id=%s
        """, (order_id,))
        cur.execute("""
            INSERT INTO shop_refund (order_id, user_id, amount, reason, status,
                                     finished_at)
            VALUES (%s,%s,%s,%s,'completed',now())
        """, (order_id, user_id, total_amount, (reason or "")[:200]))
        _logistics_event(cur, order_id, "refunded", "退款完成",
                         "退款已原路退回，预计 1–3 个工作日到账")
    return get_order(user_id, order_id)


def order_logistics(user_id: str, order_id: int) -> dict | None:
    """读取订单物流轨迹；订单不存在或不属于该用户返回 None。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT carrier, logistics_no, status FROM shop_order
             WHERE id=%s AND user_id=%s
        """, (order_id, user_id))
        order = cur.fetchone()
        if order is None:
            return None
        cur.execute("""
            SELECT happened_at, status, title, detail
              FROM shop_logistics_event WHERE order_id=%s
             ORDER BY happened_at, id
        """, (order_id,))
        events = [{
            "at": at.isoformat() if at else None,
            "status": status, "title": title, "detail": detail,
        } for at, status, title, detail in cur.fetchall()]
    return {"order_id": order_id, "carrier": order[0], "logistics_no": order[1],
            "status": order[2], "events": events}
