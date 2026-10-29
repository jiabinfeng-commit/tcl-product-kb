"""商业数据访问层：建表、只读商品查询、促销与库存。

只做 SELECT（``apply_ddl`` 除外）：P1 不开放购物车/下单写接口，
写入统一走 ``seed.py``，避免只读商城 API 意外改写商业数据。
"""

from __future__ import annotations

import re
from pathlib import Path

from ..storage import pg

SHOP_DDL_PATH = Path(__file__).resolve().parents[1] / "storage" / "ddl_shop.sql"

SHOP_TABLES = [
    "shop_sku", "shop_inventory", "shop_promotion", "shop_cart", "shop_cart_item",
    "shop_order", "shop_order_item", "shop_store", "shop_lead",
    "crm_profile", "crm_device", "svc_order", "conv_session", "conv_message",
]

DEMO_NOTICE = "价格、库存与促销为演示数据（is_mock=true），不代表真实经营信息"


def apply_ddl(verbose: bool = True) -> list[str]:
    """执行电商域 DDL（幂等）。返回实际存在的 shop/crm/conv 表名。"""
    sql = SHOP_DDL_PATH.read_text(encoding="utf-8")
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute(sql)
        cur.execute("""
            SELECT table_name FROM information_schema.tables
             WHERE table_schema='public' AND table_name = ANY(%s)
             ORDER BY 1
        """, (SHOP_TABLES,))
        present = [r[0] for r in cur.fetchall()]
    missing = [t for t in SHOP_TABLES if t not in present]
    if missing:
        raise RuntimeError(f"电商表缺失：{missing}")
    if verbose:
        print(f"    ✓ 电商域 {len(present)} 张表已就绪")
    return present


# ------------------------------------------------------------
# 只读查询
# ------------------------------------------------------------

_LIST_SELECT = """
    SELECT s.id, s.product_id, s.sku_code, s.title, s.category_id, c.display_name,
           p.model, p.model_normalized, s.sale_price, s.list_price, s.currency,
           s.price_source, s.is_mock, s.image_url,
           COALESCE(inv.quantity, 0), COALESCE(inv.is_mock, TRUE)
      FROM shop_sku s
      JOIN products p ON p.id = s.product_id
      JOIN categories c ON c.id = s.category_id
      LEFT JOIN (
          SELECT sku_id, SUM(quantity) AS quantity, BOOL_OR(is_mock) AS is_mock
            FROM shop_inventory GROUP BY sku_id
      ) inv ON inv.sku_id = s.id
"""


def _sku_dict(row) -> dict:
    (sku_id, product_id, sku_code, title, category_id, category_name,
     model, normalized, sale_price, list_price, currency, price_source,
     price_is_mock, image_url, available, stock_is_mock) = row
    return {
        "sku_id": sku_id,
        "product_id": product_id,
        "sku_code": sku_code,
        "title": title,
        "model": model,
        "model_normalized": normalized,
        "category_id": category_id,
        "category_name": category_name,
        "image_url": image_url,
        "price": {
            "sale": float(sale_price),
            "list": float(list_price),
            "currency": currency,
            "source": price_source,
            "is_mock": bool(price_is_mock),
        },
        "stock": {
            "available": int(available),
            "in_stock": int(available) > 0,
            "region": "全国",
            "is_mock": bool(stock_is_mock),
        },
        "detail_url": f"/api/shop/products/{product_id}",
    }


def _filters(category: str, q: str, min_price: float | None, max_price: float | None,
             in_stock: bool | None) -> tuple[list[str], list]:
    clauses, args = ["s.status = 'on_sale'"], []
    if category:
        clauses.append("s.category_id = %s")
        args.append(category)
    if q.strip():
        literal = q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        normalized = re.sub(r"[^A-Za-z0-9]", "", q).upper()
        if normalized:
            clauses.append("(p.model ILIKE %s OR p.model_normalized ILIKE %s OR s.title ILIKE %s)")
            args.extend([f"%{literal}%", f"%{normalized}%", f"%{literal}%"])
        else:
            clauses.append("(p.model ILIKE %s OR s.title ILIKE %s)")
            args.extend([f"%{literal}%", f"%{literal}%"])
    if min_price is not None:
        clauses.append("s.sale_price >= %s")
        args.append(min_price)
    if max_price is not None:
        clauses.append("s.sale_price <= %s")
        args.append(max_price)
    if in_stock is True:
        clauses.append("COALESCE(inv.quantity, 0) > 0")
    elif in_stock is False:
        clauses.append("COALESCE(inv.quantity, 0) = 0")
    return clauses, args


