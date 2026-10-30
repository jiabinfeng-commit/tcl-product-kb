"""商业数据种子（P1）。

原则
----
1. **真实优先，缺口才 mock**：价格先由 ``scripts/shop_mine_prices.py``
   从 268 个已抓取官网产品页挖掘；挖不到（JSON-LD price 为空）才由本模块
   按固定规则生成，且整行带 ``is_mock=true``。
2. **可复现**：所有 mock 值只由 ``sha256(规则名 + sku_code)`` 推导，
   不依赖时间、随机种子或数据库自增顺序；重跑得到同一组值。
3. **不覆盖真实数据**：UPSERT 只更新 ``is_mock=true`` 的行；
   将来接入真实价格/库存时，不会被种子重新覆盖。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal

from ..storage import pg
from .models import InventoryRecord, Promotion, Sku, Store

# 演示价格区间（元）。仅用于 mock；区间刻意覆盖各品类主流价位。
PRICE_BANDS: dict[str, tuple[int, int]] = {
    "tv": (1999, 12999),
    "monitor": (899, 4999),
    "air_conditioner": (2199, 9999),
    "refrigerator": (1599, 11999),
    "washer": (1499, 7999),
    "smart_lock": (799, 3999),
}
DEFAULT_BAND = (999, 9999)

PROMO_START = datetime(2026, 1, 1, tzinfo=timezone.utc)
PROMO_END = datetime(2099, 12, 31, tzinfo=timezone.utc)

# (城市, 区, 商圈, 纬度, 经度)；地址与电话在写入时显式标注为 mock。
# P7 起按 docs/23 §七「20 个门店 / 6 个城市」配置：北京、上海各 4 家，
# 广州、深圳、成都、杭州各 3 家。门店只用于「按城市匹配 + 到店留资」，
# 不做定位（docs/23 已明确不引入定位权限）。
STORE_LOCATIONS = [
    ("北京", "朝阳区", "合生汇", 39.899, 116.478),
    ("北京", "海淀区", "中关村", 39.983, 116.316),
    ("北京", "丰台区", "丽泽天街", 39.858, 116.322),
    ("北京", "通州区", "通州万达", 39.909, 116.657),
    ("上海", "浦东新区", "陆家嘴", 31.240, 121.499),
    ("上海", "徐汇区", "徐家汇", 31.195, 121.437),
    ("上海", "静安区", "大悦城", 31.243, 121.472),
    ("上海", "闵行区", "七宝万科", 31.156, 121.349),
    ("广州", "天河区", "天河城", 23.132, 113.324),
    ("广州", "越秀区", "北京路", 23.125, 113.269),
    ("广州", "海珠区", "琶洲保利", 23.102, 113.372),
    ("深圳", "南山区", "海岸城", 22.517, 113.936),
    ("深圳", "福田区", "COCO Park", 22.535, 114.055),
    ("深圳", "宝安区", "壹方城", 22.556, 113.888),
    ("成都", "武侯区", "春熙路", 30.657, 104.081),
    ("成都", "高新区", "天府三街", 30.548, 104.064),
    ("成都", "成华区", "建设路", 30.671, 104.109),
    ("杭州", "西湖区", "湖滨银泰", 30.256, 120.164),
    ("杭州", "拱墅区", "武林广场", 30.274, 120.161),
    ("杭州", "滨江区", "星光大道", 30.208, 120.211),
]


def _seed_int(*parts: str) -> int:
    digest = hashlib.sha256("|".join(parts).encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big")


def price_band(category_id: str) -> tuple[int, int]:
    return PRICE_BANDS.get(category_id, DEFAULT_BAND)


def mock_price(sku_code: str, category_id: str) -> tuple[Decimal, Decimal]:
    """返回 (sale_price, list_price)。区间端点均为 ..99，步长 100 保持尾数。"""
    low, high = price_band(category_id)
    steps = max(1, (high - low) // 100)
    sale = low + (_seed_int("price", sku_code) % steps) * 100
    discount = (5 + _seed_int("list", sku_code) % 8) * 100
    return Decimal(sale), Decimal(sale + discount)


def mock_quantity(sku_code: str) -> int:
    """约 1/11 的 SKU 无货；其余 3~120 件。"""
    value = _seed_int("stock", sku_code)
    if value % 11 == 0:
        return 0
    return 3 + value % 118


def sku_code_for(product_id: int) -> str:
    return f"TCL-P{product_id:05d}"


@dataclass(slots=True)
class SeedReport:
    skus: dict[str, int]
    inventory: dict[str, int]
    promotions: dict[str, int]
    stores: dict[str, int]
    dry_run: bool = False

    def to_dict(self) -> dict:
        return {
            "dry_run": self.dry_run,
            "skus": self.skus,
            "inventory": self.inventory,
            "promotions": self.promotions,
            "stores": self.stores,
        }


def _rows(cur) -> list[tuple]:
    cur.execute("""
        SELECT p.id, p.category_id, p.model, p.model_normalized, c.display_name
          FROM products p JOIN categories c ON c.id = p.category_id
         ORDER BY p.id
    """)
    return cur.fetchall()


def _categories(cur) -> list[tuple[str, str]]:
    cur.execute("SELECT id, display_name FROM categories ORDER BY sort_order, id")
    return cur.fetchall()


def _build_skus(products: list[tuple]) -> list[dict]:
    out = []
    for product_id, category_id, model, _normalized, display_name in products:
        code = sku_code_for(product_id)
        sale, listing = mock_price(code, category_id)
        sku = Sku(product_id=product_id, category_id=category_id, sku_code=code,
                  title=f"TCL {display_name} {model}", sale_price=sale,
                  list_price=listing)
        out.append({
            "product_id": sku.product_id,
            "category_id": sku.category_id,
            "sku_code": sku.sku_code,
            "title": sku.title,
            "sale_price": sku.sale_price,
            "list_price": sku.list_price,
        })
    return out


def _build_inventory(skus: list[dict]) -> list[dict]:
    out = []
    for sku in skus:
        record = InventoryRecord(sku_code=sku["sku_code"], region="全国",
                                 quantity=mock_quantity(sku["sku_code"]))
        out.append({"sku_code": record.sku_code, "region": record.region,
                    "quantity": record.quantity})
    return out


def _build_promotions(categories: list[tuple[str, str]]) -> list[dict]:
    out = []
    for category_id, display_name in categories:
        tag = category_id.upper()
        definitions = [
            (f"PROMO-{tag}-DIRECT", f"{display_name}限时直降 300 元",
             "discount", None, Decimal("300")),
            (f"PROMO-{tag}-THRESHOLD", f"{display_name}满 4999 减 400",
             "threshold", Decimal("4999"), Decimal("400")),
            (f"PROMO-{tag}-COUPON", f"{display_name}新客券 200 元",
             "coupon", Decimal("2999"), Decimal("200")),
        ]
        for code, title, kind, threshold, amount in definitions:
            promo = Promotion(code=code, title=title, kind=kind, amount=amount,
                              starts_at=PROMO_START, ends_at=PROMO_END,
                              category_id=category_id, threshold=threshold)
            out.append({
                "code": promo.code, "title": promo.title, "kind": promo.kind,
                "category_id": promo.category_id, "threshold": promo.threshold,
                "amount": promo.amount, "starts_at": promo.starts_at,
                "ends_at": promo.ends_at, "is_mock": promo.is_mock,
            })
    return out


def _build_stores(category_ids: list[str]) -> list[dict]:
    out = []
    for index, (city, district, area, lat, lng) in enumerate(STORE_LOCATIONS, start=1):
        store = Store(name=f"TCL 体验店·{city}{area}店", city=city, district=district,
                      address=f"{city}{district}{area}演示地址 {index} 号",
                      phone=f"400-000-{index:04d}", lat=lat, lng=lng,
                      categories=category_ids)
        out.append({
            "name": store.name, "city": store.city, "district": store.district,
            "address": store.address, "phone": store.phone, "lat": store.lat,
            "lng": store.lng, "categories": store.categories,
            "is_mock": store.is_mock,
        })
    return out


def _diff_counts(existing: dict, planned: dict) -> dict[str, int]:
    counts = {"inserted": 0, "updated": 0, "unchanged": 0, "protected": 0}
    for k, row in planned.items():
        old = existing.get(k)
        if old is None:
            counts["inserted"] += 1
        elif not old.get("is_mock", True):
            counts["protected"] += 1
        elif old != row:
            counts["updated"] += 1
        else:
            counts["unchanged"] += 1
    return counts


def seed(dry_run: bool = False) -> SeedReport:
    """播种 SKU / 库存 / 促销 / 门店。

    ``dry_run=True`` 只比较计划值与库内现有值，不写入；
    检查脚本用它验证幂等性与可复现性。
    """
    with pg.connect() as conn, conn.cursor() as cur:
        products = _rows(cur)
        categories = _categories(cur)
        category_ids = [c[0] for c in categories]
        sku_rows = _build_skus(products)
        planned_skus = {r["product_id"]: r for r in sku_rows}
        planned_inv = {r["sku_code"]: r for r in _build_inventory(sku_rows)}
        planned_promos = {r["code"]: r for r in _build_promotions(categories)}
        planned_stores = {(r["name"], r["city"]): r for r in _build_stores(category_ids)}

        # ---- 现有数据 ----
        cur.execute("""
            SELECT product_id, category_id, sku_code, title, list_price, sale_price,
                   price_source, is_mock, status
              FROM shop_sku
        """)
        existing_skus = {}
        for pid, cat, code, title, lp, sp, source, is_mock, status in cur.fetchall():
            existing_skus[pid] = {
                "product_id": pid, "category_id": cat, "sku_code": code,
                "title": title, "sale_price": sp, "list_price": lp,
                "price_source": source, "is_mock": is_mock, "status": status,
            }

        cur.execute("""
            SELECT s.sku_code, i.region, i.quantity, i.is_mock
              FROM shop_inventory i JOIN shop_sku s ON s.id = i.sku_id
        """)
        existing_inv = {}
        for code, region, qty, is_mock in cur.fetchall():
            existing_inv[code] = {"sku_code": code, "region": region,
                                  "quantity": qty, "is_mock": is_mock}

        cur.execute("""
            SELECT code,title,kind,category_id,threshold,amount,starts_at,ends_at,is_mock
              FROM shop_promotion
        """)
        existing_promos = {}
        for code, title, kind, cat, threshold, amount, starts, ends, is_mock in cur.fetchall():
            existing_promos[code] = {"code": code, "title": title, "kind": kind,
                                     "category_id": cat, "threshold": threshold,
                                     "amount": amount, "starts_at": starts,
                                     "ends_at": ends, "is_mock": is_mock}

        cur.execute("SELECT name,city,district,address,phone,lat,lng,categories,is_mock FROM shop_store")
        existing_stores = {}
        for row in cur.fetchall():
            name, city, district, address, phone, lat, lng, cats, is_mock = row
            existing_stores[(name, city)] = {
                "name": name, "city": city, "district": district, "address": address,
                "phone": phone, "lat": lat, "lng": lng,
                "categories": cats, "is_mock": is_mock,
            }

        def comparable_sku(row: dict) -> dict:
            return {k: row[k] for k in ("product_id", "category_id", "sku_code", "title",
                                        "sale_price", "list_price", "price_source",
                                        "is_mock", "status")}

        sku_counts = _diff_counts(
            {pid: comparable_sku(r) for pid, r in existing_skus.items()},
            {pid: {**r, "price_source": "mock", "is_mock": True, "status": "on_sale"}
             for pid, r in planned_skus.items()})
        inv_counts = _diff_counts(
            existing_inv, {code: {**r, "is_mock": True} for code, r in planned_inv.items()})
        promo_counts = _diff_counts(existing_promos, planned_promos)
        store_counts = _diff_counts(existing_stores, planned_stores)

        report = SeedReport(skus=sku_counts, inventory=inv_counts,
                            promotions=promo_counts, stores=store_counts,
                            dry_run=dry_run)
        if dry_run:
            return report

        # ---- 写入：SKU ----
        for row in sku_rows:
            cur.execute("""
                INSERT INTO shop_sku
                    (product_id, category_id, sku_code, title, list_price, sale_price,
                     currency, price_source, is_mock, status, meta)
                VALUES (%s,%s,%s,%s,%s,%s,'CNY','mock',TRUE,'on_sale',
                        '{"note":"演示价格，非真实经营数据"}'::jsonb)
                ON CONFLICT (product_id) DO UPDATE SET
                    category_id = EXCLUDED.category_id,
                    sku_code = EXCLUDED.sku_code,
                    title = EXCLUDED.title,
                    list_price = EXCLUDED.list_price,
                    sale_price = EXCLUDED.sale_price,
                    price_source = EXCLUDED.price_source,
                    is_mock = EXCLUDED.is_mock,
                    status = EXCLUDED.status,
                    updated_at = now()
                WHERE shop_sku.is_mock = TRUE
            """, (row["product_id"], row["category_id"], row["sku_code"], row["title"],
                  row["list_price"], row["sale_price"]))

        # 只给 mock SKU 播库存：将来接入真实 SKU 时，不凭空生成演示库存。
        cur.execute("SELECT product_id, id FROM shop_sku WHERE is_mock = TRUE")
        sku_ids = dict(cur.fetchall())
        product_by_sku = {r["sku_code"]: r["product_id"] for r in sku_rows}

        # ---- 写入：库存 ----
        for code, row in planned_inv.items():
            sku_id = sku_ids.get(product_by_sku[code])
            if sku_id is None:
                continue
            cur.execute("""
                INSERT INTO shop_inventory (sku_id, region, quantity, is_mock)
                VALUES (%s,%s,%s,TRUE)
                ON CONFLICT (sku_id, region) DO UPDATE SET
                    quantity = EXCLUDED.quantity,
                    updated_at = now()
                WHERE shop_inventory.is_mock = TRUE
            """, (sku_id, row["region"], row["quantity"]))

        # ---- 写入：促销 ----
        for row in planned_promos.values():
            cur.execute("""
                INSERT INTO shop_promotion
                    (code, title, kind, category_id, threshold, amount,
                     starts_at, ends_at, is_mock, meta)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,TRUE,
                        '{"note":"演示促销，非真实活动"}'::jsonb)
                ON CONFLICT (code) DO UPDATE SET
                    title = EXCLUDED.title,
                    kind = EXCLUDED.kind,
                    category_id = EXCLUDED.category_id,
                    threshold = EXCLUDED.threshold,
                    amount = EXCLUDED.amount,
                    starts_at = EXCLUDED.starts_at,
                    ends_at = EXCLUDED.ends_at,
                    is_mock = EXCLUDED.is_mock
                WHERE shop_promotion.is_mock = TRUE
            """, (row["code"], row["title"], row["kind"], row["category_id"],
                  row["threshold"], row["amount"], row["starts_at"], row["ends_at"]))

        # ---- 写入：门店 ----
        import json as _json
        for row in planned_stores.values():
            cur.execute("""
                INSERT INTO shop_store
                    (name, city, district, address, phone, lat, lng, categories, is_mock, meta)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb,TRUE,
                        '{"note":"演示门店，地址与电话均为虚构"}'::jsonb)
                ON CONFLICT (name, city) DO UPDATE SET
                    district = EXCLUDED.district,
                    address = EXCLUDED.address,
                    phone = EXCLUDED.phone,
                    lat = EXCLUDED.lat,
                    lng = EXCLUDED.lng,
                    categories = EXCLUDED.categories,
                    is_mock = EXCLUDED.is_mock
                WHERE shop_store.is_mock = TRUE
            """, (row["name"], row["city"], row["district"], row["address"],
                  row["phone"], row["lat"], row["lng"],
                  _json.dumps(row["categories"], ensure_ascii=False)))

        return report
