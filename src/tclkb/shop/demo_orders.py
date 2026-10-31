"""mock 演示订单：给演示身份补历史订单。

为什么需要它：
    ``crm.ensure_devices`` 给演示身份写了已购设备，但订单表里没有对应记录。
    导购助手问「我的订单到哪了」时，演示身份永远得到「查不到」——不是代码
    有问题，而是数据断层。这里按设备档案补几笔 is_mock 订单，让订单/物流
    这条演示路径能走完。

数据原则：
    · 只增不删：按固定订单号判重（``shop_order.order_no`` 上有唯一索引），
      重复执行不产生新行，也不改已有行；
    · 不碰库存：历史订单只是展示数据，不代表真实销售，不预留、不实扣；
    · 商品信息取库内真实 SKU（标题、价格、图片），不硬编码文案，
      SKU 改价后订单快照仍保留下单时的价格；
    · 时间写死（UTC），任何一天跑结果都一样，测试可以断言具体状态。

跑法（一般不用手动跑，服务启动时会自动补齐）：
    PYTHONPATH=src python3 -m tclkb.shop.demo_orders
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from ..storage import pg
from . import order_write

# 承运商名称：与 order_write.ship_order 写入轨迹时用的一致。
CARRIER = "星澜速运"

# 演示订单配置。每条对应一笔「已经发生」的订单：
#   user_id   演示身份（与 crm_device 的档案一致）
#   model     商品型号；用它在库里找 SKU，找不到就跳过这一条
#   order_no  固定订单号（幂等键），SO + 日期 + 序号，符合订单号样式
#   status    completed（已签收）或 shipped（已发货，用来演示「物流到哪了」）
#   created   下单时间（UTC；注释里写北京时间，方便对照设备购买日期）
DEMO_ORDERS: tuple[dict, ...] = (
    {   # demo-user 的电视：与设备档案 55T7E 的购买日期 2025-03-15 对齐
        "user_id": "demo-user", "model": "55T7E",
        "order_no": "SO2025031500000001", "status": "completed",
        "created": datetime(2025, 3, 15, 2, 0, tzinfo=timezone.utc),  # 10:00
    },
    {   # demo-user 的在途订单：服务时间 2026-10-28 下单，10-29 发出
        "user_id": "demo-user", "model": "BCD-188WF2",
        "order_no": "SO2026102800000002", "status": "shipped",
        "created": datetime(2026, 10, 28, 12, 0, tzinfo=timezone.utc),  # 20:00
    },
    {   # demo-vip 的冰箱：与设备档案 2024-11-05 对齐
        "user_id": "demo-vip", "model": "BCD-188WF2",
        "order_no": "SO2024110500000003", "status": "completed",
        "created": datetime(2024, 11, 5, 6, 0, tzinfo=timezone.utc),  # 14:00
    },
    {   # demo-vip 的洗衣机：与设备档案 2025-06-18 对齐
        "user_id": "demo-vip", "model": "XQG90-T700BH",
        "order_no": "SO2025061800000004", "status": "completed",
        "created": datetime(2025, 6, 18, 3, 0, tzinfo=timezone.utc),  # 11:00
    },
)


def _address_of(cur, user_id: str) -> dict:
    """取该身份的收货地址快照（订单里冻结的那一份）。

    优先用购物流程的默认地址（shop_user_address，字段最全）；
    没有时退回 CRM 档案（crm_profile），保证演示身份总能出一张订单。
    都取不到返回空字典，由调用方跳过这条。
    """
    cur.execute("""
        SELECT receiver, phone, province, city, district, detail, tag
          FROM shop_user_address
         WHERE user_id = %s
         ORDER BY is_default DESC, id
         LIMIT 1
    """, (user_id,))
    row = cur.fetchone()
    if row is not None:
        receiver, phone, province, city, district, detail, tag = row
    else:
        cur.execute("SELECT name, phone, address FROM crm_profile WHERE user_id=%s",
                    (user_id,))
        profile = cur.fetchone()
        if profile is None:
            return {}
        name, phone, extra = profile
        extra = extra or {}
        receiver, tag = name, extra.get("tag") or "家"
        province = extra.get("province") or extra.get("city") or ""
        city = extra.get("city") or ""
        district = extra.get("district") or ""
        detail = extra.get("detail") or ""
    return {
        "tag": tag or "家", "receiver": receiver, "phone": phone or "",
        "province": province or "", "city": city or "",
        "district": district or "", "detail": detail or "",
        # full 与下单流程拼法一致：省市区 + 详细地址（省市可能重复，前端只展示不解析）
        "full": f"{province or ''}{city or ''}{district or ''}{detail or ''}",
    }


def _sku_of(cur, model: str) -> dict | None:
    """按型号找在售 SKU；同型号多个 SKU 时取 id 最小的一个（稳定可复现）。"""
    cur.execute("""
        SELECT s.id, s.sku_code, s.title, s.sale_price, s.image_url,
               COALESCE(pc.display_model, p.model)
          FROM shop_sku s
          JOIN products p ON p.id = s.product_id
          LEFT JOIN shop_product_content pc ON pc.product_id = s.product_id
         WHERE p.model = %s
         ORDER BY s.id
         LIMIT 1
    """, (model,))
    row = cur.fetchone()
    if row is None:
        return None
    return {"sku_id": row[0], "sku_code": row[1], "title": row[2],
            "price": float(row[3]), "image_url": row[4], "display_model": row[5]}


def _timeline(created: datetime, status: str) -> dict:
    """按状态推导各节点时间：支付 +2 分钟、出库次日 09:30、签收第三天 15:00。

    时间全部从 created 推导而不是取 now()：演示数据要稳定，
    同一份订单每次读出来的时间线必须一样。
    """
    paid = created + timedelta(minutes=2)
    shipped = created + timedelta(days=1, hours=13, minutes=30)
    nodes = {"created": created, "paid": paid}
    if status in {"shipped", "completed"}:
        nodes["shipped"] = shipped
    if status == "completed":
        nodes["completed"] = created + timedelta(days=3, hours=19)
    return nodes


def _logistics(cur, order_id: int, nodes: dict, logistics_no: str) -> None:
    """写入物流轨迹；文案与 order_write 的支付/发货/签收保持一致。"""
    events = [("created", "订单已提交", "等待买家完成支付")]
    if "paid" in nodes:
        events.append(("paid", "支付成功", "已通过微信支付完成支付，仓库准备中"))
    if "shipped" in nodes:
        events.append(("picked_up", "商品已出库",
                       f"{CARRIER} 已揽收，单号 {logistics_no}"))
        events.append(("in_transit", "运输中",
                       "包裹已到达区域分拨中心，预计 1–2 天送达"))
    if "completed" in nodes:
        events.append(("delivered", "已签收", "包裹已送达，感谢您选择星澜"))
    for status, title, detail in events:
        cur.execute("""
            INSERT INTO shop_logistics_event (order_id, happened_at, status, title, detail)
            VALUES (%s, %s, %s, %s, %s)
        """, (order_id, nodes.get(status) or nodes["created"], status, title, detail))


def _insert_one(cur, spec: dict) -> str:
    """插入一条演示订单；返回 inserted / skipped / missing 三种结果之一。"""
    cur.execute("SELECT 1 FROM shop_order WHERE order_no=%s", (spec["order_no"],))
    if cur.fetchone() is not None:
        return "skipped"
    sku = _sku_of(cur, spec["model"])
    address = _address_of(cur, spec["user_id"])
    if sku is None or not address:
        return "missing"

    created = spec["created"]
    quantity = 1
    subtotal = round(sku["price"] * quantity, 2)
    shipping = order_write.shipping_fee(subtotal, "standard")
    total = round(subtotal + shipping, 2)
    nodes = _timeline(created, spec["status"])
    # 物流单号：XL + 下单日期 + 订单号尾 6 位，稳定且不会和真实发货撞号。
    order_tail = spec["order_no"][-6:]
    logistics_no = f"XL{created:%y%m%d}{order_tail}"

    cur.execute("""
        INSERT INTO shop_order
            (order_no, user_id, status, total_amount, subtotal_amount, item_count,
             address, receiver, is_mock, created_at, paid_at, expire_at,
             payment_method, pay_channel, shipping_method, shipping_fee,
             discount_amount, coupon_amount, remark, logistics_no, carrier,
             shipped_at, completed_at)
        VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,TRUE,%s,%s,%s,
                'wechat','wechat','standard',%s,0,0,%s,%s,%s,%s,%s)
        ON CONFLICT (order_no) DO NOTHING
        RETURNING id
    """, (spec["order_no"], spec["user_id"], spec["status"], total, subtotal,
          quantity, _json(address), _json(address), created, nodes["paid"],
          created + timedelta(minutes=30), shipping,
          "演示历史订单（mock）", logistics_no, CARRIER,
          nodes.get("shipped"), nodes.get("completed")))
    row = cur.fetchone()
    if row is None:  # 并发下被别的进程抢先插入：当作已存在
        return "skipped"
    order_id = row[0]

    cur.execute("""
        INSERT INTO shop_order_item
            (order_id, sku_id, title, unit_price, quantity, image_url, sku_code, specs)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb)
    """, (order_id, sku["sku_id"], sku["title"], sku["price"], quantity,
          sku["image_url"], sku["sku_code"],
          _json({"display_model": sku["display_model"]})))
    _logistics(cur, order_id, nodes, logistics_no)
    return "inserted"


def _json(value: dict) -> str:
    """把 dict 序列化成 jsonb 入参文本（psycopg 不会自动转 dict）。"""
    import json

    return json.dumps(value, ensure_ascii=False)


def ensure_orders() -> dict:
    """幂等补齐演示订单：返回 {inserted, skipped, missing}。

    每条订单单独一个事务：某一条数据不全（缺 SKU / 缺地址）只跳过它，
    不影响其它订单写入，也不会留下半张订单。
    """
    counts = {"inserted": 0, "skipped": 0, "missing": 0}
    for spec in DEMO_ORDERS:
        with pg.connect() as conn, conn.cursor() as cur:
            counts[_insert_one(cur, spec)] += 1
    return counts


def main() -> int:
    """命令行入口：手动补齐演示订单并打印统计。"""
    pg.load_env()
    counts = ensure_orders()
    print(f"演示订单：新增 {counts['inserted']} / 已存在 {counts['skipped']} "
          f"/ 数据不全 {counts['missing']}")
    return 0 if counts["missing"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
