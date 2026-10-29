"""商城只读 API（P1）。

挂载点：``/api/shop/*``。本阶段只读：商品列表、分类、商品详情（含价格/
库存/促销/知识参数）。购物车与订单写入在 P5 接入，届时另开写接口，
不把写操作混进只读路由。

所有商业值都带 ``is_mock``，响应顶层附 ``notice``，前端必须展示「演示数据」。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from ..shop import guide, knowledge, store, toolkit

router = APIRouter(prefix="/api/shop", tags=["shop"])

PROJECT_ROOT = Path(__file__).resolve().parents[3]
MEDIA_DIR = PROJECT_ROOT / "data" / "shop" / "images"
MEDIA_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}\.(?:png|jpg)$")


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


class GuideIn(BaseModel):
    message: str = Field(..., min_length=1, max_length=500)
    limit: int = Field(3, ge=1, le=6)
    extractor: Literal["rule", "llm"] = "rule"


class KnowledgeIn(BaseModel):
    query: str = Field(..., min_length=1, max_length=500)
    category_id: str = Field("", max_length=60)
    top_k: int = Field(3, ge=1, le=8)


class CompareIn(BaseModel):
    product_ids: list[int] = Field(..., min_length=2, max_length=4)


@router.post("/guide")
def guide_api(body: GuideIn) -> dict:
    return guide.guide(body.message, limit=body.limit, extractor=body.extractor)


@router.post("/knowledge")
def knowledge_api(body: KnowledgeIn) -> dict:
    sources = knowledge.search_docs(body.query, body.category_id, body.top_k)
    return {"query": body.query, "sources": sources, "total": len(sources),
            "notice": "原文检索，未做生成式改写"}


@router.post("/compare")
def compare_api(body: CompareIn) -> dict:
    """同品类型号对比；工具层实现，与后续 MCP 暴露的是同一个函数。"""
    return toolkit.run_tool("compare_products", {"product_ids": body.product_ids})


@router.get("/media/{name}")
def media_api(name: str) -> FileResponse:
    """只读商品图。文件名白名单，禁止路径穿越；图片由脚本落到 data/ 下。"""
    if not MEDIA_NAME_RE.fullmatch(name):
        raise HTTPException(404, "未找到这张商品图")
    path = (MEDIA_DIR / name).resolve()
    if not path.is_file() or not path.is_relative_to(MEDIA_DIR.resolve()):
        raise HTTPException(404, "未找到这张商品图")
    media = "image/png" if path.suffix == ".png" else "image/jpeg"
    return FileResponse(path, media_type=media)
