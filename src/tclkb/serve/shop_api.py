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

from fastapi import APIRouter, Header, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from ..shop import guide, identity, knowledge, session, store, toolkit

router = APIRouter(prefix="/api/shop", tags=["shop"])

PROJECT_ROOT = Path(__file__).resolve().parents[3]
MEDIA_DIR = PROJECT_ROOT / "data" / "shop" / "images"
# 商品图文件名白名单：只允许字母/数字/下划线/短横线 + png/jpg，
# 从源头上挡掉 ../ 之类的路径穿越。40 字符上限对应现有图片命名长度。
MEDIA_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}\.(?:png|jpg)$")


@router.get("/categories")
def categories_api() -> dict:
    """分类导航：只列有在售 SKU 的品类，附演示数据提醒。

    返回 {categories: [{id, name, product_count, price_min, price_max}], notice}。
    """
    return {"categories": store.categories(), "notice": store.DEMO_NOTICE}


@router.get("/products")
def products_api(category: str = Query("", max_length=60),
                 q: str = Query("", max_length=200),
                 min_price: float | None = Query(None, ge=0),
                 max_price: float | None = Query(None, ge=0),
                 in_stock: bool | None = Query(None),
                 limit: int = Query(24, ge=1, le=60),
                 offset: int = Query(0, ge=0, le=1000000)) -> dict:
    """分页商品列表（只读）。

    查询参数：
        category   品类 id，空串不限
        q          关键词：匹配型号/归一化型号/标题
        min_price  售价下限（元）
        max_price  售价上限（元）
        in_stock   True 只看有货，False 只看缺货，None 不过滤
        limit      每页条数，1–60
        offset     偏移量，用于分页

    返回 {products, total, limit, offset, notice}；价格区间反序直接 400。
    """
    if min_price is not None and max_price is not None and min_price > max_price:
        raise HTTPException(400, "最低价不能高于最高价")
    return store.list_products(category, q, min_price, max_price, in_stock, limit, offset)


@router.get("/products/{product_id}")
def product_api(product_id: int) -> dict:
    """商品详情：SKU（价格/库存）+ 知识库参数与出处 + 分仓库存 + 促销。

    不存在或已下架返回 404，前端据此展示「没有找到这个商品」。
    """
    found = store.product_detail(product_id)
    if found is None:
        raise HTTPException(404, "未找到这个在售商品")
    return found


@router.get("/stats")
def stats_api() -> dict:
    """演示数据概览（SKU/库存/促销/门店数量），仅用于排查与首页展示。"""
    return {**store.stats(), "notice": store.DEMO_NOTICE}


class GuideIn(BaseModel):
    """自然语言导购入参。

    message    用户原话，1–500 字；
    limit      返回候选数，1–6；
    extractor  抽取器：rule（规则，默认）/ llm（模型优先、失败回退，见 P3-B2）。
    """

    message: str = Field(..., min_length=1, max_length=500)
    limit: int = Field(3, ge=1, le=6)
    extractor: Literal["rule", "llm"] = "rule"


class KnowledgeIn(BaseModel):
    """知识库检索入参：query 问题、category_id 可选品类过滤、top_k 片段数。"""

    query: str = Field(..., min_length=1, max_length=500)
    category_id: str = Field("", max_length=60)
    top_k: int = Field(3, ge=1, le=8)


class CompareIn(BaseModel):
    """对比入参：2–4 个商品 id，少于 2 个无法比较、多于 4 个表格过宽。"""

    product_ids: list[int] = Field(..., min_length=2, max_length=4)


@router.post("/guide")
def guide_api(body: GuideIn) -> dict:
    """自然语言导购：解析需求 → 选候选 → 装配证据 → 生成带出处的回复。

    extractor=llm 时先走模型抽取，任何失败自动退回规则，响应里的
    extractor 字段会标明实际来源，便于前端与评测核对。
    """
    return guide.guide(body.message, limit=body.limit, extractor=body.extractor)


