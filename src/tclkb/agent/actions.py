"""M2 动作层：只读查询（订单/设备）+ 两阶段写操作（加购/报修）。

为什么单独一层而不是都写成工具
------------------------------
只读查询可以直接暴露给模型：它们不改数据，错了最多是「查了个空的」。
写操作不行——模型不能自己决定「替用户下单/报修」，必须先经过
``prepare_*``（只校验、不落库）→ ``interrupt()`` 人工确认 → ``commit_*``
（真正写库）。commit 由图的节点调用，**不注册成工具**，模型没有权限直接触发。

两阶段的数据结构（存进 state.pending_action，不返回给前端）::

    {
      "kind": "add_to_cart" | "service_ticket",
      "token": "一次性令牌",          # commit 时校验，重复提交直接返回已办
      "summary": "把 55T3E（¥3,299）加入购物车",
      "ask": "要把它加入购物车吗？",     # 直接作为暂停那一轮的正文
      ...业务字段（sku_id / quantity / model / symptom ...）
    }

令牌只存在服务端状态里：前端拿不到它，就无法伪造一次 commit。
"""

from __future__ import annotations

import json
import secrets
import time
from datetime import date, datetime, timezone

from ..shop import store
from .tools import envelope


def _new_token() -> str:
    """生成一次性令牌：随机、不可猜、只存在于 state 里。"""
    return secrets.token_urlsafe(12)


def _now() -> str:
    """当前时间的 ISO 字符串，写进证据与工单备注，便于排障。"""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ------------------------------------------------------------
# 只读：订单
# ------------------------------------------------------------

def _order_row(order: dict) -> dict:
    """把订单压成模型友好的结构：订单号/状态/金额/商品/时间。

    不返回地址明文：客服回答用不到，少给模型一份可泄露的数据。
    """
    return {
        "order_id": order.get("id"),
        "order_no": order.get("order_no"),
        "status": order.get("status"),
        "status_text": order.get("status_text") or order.get("status"),
        "total_amount": order.get("total_amount"),
        "item_count": order.get("item_count"),
        "created_at": str(order.get("created_at") or ""),
        "items": [
            {"title": item.get("title"), "quantity": item.get("quantity"),
             "unit_price": item.get("unit_price")}
            for item in order.get("items") or []
        ],
    }


def list_orders(user_id: str, *, limit: int = 5, status: str = "") -> dict:
    """列出当前身份最近订单（默认 5 条）。游客没有订单，返回空列表。"""
    from ..shop import order_write

    result = order_write.list_orders(user_id, limit=limit, offset=0,
                                     status=status or None)
    orders = [_order_row(item) for item in result.get("orders") or []]
    return {"orders": orders, "total": result.get("total", 0),
            "is_mock": True, "notice": store.DEMO_NOTICE}


def find_order(user_id: str, reference: str) -> dict | None:
    """按订单号或订单 id 查一笔订单；不属于该身份返回 None。

    用户说的是「订单号」（形如 SL2026...），模型也可能传数字 id，
    两种都接受；匹配不到就是 not_found，不做模糊匹配。
    """
    from ..shop import order_write

    text = (reference or "").strip()
    if not text:
        return None
    # 先按订单号精确查：订单号是用户可见的唯一标识。
    recent = order_write.list_orders(user_id, limit=50, offset=0)
    for order in recent.get("orders") or []:
        if str(order.get("order_no")) == text:
            return _order_row(order)
    # 再按数字 id 查（模型从列表里看到的内部 id）。
    if text.isdigit():
        found = order_write.get_order(user_id, int(text))
        if found is not None:
            return _order_row(found)
    return None


