"""商城 API：P1–P4 只读接口 + P5 交易写接口。

挂载点：``/api/shop/*``。只读接口（商品、分类、详情、导购、会话）与
交易写接口（购物车、订单）共用同一个 router，但写操作全部委托给
``shop/order_write.py``，不进入 ``toolkit``——工具层的只读断言因此保持不变。

所有商业值都带 ``is_mock``，响应顶层附 ``notice``，前端必须展示「演示数据」。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from ..shop import (accounts, aftersales, guide, identity, knowledge, leads,
                    order_write, routing, session, store, toolkit)
from .legacy import require_legacy

router = APIRouter(prefix="/api/shop", tags=["shop"])


def current_user_id(authorization: str | None = Header(None),
                    x_demo_user: str | None = Header(None,
                                                      alias="X-Demo-User")) -> str:
    """统一身份依赖：Bearer 优先，X-Demo-User 兜底。

    令牌存在但无效直接 401——不能悄悄回落到演示用户，否则用户会看到
    别人的购物车与订单。没带令牌时保持 P4 的演示身份行为，旧脚本零改动。
    """
    try:
        return accounts.resolve_identity(authorization, x_demo_user)["user_id"]
    except accounts.Unauthorized as exc:
        raise HTTPException(401, str(exc)) from exc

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
                 offset: int = Query(0, ge=0, le=1000000),
                 sort: str = Query("default", max_length=20)) -> dict:
    """分页商品列表（只读）。

    查询参数：
        category   品类 id，空串不限
        q          关键词：匹配型号/归一化型号/标题
        min_price  售价下限（元）
        max_price  售价上限（元）
        in_stock   True 只看有货，False 只看缺货，None 不过滤
        limit      每页条数，1–60
        offset     偏移量，用于分页
        sort       排序：default / sales / rating / price_asc / price_desc / new

    返回 {products, total, limit, offset, notice}；价格区间反序直接 400。
    """
    if min_price is not None and max_price is not None and min_price > max_price:
        raise HTTPException(400, "最低价不能高于最高价")
    return store.list_products(category, q, min_price, max_price, in_stock,
                               limit, offset, sort)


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


class CartItemIn(BaseModel):
    """加购入参：SKU 与数量（1–99，与购物车单行上限一致）。"""

    sku_id: int = Field(..., ge=1)
    quantity: int = Field(1, ge=1, le=99)


class CartQuantityIn(BaseModel):
    """改数量入参：0 表示删除；上限 99 防止误输入形成巨额订单。"""

    quantity: int = Field(..., ge=0, le=99)


class OrderIn(BaseModel):
    """下单入参：购物车令牌可放请求体，也可放 X-Cart-Token 请求头。

    address     手填地址（旧接口兼容）；为空时依次尝试 address_id、账户默认地址；
    address_id  收货地址簿里的地址 id（P9）；
    coupon_code 优惠券编码，空串表示不用券；
    payment_method / shipping_method  支付与配送方式，未知值回落到默认；
    remark      买家留言，最长 200 字。
    """

    cart_token: str | None = Field(None, max_length=80)
    address: dict | None = None
    address_id: int | None = Field(None, ge=1)
    coupon_code: str = Field("", max_length=60)
    payment_method: str = Field("wechat", max_length=20)
    shipping_method: str = Field("standard", max_length=20)
    remark: str = Field("", max_length=200)


class PayIn(BaseModel):
    """支付入参：方式与渠道都可空，空值沿用订单创建时记录的方式。"""

    method: str | None = Field(None, max_length=20)
    channel: str | None = Field(None, max_length=20)


@router.post("/guide", dependencies=[Depends(require_legacy)])
def guide_api(body: GuideIn) -> dict:
    """自然语言导购：解析需求 → 选候选 → 装配证据 → 生成带出处的回复。

    已废弃：前端入口已统一到 ``/api/shop/agent``（Agent 的 guide 域）。
    本接口只作深链、旧回归脚本与演示兼容保留，只修 bug，不再新增功能。

    extractor=llm 时先走模型抽取，任何失败自动退回规则，响应里的
    extractor 字段会标明实际来源，便于前端与评测核对。
    """
    return guide.guide(body.message, limit=body.limit, extractor=body.extractor)


@router.post("/knowledge", dependencies=[Depends(require_legacy)])
def knowledge_api(body: KnowledgeIn) -> dict:
    """说明书原文检索：只返回片段与出处，零命中时 sources 为空、由前端提示换个说法。

    已废弃：检索能力已通过 Agent 的 ``search_docs`` 工具暴露，本接口只作
    页面调试与旧脚本兼容保留，不再新增功能。
    """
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


@router.post("/sessions", status_code=201, dependencies=[Depends(require_legacy)])
def create_session_api(user_id: str = Depends(current_user_id)) -> dict:
    """新建导购会话，返回 session_id、初始状态与欢迎语。

    已废弃：多轮导购已由 Agent 的会话（``/api/shop/agent`` + checkpointer）取代，
    本接口只作深链与旧回归脚本兼容保留。

    身份来自 Bearer 令牌；离线脚本不带令牌时沿用 X-Demo-User 演示身份。
    """
    return session.create_session(user_id=user_id)


@router.get("/sessions/{session_id}", dependencies=[Depends(require_legacy)])
def get_session_api(session_id: str, user_id: str = Depends(current_user_id)) -> dict:
    """读取会话与最近消息；不属于当前身份时同样返回 404，避免泄露存在性。"""
    found = session.get_session(session_id, user_id=user_id)
    if found is None:
        raise HTTPException(404, "未找到这个会话")
    return found


@router.post("/sessions/{session_id}/messages",
             dependencies=[Depends(require_legacy)])
def session_message_api(session_id: str, body: SessionMessageIn,
                        user_id: str = Depends(current_user_id)) -> dict:
    """推进一轮多轮导购：继承上一轮约束 → 筛选/检索 → 结构化追问。

    已废弃：编排已由 Agent 的 ``plan_guide`` 循环取代，本接口只作深链与
    旧回归脚本兼容保留，不再新增功能。

    message 为空时 Pydantic 直接 422；会话不存在或不属于当前身份 404；
    未知抽取器 400。
    """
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
def me_api(user_id: str = Depends(current_user_id)) -> dict:
    """当前身份与演示档案；demo-guest 返回 profile=None（无档案）。"""
    return {"user_id": user_id, "profile": identity.profile(user_id),
            "users": [{key: user[key] for key in ("id", "name", "note")}
                      for user in identity.DEMO_USERS],
            "notice": store.DEMO_NOTICE}


# ------------------------------------------------------------
# P5 交易写接口（购物车 / 订单）
# ------------------------------------------------------------

def _raise_write_error(exc: Exception) -> None:
    """把 order_write 的领域异常翻译成 HTTP：找不到 404，其余用异常自带状态码。"""
    if isinstance(exc, LookupError):
        raise HTTPException(404, str(exc)) from exc
    status = getattr(exc, "status", 400)
    raise HTTPException(status, str(exc)) from exc


@router.get("/cart")
def cart_api(user_id: str = Depends(current_user_id),
             x_cart_token: str | None = Header(None, alias="X-Cart-Token")) -> dict:
    """读取当前身份的购物车；没有令牌返回空车，不创建数据库行。"""
    return order_write.get_cart(user_id, x_cart_token)


@router.post("/cart/items", status_code=201)
def cart_add_api(body: CartItemIn, user_id: str = Depends(current_user_id),
                 x_cart_token: str | None = Header(None, alias="X-Cart-Token")) -> dict:
    """加入购物车；首次调用会创建匿名购物车并在响应里返回 cart_token。"""
    try:
        return order_write.add_item(user_id, x_cart_token, body.sku_id, body.quantity)
    except (order_write.OrderError, LookupError) as exc:
        _raise_write_error(exc)


@router.patch("/cart/items/{item_id}")
def cart_update_api(item_id: int, body: CartQuantityIn,
                    user_id: str = Depends(current_user_id),
                    x_cart_token: str | None = Header(None, alias="X-Cart-Token")) -> dict:
    """修改条目数量；quantity=0 等价删除。"""
    try:
        return order_write.update_item(user_id, x_cart_token, item_id, body.quantity)
    except (order_write.OrderError, LookupError) as exc:
        _raise_write_error(exc)


@router.delete("/cart/items/{item_id}")
def cart_remove_api(item_id: int, user_id: str = Depends(current_user_id),
                    x_cart_token: str | None = Header(None, alias="X-Cart-Token")) -> dict:
    """删除条目；已不存在时按幂等返回当前购物车。"""
    try:
        return order_write.remove_item(user_id, x_cart_token, item_id)
    except (order_write.OrderError, LookupError) as exc:
        _raise_write_error(exc)


@router.delete("/cart")
def cart_clear_api(user_id: str = Depends(current_user_id),
                   x_cart_token: str | None = Header(None, alias="X-Cart-Token")) -> dict:
    """清空购物车条目，保留令牌本身。"""
    return order_write.clear_items(user_id, x_cart_token)


@router.post("/orders", status_code=201)
def order_create_api(body: OrderIn, user_id: str = Depends(current_user_id),
                     x_cart_token: str | None = Header(None, alias="X-Cart-Token")) -> dict:
    """从购物车下单：预留库存、写订单快照、清空已选购物车条目。

    幂等键为 (身份, 购物车令牌, 地址哈希)，5 分钟内连点只产生一笔订单。
    只结算勾选中的条目；地址优先级 address → address_id → 账户默认地址。
    """
    token = body.cart_token or x_cart_token
    try:
        return order_write.create_order(
            user_id, token, body.address, address_id=body.address_id,
            coupon_code=body.coupon_code, payment_method=body.payment_method,
            shipping_method=body.shipping_method, remark=body.remark)
    except (order_write.OrderError, LookupError) as exc:
        _raise_write_error(exc)


@router.get("/orders")
def orders_api(limit: int = Query(20, ge=1, le=50),
               offset: int = Query(0, ge=0),
               status: str = Query("", max_length=20),
               user_id: str = Depends(current_user_id)) -> dict:
    """当前身份订单列表；可按状态筛选；超时订单在读取前先惰性清理。"""
    return order_write.list_orders(user_id, limit=limit, offset=offset,
                                   status=status or None)


@router.get("/orders/{order_id}")
def order_detail_api(order_id: int, user_id: str = Depends(current_user_id)) -> dict:
    """订单详情；不属于当前身份返回 404，不泄露存在性。"""
    found = order_write.get_order(user_id, order_id)
    if found is None:
        raise HTTPException(404, "订单不存在")
    return found


@router.post("/orders/{order_id}/pay")
def order_pay_api(order_id: int, body: PayIn | None = None,
                  user_id: str = Depends(current_user_id)) -> dict:
    """支付：created → paid，预留转实扣；方式为空沿用下单时选择。"""
    try:
        return order_write.pay_order(user_id, order_id,
                                     method=body.method if body else None,
                                     channel=body.channel if body else None)
    except (order_write.OrderError, LookupError) as exc:
        _raise_write_error(exc)


@router.post("/orders/{order_id}/cancel")
def order_cancel_api(order_id: int, user_id: str = Depends(current_user_id)) -> dict:
    """取消未支付订单并释放预留与优惠券；已支付订单请走退款。"""
    try:
        return order_write.cancel_order(user_id, order_id)
    except (order_write.OrderError, LookupError) as exc:
        _raise_write_error(exc)


# ------------------------------------------------------------
# P6 售后（红线 / 排障 / 报修）
# ------------------------------------------------------------

class AftersalesMessageIn(BaseModel):
    """售后单轮入参。

    message  用户原话，1–500 字；
    mode     rule（默认）= 原文步骤；llm = 模型从原文里挑选并改写，
             校验不过自动回退原文。红线分支不受 mode 影响，永不调模型。

    红线在服务层最先检查，本模型不做关键词校验——把安全判断放在
    Pydantic 里会让「哪些词算危险」散落在协议层。
    """

    message: str = Field(..., min_length=1, max_length=500)
    mode: Literal["rule", "llm"] = "rule"


class ServiceOrderIn(BaseModel):
    """报修确认入参。

    session_id  售后会话 id；
    confirmed   必须为 True。docs/24 §3.4 要求显式确认字段，
                不接受「会话里说过」这种隐式判断；默认 False 让漏传
                的调用直接失败，而不是悄悄写一张工单。
    """

    session_id: str = Field(..., min_length=1, max_length=80)
    confirmed: bool = False


@router.get("/route", dependencies=[Depends(require_legacy)])
def route_api(q: str = Query(..., min_length=1, max_length=500)) -> dict:
    """三流分派：shopping / aftersales / qa，供售后入口与排查使用。"""
    return {"query": q, **routing.classify(q)}


@router.post("/aftersales/sessions", status_code=201,
             dependencies=[Depends(require_legacy)])
def aftersales_create_api(user_id: str = Depends(current_user_id)) -> dict:
    """新建售后会话：返回 session_id、欢迎语与名下设备。

    已废弃：售后入口已统一到 ``/api/shop/agent``（service 域）。本接口保留
    为确定性排障的兼容入口，同时作为 Agent ``fallback`` 节点的降级实现参照；
    只修 bug，不再新增功能。
    """
    return aftersales.create_session(user_id)


@router.get("/aftersales/sessions/{session_id}",
            dependencies=[Depends(require_legacy)])
def aftersales_session_api(session_id: str,
                           user_id: str = Depends(current_user_id)) -> dict:
    """读取售后会话与最近消息；不属于当前身份返回 404。"""
    found = aftersales.get_session(session_id, user_id)
    if found is None:
        raise HTTPException(404, "未找到这个售后会话")
    return found


@router.post("/aftersales/sessions/{session_id}/messages",
             dependencies=[Depends(require_legacy)])
def aftersales_message_api(session_id: str, body: AftersalesMessageIn,
                           user_id: str = Depends(current_user_id)) -> dict:
    """推进一轮售后对话。

    已废弃：售后入口已统一到 ``/api/shop/agent``（service 域）。本接口保留
    为确定性排障的兼容入口，同时作为 Agent ``fallback`` 节点的降级实现参照；
    只修 bug，不再新增功能。

    执行顺序固定：红线 → 设备确认 → 检索排障 → 报修草稿。
    红线命中时不会返回任何步骤或出处，也不会写 svc_order；
    body.mode=llm 只影响排障步骤的改写，红线判断永远先于模型调用。
    """
    try:
        result = aftersales.handle_message(session_id, user_id, body.message,
                                           body.mode)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if result is None:
        raise HTTPException(404, "未找到这个售后会话")
    return result


@router.post("/service-orders")
def service_order_api(body: ServiceOrderIn,
                      user_id: str = Depends(current_user_id)) -> dict:
    """用户显式确认后写维修工单；重复确认幂等返回同一张工单。"""
    try:
        return aftersales.confirm_report(body.session_id, user_id, body.confirmed)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except aftersales.ConfirmationRequired as exc:
        raise HTTPException(400, str(exc)) from exc
    except aftersales.TicketStateError as exc:
        raise HTTPException(409, str(exc)) from exc


# ------------------------------------------------------------
# P7 线下导流（门店匹配 / 到店留资 / 只读工作台）
# ------------------------------------------------------------

class LeadIn(BaseModel):
    """留资入参。

    city            城市，必须是有门店的城市（后端校验）；
    phone           可选，空串时按固定规则生成可复现的 mock 号码；
    category_id     可选，意向品类；
    source_session  可选，来源会话 id（导购/售后），用于回溯「从哪句话来的」；
    name            可选，空串时回落为「演示访客」。
    """

    city: str = Field(..., min_length=1, max_length=20)
    phone: str = Field("", max_length=20)
    category_id: str = Field("", max_length=60)
    source_session: str = Field("", max_length=80)
    name: str = Field("", max_length=40)


@router.get("/stores")
def stores_api(city: str = Query("", max_length=20),
               category_id: str = Query("", max_length=60),
               limit: int = Query(5, ge=1, le=20)) -> dict:
    """按城市匹配门店（不做定位），同时返回可选城市列表。

    city 为空时只返回城市列表与空门店数组，前端先让用户选城市。
    """
    city = city.strip()
    matched = leads.match_stores(city, category_id, limit=limit) if city else []
    return {"city": city, "cities": leads.cities(), "stores": matched,
            "notice": store.DEMO_NOTICE}


@router.post("/leads", status_code=201)
def create_lead_api(body: LeadIn, user_id: str = Depends(current_user_id)) -> dict:
    """写一张演示留资单；城市/手机号/品类校验失败返回 400。"""
    try:
        return leads.create_lead(user_id, body.city, phone=body.phone,
                                 category_id=body.category_id,
                                 source_session=body.source_session,
                                 name=body.name)
    except leads.LeadError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/admin/leads")
def admin_leads_api(city: str = Query("", max_length=20),
                    limit: int = Query(50, ge=1, le=200),
                    offset: int = Query(0, ge=0, le=1000000)) -> dict:
    """只读留资工作台：手机号脱敏，不做鉴权（演示用）。"""
    return leads.list_leads(city=city.strip(), limit=limit, offset=offset)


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
