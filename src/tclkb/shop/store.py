"""商业数据访问层：建表、只读商品查询、促销与库存。

职责边界：
    · 对上层（guide / toolkit / shop_api）提供统一的商品、库存、促销读取接口；
    · 只做 SELECT（``apply_ddl`` 除外）：P1 不开放购物车/下单写接口，
      写入统一走 ``seed.py``，避免只读商城 API 意外改写商业数据；
    · 返回的 dict 形状就是 HTTP/工具层的契约，改动要同步检查前端和回归。

数据口径：
    · 价格来自 ``shop_sku.sale_price`` / ``list_price``，全部是演示价；
    · 库存由 ``shop_inventory`` 按 SKU 汇总，再算是否 in_stock；
    · 促销只返回当前时间窗内的记录；is_mock 字段原样透出，方便前端标注。
"""

from __future__ import annotations

import re
from pathlib import Path

from ..storage import pg

SHOP_DDL_PATH = Path(__file__).resolve().parents[1] / "storage" / "ddl_shop.sql"
STOREFRONT_DDL_PATH = (Path(__file__).resolve().parents[1] / "storage"
                       / "ddl_storefront.sql")

# P1 引入的 14 张商业表。apply_ddl 用它做完整性检查：
# 少一张就报错，避免「代码以为表在、运行时才发现」。
# 这里刻意保持 14 张不变：P1 回归用它验收，P9 的新表另列 STOREFRONT_TABLES。
SHOP_TABLES = [
    "shop_sku", "shop_inventory", "shop_promotion", "shop_cart", "shop_cart_item",
    "shop_order", "shop_order_item", "shop_store", "shop_lead",
    "crm_profile", "crm_device", "svc_order", "conv_session", "conv_message",
]

# P9 商城增强层新增的 9 张表：账户、会话、地址、券、收藏、评价、物流、退款。
# 与 P1 表分开检查，老环境只跑 P1 检查时不会被这组表拖红。
STOREFRONT_TABLES = [
    "shop_product_content", "shop_user", "shop_user_session", "shop_user_address",
    "shop_user_coupon", "shop_favorite", "shop_review", "shop_logistics_event",
    "shop_refund",
]

# 所有对外返回都带这句话，提醒调用方价格/库存/促销是演示数据。
DEMO_NOTICE = "价格、库存与促销为演示数据（is_mock=true），不代表真实经营信息"


def apply_ddl(verbose: bool = True) -> list[str]:
    """执行电商域 DDL（幂等），并核对 P1 的 14 张表是否齐全。

    P9 新增的 ``ddl_storefront.sql`` 也在这里执行：它只建新表/加新列，
    不改 P1 表结构语义，因此老回归跑完仍是同样的 14 张表。
    返回 P1 表名列表；缺表直接抛 RuntimeError，不带着半套表继续跑。
    """
    sql = SHOP_DDL_PATH.read_text(encoding="utf-8")
    extra = STOREFRONT_DDL_PATH.read_text(encoding="utf-8")
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute(sql)
        cur.execute(extra)
        cur.execute("""
            SELECT table_name FROM information_schema.tables
             WHERE table_schema='public'
               AND table_name = ANY(%s)
             ORDER BY 1
        """, (SHOP_TABLES + STOREFRONT_TABLES,))
        present = [r[0] for r in cur.fetchall()]
    missing = [t for t in SHOP_TABLES + STOREFRONT_TABLES if t not in present]
    if missing:
        raise RuntimeError(f"电商表缺失：{missing}")
    if verbose:
        print(f"    ✓ 电商域 {len(SHOP_TABLES)} 张表 + 增强层 "
              f"{len(STOREFRONT_TABLES)} 张表已就绪")
    return [t for t in present if t in SHOP_TABLES]