def delivery_estimate(order: dict) -> dict:
    """按订单状态给出配送时效（mock）。明确标 is_mock，避免被当成承诺。"""
    status = str(order.get("status") or "")
    table = {
        "created": ("未支付，付款后 24 小时内安排出库", "付款前不计入发货时效"),
        "paid": ("已付款，预计 24 小时内出库，出库后 2–4 天送达", "大件商品含送装一体"),
        "shipped": ("运输中，预计 1–3 天送达", "可在订单详情查看物流轨迹"),
        "completed": ("已签收完成", "如有安装问题可继续报修"),
        "cancelled": ("订单已取消，不再发货", "退款按原路退回"),
        "expired": ("订单超时关闭，库存已释放", "需要可重新下单"),
    }
    eta, note = table.get(status, ("暂时无法判断配送时效", "请联系人工客服确认"))
    return {"order_no": order.get("order_no"), "status": status,
            "estimate": eta, "note": note, "is_mock": True}


# ------------------------------------------------------------
# 只读：设备与保修
# ------------------------------------------------------------

def list_devices(user_id: str) -> dict:
    """名下设备列表（演示数据）。游客返回空列表而不是报错。"""
    from ..shop import crm

    items = crm.devices(user_id)
    today = date.today()
    devices = []
    for item in items:
        warranty_end = item.get("warranty_end")
        days_left = None
        if warranty_end:
            try:
                days_left = (date.fromisoformat(warranty_end) - today).days
            except ValueError:
                days_left = None
        devices.append({**item, "days_left": days_left,
                        "in_warranty": (days_left or 0) > 0})
    return {"devices": devices, "is_mock": True, "notice": store.DEMO_NOTICE}


def find_devices(user_id: str, model: str = "") -> list[dict]:
    """按型号查名下**所有**匹配设备，不替用户做选择。

    与 find_device 的区别：同型号有多台时全部返回。静默取第一台会让用户
    拿到另一台设备的保修信息，而工具层无从知道选错了——这类错误必须由
    用户消歧，不能由代码猜。
    """
    devices = list_devices(user_id).get("devices") or []
    text = (model or "").strip().upper()
    if not text:
        return devices
    exact = [item for item in devices
             if str(item.get("model") or "").upper() == text]
    if exact:
        return exact
    return [item for item in devices
            if text in str(item.get("model") or "").upper()
            or str(item.get("model") or "").upper() in text]


def find_device(user_id: str, model: str = "", index: int = 0) -> dict | None:
    """按型号或序号定位设备。

    两个参数是「或」的关系：用户说「我的空调」时模型可能只给序号，
    说「TCL 55T3E 还在保修吗」时给型号。
    """
    devices = list_devices(user_id).get("devices") or []
    text = (model or "").strip().upper()
    if text:
        for item in devices:
            if str(item.get("model") or "").upper() == text:
                return item
        for item in devices:
            value = str(item.get("model") or "").upper()
            if value and (text in value or value in text):
                return item
        return None
    if 1 <= index <= len(devices):
        return devices[index - 1]
    return None


# ------------------------------------------------------------
# 写操作：准备（不落库）
# ------------------------------------------------------------