def list_products(category: str = "", q: str = "", min_price: float | None = None,
                  max_price: float | None = None, in_stock: bool | None = None,
                  limit: int = 24, offset: int = 0) -> dict:
    clauses, args = _filters(category, q, min_price, max_price, in_stock)
    where = " AND ".join(clauses)
    with pg.connect() as conn, conn.cursor() as cur:
        # 复用同一段 FROM/JOIN：in_stock 过滤依赖库存子查询别名。
        cur.execute(f"SELECT count(*) FROM ({_LIST_SELECT} WHERE {where}) AS matched", args)
        total = cur.fetchone()[0]
        cur.execute(f"""
            {_LIST_SELECT}
             WHERE {where}
             ORDER BY c.sort_order, p.model_normalized, s.id
             LIMIT %s OFFSET %s
        """, [*args, limit, offset])
        rows = cur.fetchall()
    return {
        "products": [_sku_dict(r) for r in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
        "notice": DEMO_NOTICE,
    }


def categories() -> list[dict]:
    """商城分类导航：只列有在售 SKU 的品类。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT c.id, c.display_name, count(s.id),
                   min(s.sale_price), max(s.sale_price)
              FROM categories c
              JOIN shop_sku s ON s.category_id = c.id AND s.status = 'on_sale'
             GROUP BY c.id, c.display_name, c.sort_order
             ORDER BY c.sort_order, c.id
        """)
        return [{"id": cid, "name": name, "product_count": count,
                 "price_min": float(low), "price_max": float(high)}
                for cid, name, count, low, high in cur.fetchall()]


def product_detail(product_id: int) -> dict | None:
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute(f"{_LIST_SELECT} WHERE s.product_id = %s AND s.status = 'on_sale'",
                    (product_id,))
        row = cur.fetchone()
        if row is None:
            return None
        sku = _sku_dict(row)
        cur.execute("""
            SELECT region, quantity, is_mock
              FROM shop_inventory WHERE sku_id = %s ORDER BY region
        """, (sku["sku_id"],))
        inventory = [{"region": region, "quantity": int(qty), "is_mock": bool(mock)}
                     for region, qty, mock in cur.fetchall()]
        cur.execute("""
            SELECT code, title, kind, threshold, amount, starts_at, ends_at, is_mock
              FROM shop_promotion
             WHERE (sku_id = %s OR (sku_id IS NULL AND category_id = %s))
               AND now() BETWEEN starts_at AND ends_at
             ORDER BY amount DESC, code
        """, (sku["sku_id"], sku["category_id"]))
        promotions = [{
            "code": code, "title": title, "kind": kind,
            "threshold": float(threshold) if threshold is not None else None,
            "amount": float(amount),
            "starts_at": starts.isoformat(), "ends_at": ends.isoformat(),
            "is_mock": bool(mock),
        } for code, title, kind, threshold, amount, starts, ends, mock in cur.fetchall()]

    # 商品知识（参数 + 出处）仍由知识库提供，商城只做只读复用。
    from ..serve import catalog
    knowledge = catalog.product(None, product_id)

    return {
        "sku": sku,
        "product": knowledge,
        "inventory": inventory,
        "promotions": promotions,
        "notice": DEMO_NOTICE,
    }


def stats() -> dict:
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT count(*), count(*) FILTER (WHERE is_mock), count(*) FILTER (WHERE status='on_sale') FROM shop_sku")
        skus, mock_skus, on_sale = cur.fetchone()
        cur.execute("SELECT count(*) FROM shop_inventory")
        inventory = cur.fetchone()[0]
        cur.execute("SELECT count(*), count(*) FILTER (WHERE is_mock) FROM shop_promotion")
        promotions, mock_promotions = cur.fetchone()
        cur.execute("SELECT count(*), count(*) FILTER (WHERE is_mock) FROM shop_store")
        stores, mock_stores = cur.fetchone()
    return {"skus": skus, "on_sale_skus": on_sale, "mock_skus": mock_skus,
            "inventory_rows": inventory, "promotions": promotions,
            "mock_promotions": mock_promotions, "stores": stores,
            "mock_stores": mock_stores}