def apply_storefront_ddl(verbose: bool = True) -> list[str]:
    """只执行 P9 增强层 DDL 并核对新表（迁移脚本与启动自检用）。

    与 ``apply_ddl`` 分开的原因：``apply_ddl`` 还会重建 P1 表，
    在只想补增强层的环境里没必要动老结构。
    """
    sql = STOREFRONT_DDL_PATH.read_text(encoding="utf-8")
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute(sql)
        cur.execute("""
            SELECT table_name FROM information_schema.tables
             WHERE table_schema='public' AND table_name = ANY(%s)
             ORDER BY 1
        """, (STOREFRONT_TABLES,))
        present = [r[0] for r in cur.fetchall()]
    missing = [t for t in STOREFRONT_TABLES if t not in present]
    if missing:
        raise RuntimeError(f"商城增强表缺失：{missing}")
    if verbose:
        print(f"    ✓ 商城增强层 {len(present)} 张表已就绪")
    return present


# ------------------------------------------------------------
# 只读查询
# ------------------------------------------------------------

# 商品列表/详情共用的 SELECT。字段顺序与 _sku_dict 的解包顺序一一对应：
#   s.*            SKU 基本信息与价格
#   p.model*       型号（原样 + 归一化，搜索用）
#   p.size_hint    尺寸档位（如 "75"），导购匹配缺参数时的兜底依据
#   c.display_name 品类中文名
#   inv.quantity   所有仓库实际库存之和；没有库存记录时按 0
#   inv.reserved   已下单未支付的预留量；可用库存 = quantity - reserved
#   pc.*           展示内容（虚构品牌标题、评分、销量、卖点），可能为空
_LIST_SELECT = """
    SELECT s.id, s.product_id, s.sku_code, s.title, s.category_id, c.display_name,
           p.model, p.model_normalized, p.size_hint,
           s.sale_price, s.list_price, s.currency,
           s.price_source, s.is_mock, s.image_url,
           COALESCE(inv.quantity, 0), COALESCE(inv.reserved, 0),
           COALESCE(inv.is_mock, TRUE),
           pc.display_model, pc.subtitle, pc.rating, pc.review_count,
           pc.sales_count, pc.tags, pc.main_image, pc.is_featured, pc.sort_weight
      FROM shop_sku s
      JOIN products p ON p.id = s.product_id
      JOIN categories c ON c.id = s.category_id
      LEFT JOIN shop_product_content pc ON pc.product_id = s.product_id
      LEFT JOIN (
          SELECT sku_id, SUM(quantity) AS quantity, SUM(reserved) AS reserved,
                 BOOL_OR(is_mock) AS is_mock
            FROM shop_inventory GROUP BY sku_id
      ) inv ON inv.sku_id = s.id
"""


def _sku_dict(row) -> dict:
    """把 _LIST_SELECT 的一行转成前端/工具层使用的 SKU dict。

    返回结构：
        sku_id / product_id / sku_code / title / model / display_model
        model_normalized / size_hint / category_id / category_name / image_url
        subtitle / rating / review_count / sales_count / tags / is_featured
        price   {sale, list, currency, source, is_mock}
        stock   {quantity, reserved, available, in_stock, region, is_mock}
        detail_url  详情 API 路径

    注意：available = quantity - reserved（P5 预留制），
    region 固定「全国」，因为列表页不做分仓展示。
    """
    (sku_id, product_id, sku_code, title, category_id, category_name,
     model, normalized, size_hint, sale_price, list_price, currency, price_source,
     price_is_mock, sku_image, quantity, reserved, stock_is_mock,
     display_model, subtitle, rating, review_count, sales_count, tags,
     main_image, is_featured, sort_weight) = row
    available = max(0, int(quantity) - int(reserved))
    return {
        "sku_id": sku_id,
        "product_id": product_id,
        "sku_code": sku_code,
        "title": title,
        "model": model,
        "display_model": display_model or model,
        "model_normalized": normalized,
        # 知识库里登记的尺寸档位（如 "75"）；新型号常缺 screen_size 参数，
        # 导购匹配用它做兜底，避免「75 寸」查询把尺寸未知的机型也塞进来。
        "size_hint": size_hint or "",
        "category_id": category_id,
        "category_name": category_name,
        "subtitle": subtitle or "",
        "rating": float(rating) if rating is not None else 0.0,
        "review_count": int(review_count or 0),
        "sales_count": int(sales_count or 0),
        "tags": tags or [],
        "is_featured": bool(is_featured),
        "sort_weight": int(sort_weight or 0),
        # 主图统一走渲染图接口；老数据没有内容行时回落到 SKU 图。
        "image_url": main_image or sku_image,
        "price": {
            "sale": float(sale_price),
            "list": float(list_price),
            "currency": currency,
            "source": price_source,
            "is_mock": bool(price_is_mock),
        },
        "stock": {
            "quantity": int(quantity),
            "reserved": int(reserved),
            "available": available,
            "in_stock": available > 0,
            "region": "全国",
            "is_mock": bool(stock_is_mock),
        },
        "detail_url": f"/api/shop/products/{product_id}",
    }