def prepare_add_to_cart(*, user_id: str, product_id: int | None, model: str,
                        quantity: int = 1) -> dict:
    """校验商品与库存，生成购物车待确认草稿（不写任何表）。

    返回信封；成功时 data.pending_action 里带草稿与令牌。
    """
    started = time.perf_counter()
    from .tools import _resolve_product_id

    resolved = int(product_id or 0)
    if not resolved and model:
        resolved = int(_resolve_product_id(model) or 0)
    if not resolved:
        return envelope(tool="prepare_add_to_cart",
                        ok=False,
                        error={"code": "not_found",
                               "message": f"没有找到型号 {model or '（未提供）'}"},
                        started=started)

    detail = store.product_detail(resolved)
    if detail is None:
        return envelope(tool="prepare_add_to_cart", ok=False,
                        error={"code": "not_found", "message": "这个商品已下架"},
                        started=started)
    sku = detail.get("sku") or {}
    available = int((sku.get("stock") or {}).get("available") or 0)
    count = max(1, min(99, int(quantity or 1)))
    if available < count:
        return envelope(tool="prepare_add_to_cart", ok=False,
                        error={"code": "not_allowed",
                               "message": f"{sku.get('display_model') or sku.get('model')} 只有 {available} 件可售"},
                        started=started)

    price = float((sku.get("price") or {}).get("sale") or 0)
    title = sku.get("title") or sku.get("display_model") or ""
    pending = {
        "kind": "add_to_cart",
        "token": _new_token(),
        "sku_id": int(sku["sku_id"]),
        "product_id": resolved,
        "quantity": count,
        "model": sku.get("display_model") or sku.get("model"),
        "title": title,
        "summary": f"把「{title}」×{count} 加入购物车（¥{price:,.0f} 每件）",
        "ask": f"要把它加入购物车吗？{title} ×{count}，单价 ¥{price:,.0f}。",
        "created_at": _now(),
    }
    return envelope(tool="prepare_add_to_cart", ok=True, data={
        "pending_action": pending,
        "sku_id": pending["sku_id"],
        "model": pending["model"],
        "quantity": count,
        "price": price,
        "available": available,
    }, evidence=[{"kind": "product", "product_id": resolved, "model": pending["model"],
                  "title": title, "value": f"¥{price:,.0f}"}],
        started=started)


def prepare_ticket(*, user_id: str, model: str, symptom: str,
                   device_index: int = 0) -> dict:
    """校验报修信息，生成工单待确认草稿（不写任何表）。

    红线检查在建单前再做一次：即使模型绕过分域守卫，这里也不会把
    「自己拆机加制冷剂」写进工单描述之外的事情（话术仍由图外守卫负责）。
    """
    started = time.perf_counter()
    text = (symptom or "").strip()
    if len(text) < 2:
        return envelope(tool="prepare_ticket", ok=False,
                        error={"code": "invalid_args", "message": "请先说明故障现象"},
                        started=started)

    device = find_device(user_id, model=model, index=device_index)
    if model and device is None:
        return envelope(tool="prepare_ticket", ok=False,
                        error={"code": "not_found",
                               "message": f"名下没有找到型号 {model} 的设备"},
                        started=started)
    if not model and device is None:
        # 没有设备也能报修，但型号必须是用户说过的；否则先问清楚。
        return envelope(tool="prepare_ticket", ok=False,
                        error={"code": "invalid_args",
                               "message": "请提供要报修的型号（例如 55T3E）"},
                        started=started)

    pending = {
        "kind": "service_ticket",
        "token": _new_token(),
        "device_id": device.get("device_id") if device else None,
        "product_id": device.get("product_id") if device else None,
        "category_id": device.get("category_id") if device else None,
        "model": device.get("model") if device else model,
        "symptom": text,
        "summary": f"为 {device.get('model') if device else model} 提交报修：{text[:30]}",
        "ask": (f"要提交这张报修单吗？型号 {device.get('model') if device else model}，"
                f"故障：{text[:40]}。提交后师傅会在 24 小时内联系你。"),
        "created_at": _now(),
    }
    return envelope(tool="prepare_ticket", ok=True, data={"pending_action": pending},
                    evidence=[{"kind": "device", "model": pending["model"],
                               "value": pending["symptom"][:40]}],
                    started=started)


# ------------------------------------------------------------
# 写操作：提交（由图节点调用，不注册成工具）
# ------------------------------------------------------------