@router.post("/knowledge")
def knowledge_api(body: KnowledgeIn) -> dict:
    """说明书原文检索：只返回片段与出处，零命中时 sources 为空、由前端提示换个说法。"""
    sources = knowledge.search_docs(body.query, body.category_id, body.top_k)
    return {"query": body.query, "sources": sources, "total": len(sources),
            "notice": "原文检索，未做生成式改写"}


# ------------------------------------------------------------
# P3-C 多轮会话
# ------------------------------------------------------------

class SessionMessageIn(BaseModel):
    """会话单轮入参。

    message    本轮用户原话，1–500 字；
    limit      本轮最多返回几个候选，1–6；
    extractor  抽取器：rule（默认）/ llm（模型优先、失败回退规则）。
               不开放 replay：回放只供离线回归，避免把测试夹具暴露给线上入口。
    """

    message: str = Field(..., min_length=1, max_length=500)
    limit: int = Field(3, ge=1, le=6)
    extractor: Literal["rule", "llm"] = "rule"


@router.post("/sessions", status_code=201)
def create_session_api(x_demo_user: str | None = Header(None, alias="X-Demo-User")) -> dict:
    """新建导购会话，返回 session_id、初始状态与欢迎语。

    P4 mock 登录：X-Demo-User 决定会话归属；未知值回落到 demo-user。
    这不是鉴权——接入真实登录后只需把请求头换成 token 解析。
    """
    user_id = identity.resolve_user_id(x_demo_user)
    return session.create_session(user_id=user_id)


@router.get("/sessions/{session_id}")
def get_session_api(session_id: str,
                    x_demo_user: str | None = Header(None, alias="X-Demo-User")) -> dict:
    """读取会话与最近消息；不属于当前身份时同样返回 404，避免泄露存在性。"""
    user_id = identity.resolve_user_id(x_demo_user)
    found = session.get_session(session_id, user_id=user_id)
    if found is None:
        raise HTTPException(404, "未找到这个会话")
    return found


@router.post("/sessions/{session_id}/messages")
def session_message_api(session_id: str, body: SessionMessageIn,
                        x_demo_user: str | None = Header(None, alias="X-Demo-User")) -> dict:
    """推进一轮多轮导购：继承上一轮约束 → 筛选/检索 → 结构化追问。

    message 为空时 Pydantic 直接 422；会话不存在或不属于当前身份 404；
    未知抽取器 400。
    """
    user_id = identity.resolve_user_id(x_demo_user)
    try:
        result = session.handle_message(session_id, body.message,
                                        limit=body.limit,
                                        extractor=body.extractor,
                                        user_id=user_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if result is None:
        raise HTTPException(404, "未找到这个会话")
    return result


@router.get("/me")
def me_api(x_demo_user: str | None = Header(None, alias="X-Demo-User")) -> dict:
    """当前身份与演示档案；demo-guest 返回 profile=None（无档案）。"""
    user_id = identity.resolve_user_id(x_demo_user)
    return {"user_id": user_id, "profile": identity.profile(user_id),
            "users": [{key: user[key] for key in ("id", "name", "note")}
                      for user in identity.DEMO_USERS],
            "notice": store.DEMO_NOTICE}


@router.post("/compare")
def compare_api(body: CompareIn) -> dict:
    """同品类型号对比；工具层实现，与后续 MCP 暴露的是同一个函数。"""
    return toolkit.run_tool("compare_products", {"product_ids": body.product_ids})


@router.get("/media/{name}")
def media_api(name: str) -> FileResponse:
    """只读商品图。文件名白名单，禁止路径穿越；图片由脚本落到 data/ 下。"""
    # 两层防护：先校验文件名格式，再确认解析后的路径确实落在 MEDIA_DIR 内
    if not MEDIA_NAME_RE.fullmatch(name):
        raise HTTPException(404, "未找到这张商品图")
    path = (MEDIA_DIR / name).resolve()
    if not path.is_file() or not path.is_relative_to(MEDIA_DIR.resolve()):
        raise HTTPException(404, "未找到这张商品图")
    media = "image/png" if path.suffix == ".png" else "image/jpeg"
    return FileResponse(path, media_type=media)
