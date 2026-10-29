"""商业域领域模型（P1 范围）。

只建模本阶段真正读写、并有明确语义约束的实体；
购物车/订单/CRM/会话目前只有表结构，等对应 Phase 接入时再补模型，
避免先写一堆没有调用方的空壳。

所有 mock 实体都带 ``is_mock``：渲染层必须据此显示「演示数据」。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

PRICE_SOURCES = ("mined", "mock")
SKU_STATUSES = ("on_sale", "off_shelf")
PROMOTION_KINDS = ("discount", "threshold", "coupon")


@dataclass(slots=True)
class Sku:
    """一个产品的可售投影。价格可能来自真实挖掘或 mock 种子。"""

    product_id: int
    category_id: str
    sku_code: str
    title: str
    list_price: Decimal
    sale_price: Decimal
    price_source: str = "mock"
    is_mock: bool = True
    status: str = "on_sale"
    image_url: str | None = None

    def __post_init__(self) -> None:
        if self.price_source not in PRICE_SOURCES:
            raise ValueError(f"未知价格来源：{self.price_source}")
        if self.status not in SKU_STATUSES:
            raise ValueError(f"未知 SKU 状态：{self.status}")
        if self.sale_price < 0 or self.list_price < self.sale_price:
            raise ValueError("价格必须满足 0 <= sale_price <= list_price")


@dataclass(slots=True)
class InventoryRecord:
    sku_code: str
    region: str
    quantity: int
    is_mock: bool = True

    def __post_init__(self) -> None:
        if self.quantity < 0:
            raise ValueError("库存不能为负")


@dataclass(slots=True)
class Promotion:
    code: str
    title: str
    kind: str
    amount: Decimal
    starts_at: datetime
    ends_at: datetime
    category_id: str | None = None
    sku_code: str | None = None
    threshold: Decimal | None = None
    is_mock: bool = True

    def __post_init__(self) -> None:
        if self.kind not in PROMOTION_KINDS:
            raise ValueError(f"未知促销类型：{self.kind}")
        if self.ends_at <= self.starts_at:
            raise ValueError("促销结束时间必须晚于开始时间")
        if not self.category_id and not self.sku_code:
            raise ValueError("促销必须限定品类或 SKU")


@dataclass(slots=True)
class Store:
    name: str
    city: str
    district: str
    address: str
    phone: str
    lat: float | None = None
    lng: float | None = None
    categories: list[str] = field(default_factory=list)
    is_mock: bool = True