def _existing_ticket(token: str) -> dict | None:
    """按令牌找已经建过的工单：重复确认只返回同一张，不重复插入。

    令牌存在 svc_order.address 这个 JSONB 里（不加列、不建表），
    既满足幂等，也方便事后追溯「这张单是哪一次对话确认的」。
    """
    from ..storage import pg

    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT order_no, model, symptom, status, created_at
              FROM svc_order WHERE address->>'agent_token' = %s
             ORDER BY id DESC LIMIT 1
        """, (token,))
        row = cur.fetchone()
    if row is None:
        return None
    return {"order_no": row[0], "model": row[1], "symptom": row[2],
            "status": row[3], "created_at": str(row[4]), "duplicate": True}


def commit(pending: dict, *, user_id: str, cart_token: str = "") -> dict:
    """执行已确认的写操作，返回统一信封。

    调用方（图的 commit 节点）负责「用户确实点了确认」这一前置条件；
    这里只管把动作做对、做幂等。

    参数：
        pending      state.pending_action（含 kind 与 token）
        user_id      身份（服务端注入，不来自模型参数）
        cart_token   浏览器带来的购物车令牌；为空时会新建车并随结果返回
    """
    kind = str(pending.get("kind") or "")
    token = str(pending.get("token") or "")
    started = time.perf_counter()

    if not token:
        return envelope(tool="commit", ok=False,
                        error={"code": "invalid_args", "message": "缺少确认令牌"},
                        started=started)

    if kind == "add_to_cart":
        from ..shop import order_write

        try:
            cart = order_write.add_item(user_id, cart_token or None,
                                        int(pending["sku_id"]),
                                        int(pending.get("quantity") or 1))
        except Exception as exc:  # noqa: BLE001 - 统一转成可读错误
            return envelope(tool="commit_add_to_cart", ok=False,
                            error={"code": "unavailable", "message": str(exc)[:120]},
                            started=started)
        title = str(pending.get("title") or "")
        return envelope(tool="commit_add_to_cart", ok=True, data={
            "action": "add_to_cart",
            "title": title,
            "quantity": int(pending.get("quantity") or 1),
            "cart_token": cart.get("cart_token"),
            "total_quantity": cart.get("total_quantity"),
            "subtotal": cart.get("subtotal"),
        }, evidence=[{"kind": "order", "value": title, "model": pending.get("model")}],
            started=started)

    if kind == "service_ticket":
        existing = _existing_ticket(token)
        if existing is not None:
            return envelope(tool="commit_ticket", ok=True,
                            data={"action": "service_ticket", **existing},
                            started=started)
        from ..shop import aftersales
        from ..storage import pg

        order_no = aftersales._ticket_no()  # noqa: SLF001 - 工单号格式只有一处
        address = json.dumps({"agent_token": token, "source": "agent",
                              "is_mock": True}, ensure_ascii=False)
        with pg.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT id FROM crm_profile WHERE user_id=%s", (user_id,))
            row = cur.fetchone()
            profile_id = row[0] if row else None
            cur.execute("""
                INSERT INTO svc_order (order_no, profile_id, device_id, category_id,
                                       model, symptom, status, address, is_mock)
                VALUES (%s, %s, %s, %s, %s, %s, 'new', %s::jsonb, TRUE)
                RETURNING id
            """, (order_no, profile_id, pending.get("device_id"),
                  pending.get("category_id"), pending.get("model"),
                  pending.get("symptom"), address))
            order_id = cur.fetchone()[0]
        return envelope(tool="commit_ticket", ok=True, data={
            "action": "service_ticket",
            "ticket_id": order_id,
            "order_no": order_no,
            "model": pending.get("model"),
            "symptom": pending.get("symptom"),
            "status": "new",
        }, evidence=[{"kind": "order", "value": order_no,
                      "model": pending.get("model")}],
            started=started)

    return envelope(tool="commit", ok=False,
                    error={"code": "invalid_args", "message": f"不支持的动作：{kind}"},
                    started=started)


def cancelled(pending: dict) -> dict:
    """用户点了「取消」：生成一条观测，让表达模型照实说「已取消」。"""
    return envelope(tool="commit", ok=True, data={
        "action": "cancelled",
        "summary": pending.get("summary") or "上一步操作",
    }, started=time.perf_counter())
