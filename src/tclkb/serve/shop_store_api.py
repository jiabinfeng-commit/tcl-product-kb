"""商城增强 API：账户、地址、收藏、优惠券、评价、物流与首页（P9）。

挂载点与 ``shop_api.py`` 相同（``/api/shop``），但职责分离：
- 本文件只放 P9 新增的「成熟电商」能力；
- 原有商品/导购/售后/交易基础接口保持不动，避免破坏 P1–P8 回归。

身份解析
--------
优先 ``Authorization: Bearer <token>``；没有令牌时回落到 ``X-Demo-User``，
因此离线回归脚本不带令牌仍可按演示身份运行。令牌存在但无效时返回 401，
不会悄悄换成另一个用户。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from pydantic import BaseModel, Field

from ..shop import accounts, order_write, store, storefront

router = APIRouter(prefix="/api/shop", tags=["shop-store"])


# ============================================================
# 身份依赖
# ============================================================

def current_identity(authorization: str | None = Header(None),
                     x_demo_user: str | None = Header(None,
                                                       alias="X-Demo-User")) -> dict:
    """解析当前身份；令牌无效时 401，其余情况返回 user_id / user。"""
    try:
        return accounts.resolve_identity(authorization, x_demo_user)
    except accounts.Unauthorized as exc:
        raise HTTPException(401, str(exc)) from exc


def require_account(who: dict = Depends(current_identity)) -> dict:
    """需要账户的能力（地址/收藏/券/评价）：没有 shop_user 时要求登录。"""
    if not who.get("user"):
        raise HTTPException(401, "请先登录")
    return who


def _translate(exc: Exception) -> None:
    """把领域异常翻译成 HTTP：找不到 404，其余用异常自带状态码。"""
    if isinstance(exc, LookupError):
        raise HTTPException(404, str(exc)) from exc
    raise HTTPException(getattr(exc, "status", 400), str(exc)) from exc


# ============================================================
# 首页与商品内容
# ============================================================

@router.get("/home")
def home_api() -> dict:
    """首页聚合：横幅、品类、推荐、限时优惠、高分与新品。"""
    return storefront.home_feed()


@router.get("/products/{product_id}/reviews")
def product_reviews_api(product_id: int,
                        page: int = Query(1, ge=1),
                        size: int = Query(6, ge=1, le=30),
                        rating: int | None = Query(None, ge=1, le=5)) -> dict:
    """商品评价分页；rating 可选，用于只看某一星级。"""
    return storefront.reviews(product_id, page, size, rating)


class ReviewIn(BaseModel):
    """真实购买评价入参。"""

    product_id: int = Field(..., ge=1)
    order_id: int = Field(..., ge=1)
    rating: int = Field(..., ge=1, le=5)
    content: str = Field(..., min_length=1, max_length=500)
    anonymous: bool = False


@router.post("/reviews", status_code=201)
def create_review_api(body: ReviewIn, who: dict = Depends(require_account)) -> dict:
    """提交评价：必须已完成订单且包含该商品；重复提交幂等。"""
    try:
        return storefront.add_review(who["user_id"], body.product_id, body.order_id,
                                     body.rating, body.content, body.anonymous)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


# ============================================================
# 账户
# ============================================================

class RegisterIn(BaseModel):
    """注册入参：手机号、密码与可选昵称。"""

    phone: str = Field(..., min_length=11, max_length=11)
    password: str = Field(..., min_length=6, max_length=64)
    nickname: str = Field("", max_length=20)


class LoginIn(BaseModel):
    """登录入参。"""

    phone: str = Field(..., min_length=11, max_length=11)
    password: str = Field(..., min_length=1, max_length=64)


class ProfileIn(BaseModel):
    """资料修改：只允许昵称与头像种子。"""

    nickname: str | None = Field(None, max_length=20)
    avatar_seed: str | None = Field(None, max_length=20)


@router.post("/auth/register", status_code=201)
def register_api(body: RegisterIn) -> dict:
    """注册并直接登录，返回 token 与用户对象。"""
    try:
        user = accounts.register(body.phone, body.password, body.nickname)
        token, _ = accounts.login(body.phone, body.password)
    except accounts.AuthError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    return {"token": token, "user": user}


@router.post("/auth/login")
def login_api(body: LoginIn) -> dict:
    """手机号 + 密码登录。"""
    try:
        token, user = accounts.login(body.phone, body.password)
    except accounts.AuthError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    return {"token": token, "user": user}


@router.post("/auth/logout")
def logout_api(authorization: str | None = Header(None)) -> dict:
    """注销当前令牌；重复注销幂等。"""
    accounts.logout(accounts.bearer_token(authorization))
    return {"ok": True}


@router.get("/auth/me")
def me_store_api(who: dict = Depends(current_identity)) -> dict:
    """当前登录用户；未登录时 authenticated=False。"""
    return {"authenticated": who["authenticated"], "user": who.get("user"),
            "user_id": who["user_id"]}


@router.patch("/auth/me")
def update_me_api(body: ProfileIn, who: dict = Depends(require_account)) -> dict:
    """修改昵称/头像种子。"""
    try:
        return accounts.update_profile(who["user_id"], body.nickname, body.avatar_seed)
    except accounts.AuthError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


# ============================================================
# 收货地址
# ============================================================

class AddressIn(BaseModel):
    """新增地址入参。"""

    receiver: str = Field(..., min_length=1, max_length=30)
    phone: str = Field(..., min_length=11, max_length=11)
    province: str = Field("", max_length=30)
    city: str = Field("", max_length=30)
    district: str = Field("", max_length=30)
    detail: str = Field(..., min_length=1, max_length=120)
    tag: str = Field("家", max_length=6)
    is_default: bool = False


class AddressPatch(BaseModel):
    """修改地址：所有字段可选，空值表示不改。"""

    receiver: str | None = Field(None, max_length=30)
    phone: str | None = Field(None, max_length=11)
    province: str | None = Field(None, max_length=30)
    city: str | None = Field(None, max_length=30)
    district: str | None = Field(None, max_length=30)
    detail: str | None = Field(None, max_length=120)
    tag: str | None = Field(None, max_length=6)
    is_default: bool | None = None


@router.get("/addresses")
def addresses_api(who: dict = Depends(require_account)) -> dict:
    """地址簿，默认地址在前。"""
    return {"addresses": accounts.list_addresses(who["user_id"])}


@router.post("/addresses", status_code=201)
def create_address_api(body: AddressIn, who: dict = Depends(require_account)) -> dict:
    """新增地址；第一条自动设为默认。"""
    try:
        return accounts.create_address(who["user_id"], body.receiver, body.phone,
                                       body.province, body.city, body.district,
                                       body.detail, body.tag, body.is_default)
    except accounts.AuthError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@router.patch("/addresses/{address_id}")
def update_address_api(address_id: int, body: AddressPatch,
                       who: dict = Depends(require_account)) -> dict:
    """修改地址；设为默认时自动取消其他默认。"""
    try:
        return accounts.update_address(who["user_id"], address_id,
                                       **body.model_dump(exclude_unset=True))
    except accounts.AuthError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.delete("/addresses/{address_id}")
def delete_address_api(address_id: int, who: dict = Depends(require_account)) -> dict:
    """删除地址；删掉默认地址后自动补一个。"""
    accounts.delete_address(who["user_id"], address_id)
    return {"ok": True, "addresses": accounts.list_addresses(who["user_id"])}


# ============================================================
# 收藏
# ============================================================

@router.get("/favorites")
def favorites_api(who: dict = Depends(require_account)) -> dict:
    """收藏列表。"""
    return accounts.list_favorites(who["user_id"])


@router.post("/favorites/{product_id}")
def favorite_add_api(product_id: int, who: dict = Depends(require_account)) -> dict:
    """收藏商品（幂等切换）。"""
    try:
        return accounts.toggle_favorite(who["user_id"], product_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.delete("/favorites/{product_id}")
def favorite_remove_api(product_id: int, who: dict = Depends(require_account)) -> dict:
    """取消收藏（幂等切换）。"""
    return accounts.toggle_favorite(who["user_id"], product_id)


# ============================================================
# 优惠券
# ============================================================

@router.get("/coupons")
def coupons_api(who: dict = Depends(require_account)) -> dict:
    """可领取优惠券 + 我的卡包。"""
    return {"available": accounts.available_coupons(who["user_id"]),
            "mine": accounts.my_coupons(who["user_id"])}


@router.get("/coupons/mine")
def my_coupons_api(who: dict = Depends(require_account)) -> dict:
    """我的卡包。"""
    return {"coupons": accounts.my_coupons(who["user_id"])}


@router.post("/coupons/{code}/claim", status_code=201)
def claim_coupon_api(code: str, who: dict = Depends(require_account)) -> dict:
    """领取优惠券；重复领取幂等。"""
    try:
        return accounts.claim_coupon(who["user_id"], code)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc


# ============================================================
# 购物车：勾选与合并
# ============================================================

class SelectIn(BaseModel):
    """勾选状态变更。"""

    selected: bool = True


class MergeCartIn(BaseModel):
    """登录后合并游客购物车。"""

    cart_token: str = Field("", max_length=80)


@router.patch("/cart/items/{item_id}/select")
def cart_select_api(item_id: int, body: SelectIn, who: dict = Depends(current_identity),
                    x_cart_token: str | None = Header(None,
                                                      alias="X-Cart-Token")) -> dict:
    """勾选/取消勾选单个购物车条目。"""
    try:
        return order_write.set_selected(who["user_id"], x_cart_token, item_id,
                                        body.selected)
    except (order_write.OrderError, LookupError) as exc:
        _translate(exc)


@router.post("/cart/select-all")
def cart_select_all_api(body: SelectIn, who: dict = Depends(current_identity),
                        x_cart_token: str | None = Header(None,
                                                          alias="X-Cart-Token")) -> dict:
    """全选/全不选。"""
    try:
        return order_write.select_all(who["user_id"], x_cart_token, body.selected)
    except (order_write.OrderError, LookupError) as exc:
        _translate(exc)


@router.post("/cart/merge")
def cart_merge_api(body: MergeCartIn, who: dict = Depends(require_account)) -> dict:
    """登录后把游客购物车并入账户；返回新的购物车令牌。"""
    return accounts.merge_guest_cart(who["user_id"], body.cart_token)


@router.get("/checkout/summary")
def checkout_summary_api(address_id: int | None = Query(None, ge=1),
                         coupon_code: str = Query("", max_length=60),
                         shipping_method: str = Query("standard", max_length=20),
                         who: dict = Depends(current_identity),
                         x_cart_token: str | None = Header(None,
                                                           alias="X-Cart-Token")) -> dict:
    """结算页金额预览：小计、运费、优惠券、应付总额。"""
    payload = order_write.get_cart(who["user_id"], x_cart_token)
    items = [item for item in payload["items"] if item["selected"]]
    subtotal = round(sum(item["line_total"] for item in items), 2)
    fee = order_write.shipping_fee(subtotal, shipping_method)
    category_ids = {item["category_id"] for item in items}
    coupon = accounts.coupon_discount(who["user_id"], coupon_code, subtotal,
                                      category_ids)
    discount = float(coupon.get("amount", 0)) if coupon.get("ok") else 0.0
    address = None
    if address_id:
        addresses = accounts.list_addresses(who["user_id"])
        address = next((item for item in addresses if item["id"] == address_id), None)
    if address is None:
        address = accounts.default_address(who["user_id"])
    return {
        "items": items,
        "item_count": sum(item["quantity"] for item in items),
        "subtotal": subtotal,
        "shipping_method": shipping_method,
        "shipping_fee": fee,
        "coupon": coupon,
        "discount": discount,
        "total": round(max(0.0, subtotal + fee - discount), 2),
        "address": address,
        "addresses": accounts.list_addresses(who["user_id"]),
        "coupons": [c for c in accounts.my_coupons(who["user_id"])
                    if c["status"] == "unused"],
        "payment_methods": [{"value": key, "label": value}
                            for key, value in order_write.PAYMENT_METHODS.items()],
        "shipping_methods": [
            {"value": key, "label": value["name"], "fee": value["fee"],
             "free_over": value["free_over"]}
            for key, value in order_write.SHIPPING_METHODS.items()
        ],
    }


# ============================================================
# 物流、发货提醒、确认收货、退款
# ============================================================

@router.get("/orders/{order_id}/logistics")
def order_logistics_api(order_id: int, who: dict = Depends(current_identity)) -> dict:
    """订单物流轨迹。"""
    found = order_write.order_logistics(who["user_id"], order_id)
    if found is None:
        raise HTTPException(404, "订单不存在")
    return found


@router.post("/orders/{order_id}/ship")
def order_ship_api(order_id: int, who: dict = Depends(current_identity)) -> dict:
    """提醒发货（演示环境直接生成物流单）；只为待发货订单服务。"""
    try:
        return order_write.ship_order(who["user_id"], order_id)
    except (order_write.OrderError, LookupError) as exc:
        _translate(exc)


@router.post("/orders/{order_id}/confirm")
def order_confirm_api(order_id: int, who: dict = Depends(current_identity)) -> dict:
    """确认收货：待收货 → 已完成。"""
    try:
        return order_write.confirm_order(who["user_id"], order_id)
    except (order_write.OrderError, LookupError) as exc:
        _translate(exc)


class RefundIn(BaseModel):
    """退款原因，可空。"""

    reason: str = Field("", max_length=200)


@router.post("/orders/{order_id}/refund")
def order_refund_api(order_id: int, body: RefundIn,
                     who: dict = Depends(current_identity)) -> dict:
    """申请退款：已付款/已发货订单即时原路退回。"""
    try:
        return order_write.refund_order(who["user_id"], order_id, body.reason)
    except (order_write.OrderError, LookupError) as exc:
        _translate(exc)


# ============================================================
# 商品渲染图
# ============================================================

@router.get("/render/{filename}")
def render_api(filename: str, v: int = Query(0, ge=0, le=2)) -> Response:
    """动态 SVG 商品图：``/{product_id}.svg?v=0|1|2``。

    只接受纯数字文件名，避免把任意字符串带进查询与 SVG 输出。
    """
    if not filename.endswith(".svg"):
        raise HTTPException(404, "未找到这张商品图")
    raw = filename[:-4]
    if not raw.isdigit():
        raise HTTPException(404, "未找到这张商品图")
    svg = storefront.render_svg(int(raw), v)
    if svg is None:
        raise HTTPException(404, "未找到这张商品图")
    return Response(content=svg, media_type="image/svg+xml",
                    headers={"Cache-Control": "public, max-age=86400"})
