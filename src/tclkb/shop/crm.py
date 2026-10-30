"""mock CRM：演示档案的已购设备（P6 售后使用）。

只覆盖演示需要的最小集：
    · demo-user 名下 1 台电视；
    · demo-vip 名下 1 台冰箱 + 1 台洗衣机；
    · demo-guest 没有档案，也没有设备。

数据全部 is_mock=true，序列号、购买日期、保修截止都是固定规则生成，
重复执行不会产生重复行，也不会覆盖已有行。真实 CRM 接入后，
这里只需换成外部查询，售后流程不依赖具体存储。
"""

from __future__ import annotations

from datetime import date

from ..storage import pg

# 演示设备的固定配置：user_id → [(品类, 购买日期, 保修截止日期)]。
# 日期写死而不是「今天减 N 天」，保证任何时间跑测试结果都一样。
DEMO_DEVICES: dict[str, list[tuple[str, date, date]]] = {
    "demo-user": [("tv", date(2025, 3, 15), date(2028, 3, 15))],
    "demo-vip": [
        ("refrigerator", date(2024, 11, 5), date(2027, 11, 5)),
        ("washer", date(2025, 6, 18), date(2028, 6, 18)),
    ],
}


def _serial_no(product_id: int, index: int) -> str:
    """演示序列号：SN + 商品 id + 序号，稳定可复现，不做随机。"""
    return f"SN{product_id:06d}{index:02d}"


def ensure_devices() -> dict:
    """幂等写入演示设备：按 (profile_id, serial_no) 判重，只补缺失的行。

    返回 {inserted, skipped}，便于启动日志与测试断言。
    """
    inserted = skipped = 0
    with pg.connect() as conn, conn.cursor() as cur:
        for user_id, devices in DEMO_DEVICES.items():
            cur.execute("SELECT id FROM crm_profile WHERE user_id=%s", (user_id,))
            profile_row = cur.fetchone()
            if profile_row is None:
                # 档案还没写入（启动顺序异常）：跳过，下次启动再补。
                skipped += len(devices)
                continue
            profile_id = profile_row[0]
            for index, (category_id, purchased_at, warranty_end) in enumerate(devices, 1):
                cur.execute("""
                    SELECT id, model FROM products
                     WHERE category_id=%s ORDER BY id LIMIT 1
                """, (category_id,))
                product_row = cur.fetchone()
                if product_row is None:
                    skipped += 1
                    continue
                product_id, model = product_row
                serial = _serial_no(product_id, index)
                cur.execute("""
                    SELECT 1 FROM crm_device
                     WHERE profile_id=%s AND serial_no=%s
                """, (profile_id, serial))
                if cur.fetchone() is not None:
                    skipped += 1
                    continue
                cur.execute("""
                    INSERT INTO crm_device
                        (profile_id, product_id, model, serial_no,
                         purchased_at, warranty_end, is_mock)
                    VALUES (%s, %s, %s, %s, %s, %s, TRUE)
                """, (profile_id, product_id, model, serial,
                      purchased_at, warranty_end))
                inserted += 1
    return {"inserted": inserted, "skipped": skipped}


def devices(user_id: str) -> list[dict]:
    """读取某个身份名下的设备；游客返回空列表，不报错。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT d.id, d.product_id, d.model, d.serial_no,
                   d.purchased_at, d.warranty_end, p.category_id
              FROM crm_device d
              JOIN crm_profile pr ON pr.id = d.profile_id
              JOIN products p ON p.id = d.product_id
             WHERE pr.user_id=%s
             ORDER BY d.id
        """, (user_id,))
        rows = cur.fetchall()
    return [{
        "device_id": row[0],
        "product_id": row[1],
        "model": row[2],
        "serial_no": row[3],
        "purchased_at": row[4].isoformat() if row[4] else None,
        "warranty_end": row[5].isoformat() if row[5] else None,
        "category_id": row[6],
    } for row in rows]