def _filters(category: str, q: str, min_price: float | None, max_price: float | None,
             in_stock: bool | None) -> tuple[list[str], list]:
    """把查询参数拼成 SQL WHERE 片段和参数列表（全部用 %s 占位，防注入）。

    规则：
        · 永远只查 status='on_sale'；
        · q 同时匹配型号、归一化型号、标题；ILIKE 的 % / _ 做转义；
        · in_stock=True 只留库存 > 0，False 只留库存 = 0，None 不过滤；
        · 返回 (clauses, args)，由调用方用 AND 拼接。
    """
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
    # 可用库存口径统一为 quantity - reserved：被未支付订单预留的货不算「有货」。
    if in_stock is True:
        clauses.append("COALESCE(inv.quantity, 0) - COALESCE(inv.reserved, 0) > 0")
    elif in_stock is False:
        clauses.append("COALESCE(inv.quantity, 0) - COALESCE(inv.reserved, 0) <= 0")
    return clauses, args


def list_products(category: str = "", q: str = "", min_price: float | None = None,
                  max_price: float | None = None, in_stock: bool | None = None,
                  limit: int = 24, offset: int = 0, sort: str = "default") -> dict:
    """分页查询在售 SKU，返回 {products, total, limit, offset, notice}。

    先查一次 count 拿 total（不受分页影响），再查当前页数据。
    sort 可选 default / sales / rating / price_asc / price_desc / new；
    未知值回落到默认排序，保证前端传错参数也不会 500。
    导购的 SQL 硬过滤也复用这里（limit=60 取候选池，limit=1 只取品类总量）。
    """
    clauses, args = _filters(category, q, min_price, max_price, in_stock)
    where = " AND ".join(clauses)
    order_by = {
        "sales": "COALESCE(pc.sales_count, 0) DESC, s.id",
        "rating": "COALESCE(pc.rating, 0) DESC, COALESCE(pc.sales_count, 0) DESC, s.id",
        "price_asc": "s.sale_price ASC, s.id",
        "price_desc": "s.sale_price DESC, s.id",
        "new": "s.product_id DESC",
    }.get(sort, "c.sort_order, p.model_normalized, s.id")
    with pg.connect() as conn, conn.cursor() as cur:
        # 复用同一段 FROM/JOIN：in_stock 过滤依赖库存子查询别名。
        cur.execute(f"SELECT count(*) FROM ({_LIST_SELECT} WHERE {where}) AS matched", args)
        total = cur.fetchone()[0]
        cur.execute(f"""
            {_LIST_SELECT}
             WHERE {where}
             ORDER BY {order_by}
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
    """商城分类导航：只列有在售 SKU 的品类。

    每项返回 id / name / product_count / price_min / price_max；
    价格区间用于分类页筛选器，仍属演示价口径。
    """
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
    """读取单个在售商品的完整详情；不存在或已下架返回 None。

    返回：
        sku          _sku_dict 的 SKU 信息（含价格、库存汇总）
        product      知识库的型号 + 参数 + 出处（catalog.product）
        inventory    分仓库存明细
        promotions   当前时间窗内、适用于该 SKU 或该品类的促销
        notice       演示数据提醒

    注意：参数与出处来自知识库（products/product_parameters），
    商城表只负责价格、库存、促销，两套数据源的边界在这里汇合但不混用。
    """
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute(f"{_LIST_SELECT} WHERE s.product_id = %s AND s.status = 'on_sale'",
                    (product_id,))
        row = cur.fetchone()
        if row is None:
            return None
        sku = _sku_dict(row)
        cur.execute("""
            SELECT region, quantity, reserved, is_mock
              FROM shop_inventory WHERE sku_id = %s ORDER BY region
        """, (sku["sku_id"],))
        inventory = [{"region": region, "quantity": int(qty),
                      "reserved": int(reserved),
                      "available": max(0, int(qty) - int(reserved)),
                      "is_mock": bool(mock)}
                     for region, qty, reserved, mock in cur.fetchall()]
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
    from . import storefront
    knowledge = catalog.product(None, product_id)

    return {
        "sku": sku,
        "product": knowledge,
        "content": storefront.get_content(product_id),
        "review_summary": storefront.review_summary(product_id),
        "related": storefront.related(product_id, sku["category_id"], 4),
        "inventory": inventory,
        "promotions": promotions,
        "notice": DEMO_NOTICE,
    }


def product_card(product_id: int) -> dict | None:
    """读取单个在售商品的列表卡片结构；收藏页与推荐位复用。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute(f"{_LIST_SELECT} WHERE s.product_id = %s AND s.status = 'on_sale'",
                    (product_id,))
        row = cur.fetchone()
    return _sku_dict(row) if row else None


def available_stock(sku_id: int, cur=None) -> int:
    """返回 SKU 的可用库存，口径固定为 ``quantity - reserved``。

    P5 的唯一库存口径：列表、详情、购物车、下单预检查都调这里，
    不允许各处自己写 SQL——两处算法漂移就会变成超卖或误判缺货。
    """
    sql = """
        SELECT COALESCE(SUM(quantity - reserved), 0)
          FROM shop_inventory WHERE sku_id = %s
    """
    if cur is not None:
        cur.execute(sql, (sku_id,))
        return max(0, int(cur.fetchone()[0]))
    with pg.connect() as conn, conn.cursor() as own:
        own.execute(sql, (sku_id,))
        return max(0, int(own.fetchone()[0]))


def sku_snapshot(sku_id: int) -> dict | None:
    """读取单个在售 SKU 的展示快照；不存在或已下架返回 None。

    下单时用它把标题与价格写成订单快照，避免后续改价影响历史订单。
    """
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute(f"{_LIST_SELECT} WHERE s.id = %s AND s.status = 'on_sale'",
                    (sku_id,))
        row = cur.fetchone()
    return _sku_dict(row) if row else None


def stats() -> dict:
    """演示数据概览：SKU / 库存 / 促销 / 门店的数量与 mock 数量。

    只用于首页或运维排查，不参与导购决策。
    """
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT count(*), count(*) FILTER (WHERE is_mock), count(*) FILTER (WHERE status='on_sale') FROM shop_sku")
        skus, mock_skus, on_sale = cur.fetchone()
        cur.execute("SELECT count(*) FROM shop_inventory")
        inventory = cur.fetchone()[0]
        cur.execute("SELECT count(*), count(*) FILTER (WHERE is_mock) FROM shop_promotion")
        promotions, mock_promotions = cur.fetchone()
        cur.execute("SELECT count(*), count(*) FILTER (WHERE is_mock) FROM shop_store")
        stores, mock_stores = cur.fetchone()
        cur.execute("SELECT count(*) FROM shop_review")
        reviews = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM shop_user")
        users = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM shop_order")
        orders = cur.fetchone()[0]
        cur.execute("SELECT count(DISTINCT category_id) FROM shop_sku WHERE status='on_sale'")
        category_count = cur.fetchone()[0]
    return {"skus": skus, "on_sale_skus": on_sale, "mock_skus": mock_skus,
            "inventory_rows": inventory, "promotions": promotions,
            "mock_promotions": mock_promotions, "stores": stores,
            "mock_stores": mock_stores, "reviews": reviews, "users": users,
            "orders": orders, "categories": category_count}
