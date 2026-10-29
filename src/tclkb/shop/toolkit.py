"""导购工具层（P3-B1）：一份实现，多处调用。

设计约束：
    · 工具入参用 Pydantic 校验，schema 可直接交给 LLM / MCP；
    · 工具只返回数据库和索引里的事实，不生成文案、不猜参数；
    · 自然语言导购（``guide.py``）与工具层共用 ``guide.select_candidates``，
      不存在「页面一套逻辑、Agent 另一套逻辑」。

当前工具：
    search_products   结构化筛选（品类/预算/库存/槽位/能效）
    get_product       单个商品的详情、参数与出处
    compare_products  同品类多型号逐项对比，差异项与缺失项都标出来
    search_docs       说明书/故障原文检索

不引入 LangChain 之类的编排框架：这里只有四个纯函数和一张注册表，
参数校验、证据出处、拒答边界都能在代码里逐行看懂。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Literal

from pydantic import BaseModel, Field, model_validator

from . import guide, knowledge, store

CategoryId = Literal["tv", "refrigerator", "air_conditioner", "washer", "monitor"]
SlotKind = Literal["screen_size_in", "monitor_size_in", "volume_l", "cooling_w", "wash_kg"]


# ------------------------------------------------------------
# 工具入参
# ------------------------------------------------------------

class SlotIn(BaseModel):
    kind: SlotKind
    value: float = Field(..., gt=0)


class SearchProductsIn(BaseModel):
    category_id: CategoryId
    budget_min: float | None = Field(None, ge=0)
    budget_max: float | None = Field(None, ge=0)
    in_stock: bool = False
    slots: list[SlotIn] = Field(default_factory=list, max_length=3)
    energy_level: Literal["一级", "二级", "三级"] | None = None
    limit: int = Field(3, ge=1, le=6)

    @model_validator(mode="after")
    def _budget_order(self) -> "SearchProductsIn":
        if (self.budget_min is not None and self.budget_max is not None
                and self.budget_min > self.budget_max):
            raise ValueError("budget_min 不能大于 budget_max")
        return self


class GetProductIn(BaseModel):
    product_id: int = Field(..., gt=0)


class CompareProductsIn(BaseModel):
    product_ids: list[int] = Field(..., min_length=2, max_length=4)


class SearchDocsIn(BaseModel):
    query: str = Field(..., min_length=1, max_length=500)
    category_id: str = Field("", max_length=60)
    top_k: int = Field(3, ge=1, le=8)


# ------------------------------------------------------------
# 工具实现
# ------------------------------------------------------------

def _constraints(args: SearchProductsIn) -> guide.Constraints:
    """把结构化入参装成与自然语言抽取相同的约束对象。"""
    name = next((c["name"] for c in store.categories() if c["id"] == args.category_id),
                args.category_id)
    return guide.Constraints(
        message="",
        category=args.category_id,
        category_name=name,
        budget_min=args.budget_min,
        budget_max=args.budget_max,
        slots=[guide.Slot(kind=slot.kind, value=slot.value, raw=f"{slot.value:g}")
               for slot in args.slots],
        energy_level=args.energy_level,
        in_stock=args.in_stock,
    )


def _search_products(args: SearchProductsIn) -> dict:
    constraints = _constraints(args)
    selection = guide.select_candidates(constraints, args.limit)
    candidates = selection["candidates"]
    total = selection["total_in_category"]
    return {
        "category_id": args.category_id,
        "summary": constraints.summary(),
        "total_in_category": total,
        "matched": len(candidates),
        "refused": not candidates,
        "candidates": candidates,
        "relaxations": [] if candidates else guide.relaxations_for(constraints, total),
        "notice": store.DEMO_NOTICE,
    }


def _get_product(args: GetProductIn) -> dict:
    detail = store.product_detail(args.product_id)
    if detail is None:
        return {"found": False, "reason": "not_found", "product_id": args.product_id}
    return {"found": True, **detail}


def _param_source(param: dict) -> dict:
    return {"doc_title": param.get("doc_title"), "page": param.get("page"),
            "open_url": param.get("open_url")}


def _price_cell(sku: dict) -> dict:
    return {"value": f"¥{sku['price']['sale']:,.0f}", "source": None, "missing": False}


def _stock_cell(sku: dict) -> dict:
    value = (f"{sku['stock']['available']} 件" if sku["stock"]["in_stock"] else "暂时缺货")
    return {"value": value, "source": None, "missing": False}


def _compare_products(args: CompareProductsIn) -> dict:
    details: list[dict] = []
    missing: list[int] = []
    for product_id in args.product_ids:
        detail = store.product_detail(product_id)
        if detail is None:
            missing.append(product_id)
        else:
            details.append(detail)
    if missing:
        return {"found": False, "reason": "not_found", "missing": missing,
                "message": "有商品不在售或不存在，无法对比"}

    categories = sorted({detail["sku"]["category_id"] for detail in details})
    if len(categories) > 1:
        return {"found": False, "reason": "cross_category", "categories": categories,
                "message": "只支持同品类对比，跨品类参数没有可比性"}

    category = categories[0]
    products = [{
        "product_id": detail["sku"]["product_id"],
        "sku_id": detail["sku"]["sku_id"],
        "model": detail["sku"]["model"],
        "title": detail["sku"]["title"],
        "price": detail["sku"]["price"],
        "stock": detail["sku"]["stock"],
        "image_url": detail["sku"].get("image_url"),
    } for detail in details]

    rows: list[dict] = [
        {"kind": "price", "key": "sale_price", "name": "演示价", "unit": "",
         "cells": [_price_cell(detail["sku"]) for detail in details], "diff": True},
        {"kind": "stock", "key": "available", "name": "演示库存", "unit": "",
         "cells": [_stock_cell(detail["sku"]) for detail in details], "diff": True},
    ]

    maps = [{p["key"]: p for p in (detail["product"].get("parameters") or [])}
            for detail in details]

    def _name(key: str) -> str:
        for mapping in maps:
            param = mapping.get(key)
            if param and param.get("name"):
                return param["name"]
        return key

    keys = [key for key in guide.CATEGORY_PRIORITY.get(category, ())
            if any(key in mapping for mapping in maps)]
    rest = sorted({key for mapping in maps for key in mapping} - set(keys),
                  key=lambda key: (_name(key), key))
    keys.extend(rest)

    for key in keys:
        cells: list[dict] = []
        unit = ""
        for mapping in maps:
            param = mapping.get(key)
            if param and guide.meaningful(param):
                unit = unit or (param.get("unit") or "")
                cells.append({"value": param.get("value"), "source": _param_source(param),
                              "missing": False})
            else:
                cells.append({"value": "暂未收录", "source": None, "missing": True})
        present = [cell["value"] for cell in cells if not cell["missing"]]
        rows.append({
            "kind": "parameter", "key": key, "name": _name(key), "unit": unit,
            "cells": cells,
            "diff": len(set(present)) > 1 or (0 < len(present) < len(cells)),
        })

    return {
        "found": True,
        "category_id": category,
        "products": products,
        "rows": rows,
        "diff_keys": [row["key"] for row in rows if row["diff"]],
        "missing_note": "「暂未收录」表示参数表没有该项，不代表不支持",
        "notice": store.DEMO_NOTICE,
    }


def _search_docs(args: SearchDocsIn) -> dict:
    sources = knowledge.search_docs(args.query, args.category_id, args.top_k)
    return {
        "query": args.query,
        "category_id": args.category_id,
        "sources": sources,
        "total": len(sources),
        "refused": not sources,
        "notice": "原文检索，未做生成式改写",
    }


# ------------------------------------------------------------
# 注册表
# ------------------------------------------------------------

@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    args_model: type[BaseModel]
    fn: Callable[[BaseModel], dict]

    def schema(self) -> dict:
        return {"name": self.name, "description": self.description,
                "input_schema": self.args_model.model_json_schema()}


TOOLS: dict[str, Tool] = {tool.name: tool for tool in (
    Tool(
        "search_products",
        "按品类、预算、库存、尺寸/容量/匹数/公斤、能效筛选在售商品；"
        "返回候选及其参数与出处，无候选时给放宽建议。",
        SearchProductsIn,
        _search_products,
    ),
    Tool(
        "get_product",
        "读取单个商品的详情：演示价、库存、促销、全部参数及其文档页码与链接。",
        GetProductIn,
        _get_product,
    ),
    Tool(
        "compare_products",
        "同品类 2–4 个型号逐项对比；差异项与「暂未收录」都显式标注，并保留出处。",
        CompareProductsIn,
        _compare_products,
    ),
    Tool(
        "search_docs",
        "在产品说明书里检索故障、操作、保养等原文；返回片段、文档名、页码与链接。",
        SearchDocsIn,
        _search_docs,
    ),
)}


def schemas() -> list[dict]:
    """给 LLM（function calling）或 MCP 客户端看的工具清单。"""
    return [tool.schema() for tool in TOOLS.values()]


def run_tool(name: str, payload: dict) -> dict:
    """按名字调用工具；入参先过 Pydantic，未知工具直接报错。"""
    tool = TOOLS.get(name)
    if tool is None:
        raise KeyError(f"未知工具：{name}")
    return tool.fn(tool.args_model.model_validate(payload))
