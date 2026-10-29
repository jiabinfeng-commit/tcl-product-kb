"""商城只读 API（P1）。

挂载点：``/api/shop/*``。本阶段只读：商品列表、分类、商品详情（含价格/
库存/促销/知识参数）。购物车与订单写入在 P5 接入，届时另开写接口，
不把写操作混进只读路由。

所有商业值都带 ``is_mock``，响应顶层附 ``notice``，前端必须展示「演示数据」。
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query

from ..shop import store

router = APIRouter(prefix="/api/shop", tags=["shop"])


@router.get("/categories")
def categories_api() -> dict:
    return {"categories": store.categories(), "notice": store.DEMO_NOTICE}


@router.get("/products")
def products_api(category: str = Query("", max_length=60),
                 q: str = Query("", max_length=200),
                 min_price: float | None = Query(None, ge=0),
                 max_price: float | None = Query(None, ge=0),
                 in_stock: bool | None = Query(None),
                 limit: int = Query(24, ge=1, le=60),
                 offset: int = Query(0, ge=0, le=1000000)) -> dict:
    if min_price is not None and max_price is not None and min_price > max_price:
        raise HTTPException(400, "最低价不能高于最高价")
    return store.list_products(category, q, min_price, max_price, in_stock, limit, offset)


@router.get("/products/{product_id}")
def product_api(product_id: int) -> dict:
    found = store.product_detail(product_id)
    if found is None:
        raise HTTPException(404, "未找到这个在售商品")
    return found


@router.get("/stats")
def stats_api() -> dict:
    return {**store.stats(), "notice": store.DEMO_NOTICE}
