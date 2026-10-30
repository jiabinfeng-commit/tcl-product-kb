"""导购工具层（P3-B1）：一份实现，多处调用。

三条调用路径最终都落到这里：
    · HTTP 导购（``shop_api.guide_api``）→ ``guide.guide`` → 本模块的筛选逻辑；
    · 结构化工具调用（``/api/shop/compare``、MCP）→ ``run_tool``；
    · 测试直接调 ``run_tool`` 核对事实。

设计约束：
    · 工具入参用 Pydantic 校验，schema 可直接交给 LLM / MCP 客户端；
    · 工具只返回数据库和索引里的事实，不生成文案、不猜参数；
    · 自然语言导购与工具层共用 ``guide.select_candidates``，
      不存在「页面一套逻辑、Agent 另一套逻辑」。

当前工具：
    search_products   结构化筛选（品类/预算/库存/槽位/能效）
    get_product       单个商品的详情、参数与出处
    compare_products  同品类多型号逐项对比，差异项与缺失项都标出来
    search_docs       说明书/故障原文检索

与 Agent 的关系（P10 起）：
    本模块仍是**唯一的工具实现**，不放模型、不放循环。``agent/tools.py``
    把它包装成 LangChain 工具（统一返回信封、品类别名归一、型号换 id），
    再由 ``agent/graph.py`` 的 LangGraph 图决定「什么时候调哪一个」。
    这样拆分的原因：工具是事实边界，必须能被离线测试逐行看懂；
    编排是决策层，交给图以后，加新工具不用改流程代码。
    （旧版本这里写着「不用 LangChain」，那个理由只对工具层成立，
    对决策层不成立，已在 docs/31 §二 记录。）
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Callable, Literal

import yaml
from pydantic import BaseModel, Field, model_validator

from . import guide, knowledge, store

CONFIG_DIR = Path(__file__).resolve().parents[3] / "config" / "categories"


@lru_cache(maxsize=1)
def category_ids() -> tuple[str, ...]:
    """从 config/categories/*.yaml 读出品类 id。

    为什么不再手写：P4 之前这里硬编码 5 个，配置已经有 6 个
    （smart_lock），工具层调 smart_lock 会被 Pydantic 直接拒绝。
    改成配置驱动后，加品类只需要加 yaml，符合 docs/16 的承诺。
    """
    ids: list[str] = []
    for path in sorted(CONFIG_DIR.glob("*.yaml")):
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except Exception:  # noqa: BLE001 - 单个坏配置不影响其他品类
            continue
        value = str(data.get("id") or "").strip()
        if value and value not in ids:
            ids.append(value)
    # 配置目录缺失时保留最小可用集合，避免服务因文件问题起不来。
    return tuple(ids) or ("tv", "refrigerator", "air_conditioner", "washer", "monitor")


# 支持的品类与槽位类型。用 Literal 而不是 str：
# 非法值在 Pydantic 层就被拒绝，MCP 客户端还能直接看到枚举。
CategoryId = Literal[tuple(category_ids())]
SlotKind = Literal["screen_size_in", "monitor_size_in", "volume_l", "cooling_w", "wash_kg"]


# ------------------------------------------------------------
# 工具入参
# ------------------------------------------------------------

class SlotIn(BaseModel):
    """结构化槽位入参：kind 决定查哪个参数，value 是归一化后的数值。

    kind   screen_size_in / monitor_size_in / volume_l / cooling_w / wash_kg
    value  必须 > 0。匹数请先换算成 W（3 匹 = 7200），不要直接传 3。
    """

    kind: SlotKind = Field(..., description="槽位类型：尺寸/容量/制冷量/公斤")
    value: float = Field(..., gt=0, description="归一化数值；匹数先换算成 W")


class SearchProductsIn(BaseModel):
    """search_products 的入参。

    字段：
        category_id  品类 id，必填；
        budget_min   预算下限（元），可空；
        budget_max   预算上限（元），可空；与 min 同时存在时不能反序；
        in_stock     只看有货；
        slots        最多 3 个槽位，同一 kind 不建议重复；
        energy_level 能效等级，枚举「一级/二级/三级」；
        limit        返回候选数，1–6。
    """

    category_id: CategoryId = Field(..., description="品类 id")
    budget_min: float | None = Field(None, ge=0, description="预算下限（元）")
    budget_max: float | None = Field(None, ge=0, description="预算上限（元）")
    in_stock: bool = Field(False, description="只看有货")
    slots: list[SlotIn] = Field(default_factory=list, max_length=3,
                                description="尺寸/容量/制冷量/公斤，最多 3 个")
    energy_level: Literal["一级", "二级", "三级"] | None = Field(
        None, description="能效等级")
    limit: int = Field(3, ge=1, le=6, description="返回候选数")

    @model_validator(mode="after")
    def _budget_order(self) -> "SearchProductsIn":
        """预算区间顺序校验：min > max 直接判非法。"""
        if (self.budget_min is not None and self.budget_max is not None
                and self.budget_min > self.budget_max):
            raise ValueError("budget_min 不能大于 budget_max")
        return self


class GetProductIn(BaseModel):
    """get_product 的入参：只接受正整数 product_id。"""

    product_id: int = Field(..., gt=0, description="商品 id（products.id）")


class CompareProductsIn(BaseModel):
    """compare_products 的入参：2–4 个商品，少一个无法比较，多则表格过宽。"""

    product_ids: list[int] = Field(..., min_length=2, max_length=4,
                                   description="2–4 个商品 id")


class SearchDocsIn(BaseModel):
    """search_docs 的入参。

    query       自然语言问题或关键词，1–500 字；
    category_id 可选品类过滤，空串表示全库；
    top_k       返回片段数，1–8。
    """

    query: str = Field(..., min_length=1, max_length=500, description="检索问题")
    category_id: str = Field("", max_length=60, description="可选品类过滤")
    top_k: int = Field(3, ge=1, le=8, description="返回片段数")


# ------------------------------------------------------------
# 工具实现
# ------------------------------------------------------------

def _constraints(args: SearchProductsIn) -> guide.Constraints:
    """把结构化入参装成与自然语言抽取相同的约束对象。

    这样工具路径和「用户直接说一句话」的导购路径走的是同一个
    ``select_candidates``，评分、放宽建议、证据装配完全一致。
    category_name 从 categories() 里取中文名；取不到就退回 id。
    """
    # 品类中文名只用于 summary 展示，查不到时用 id 兜底，不影响筛选。
    name = next((c["name"] for c in store.categories() if c["id"] == args.category_id),
                args.category_id)
    return guide.Constraints(
        message="",  # 工具调用没有原始句子，留空
        category=args.category_id,
        category_name=name,
        budget_min=args.budget_min,
        budget_max=args.budget_max,
        # 槽位的 raw 只用于展示，这里直接把数值格式化成字符串
        slots=[guide.Slot(kind=slot.kind, value=slot.value, raw=f"{slot.value:g}")
               for slot in args.slots],
        energy_level=args.energy_level,
        in_stock=args.in_stock,
    )


def _search_products(args: SearchProductsIn) -> dict:
    """结构化筛选：复用导购的候选选择，返回候选 + 匹配数 + 放宽建议。

    返回字段：
        category_id        品类
        summary            约束的中文摘要（便于前端/Agent 回显）
        total_in_category  该品类在售总数（分母）
        matched            本次命中的候选数
        refused            True 表示零候选，调用方必须如实说「没有匹配」，
                           不能拿别的品类凑数
        candidates         候选列表，每项都带参数和出处
        relaxations        零候选时给出的放宽方向（例如去掉预算/放宽尺寸）
        notice             演示数据提醒
    """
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
        # 有候选就不需要放宽建议；零候选时才算，避免无意义的噪音
        "relaxations": [] if candidates else guide.relaxations_for(constraints, total),
        "notice": store.DEMO_NOTICE,
    }


def _get_product(args: GetProductIn) -> dict:
    """单个商品详情：不存在/已下架返回 found=False，而不是抛异常。

    这是工具层的约定：业务上的「没有」用结构化字段表达，
    只有参数格式错误才交给 Pydantic 抛 ValidationError。
    """
    detail = store.product_detail(args.product_id)
    if detail is None:
        return {"found": False, "reason": "not_found", "product_id": args.product_id}
    return {"found": True, **detail}


def _param_source(param: dict) -> dict:
    """从参数 dict 里抽出出处三元组（文档名/页码/打开链接）。

    对比表每个单元格都挂出处，读者可以点回原文核对。
    """
    return {"doc_title": param.get("doc_title"), "page": param.get("page"),
            "open_url": param.get("open_url")}


def _price_cell(sku: dict) -> dict:
    """价格单元格：固定格式化为「¥1,234」，价格来自商城演示价，没有文档出处。"""
    return {"value": f"¥{sku['price']['sale']:,.0f}", "source": None, "missing": False}


def _stock_cell(sku: dict) -> dict:
    """库存单元格：有货显示件数，缺货明确写「暂时缺货」，不留空。"""
    value = (f"{sku['stock']['available']} 件" if sku["stock"]["in_stock"] else "暂时缺货")
    return {"value": value, "source": None, "missing": False}


def _compare_products(args: CompareProductsIn) -> dict:
    """同品类 2–4 个型号逐项对比。

    处理顺序：
        ① 逐个取详情，任一不存在/下架 → 整体拒绝并列出缺失 id；
        ② 品类不一致 → 拒绝（跨品类参数没有可比性，不能硬比）；
        ③ 先构造价格、库存两行（来自商城表）；
        ④ 参数行取并集：品类优先字段在前，其余按中文名排序；
        ⑤ 每个参数单元格要么是「值 + 出处」，要么是 missing=True 的「暂未收录」。

    返回里 diff_keys 标出取值不同或部分缺失的行，前端据此高亮差异。
    """
    details: list[dict] = []
    missing: list[int] = []
    for product_id in args.product_ids:
        detail = store.product_detail(product_id)
        if detail is None:
            missing.append(product_id)
        else:
            details.append(detail)
    # 只要有一个查不到就整体拒绝：缺行会让对比表产生误导
    if missing:
        return {"found": False, "reason": "not_found", "missing": missing,
                "message": "有商品不在售或不存在，无法对比"}

    categories = sorted({detail["sku"]["category_id"] for detail in details})
    if len(categories) > 1:
        return {"found": False, "reason": "cross_category", "categories": categories,
                "message": "只支持同品类对比，跨品类参数没有可比性"}

    category = categories[0]
    # 对比表头部：只保留展示需要的字段，不带整份详情，避免响应过大
    products = [{
        "product_id": detail["sku"]["product_id"],
        "sku_id": detail["sku"]["sku_id"],
        "model": detail["sku"]["model"],
        "title": detail["sku"]["title"],
        "price": detail["sku"]["price"],
        "stock": detail["sku"]["stock"],
        "image_url": detail["sku"].get("image_url"),
    } for detail in details]

    # 前两行固定是价格和库存：它们一定「有差异意义」，所以 diff 直接置 True
    rows: list[dict] = [
        {"kind": "price", "key": "sale_price", "name": "演示价", "unit": "",
         "cells": [_price_cell(detail["sku"]) for detail in details], "diff": True},
        {"kind": "stock", "key": "available", "name": "演示库存", "unit": "",
         "cells": [_stock_cell(detail["sku"]) for detail in details], "diff": True},
    ]

    # 每个商品的参数转成 key → 参数 dict 的映射，后面按 key 对齐成列
    maps = [{p["key"]: p for p in (detail["product"].get("parameters") or [])}
            for detail in details]

    def _name(key: str) -> str:
        """参数 key 的中文名：取第一个有名字的商品，都没有就用 key 本身。"""
        for mapping in maps:
            param = mapping.get(key)
            if param and param.get("name"):
                return param["name"]
        return key

    # 行顺序：先放该品类的优先参数（屏幕尺寸、容量等），再放其余参数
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
            # meaningful() 会过滤空串、"—"、纯占位值，这类一律当作「暂未收录」
            if param and guide.meaningful(param):
                unit = unit or (param.get("unit") or "")  # 单位取第一个有值的
                cells.append({"value": param.get("value"), "source": _param_source(param),
                              "missing": False})
            else:
                cells.append({"value": "暂未收录", "source": None, "missing": True})
        present = [cell["value"] for cell in cells if not cell["missing"]]
        rows.append({
            "kind": "parameter", "key": key, "name": _name(key), "unit": unit,
            "cells": cells,
            # 有差异 = 取值不全相同，或「有值/缺失」混合（缺一项本身就是差异）
            "diff": len(set(present)) > 1 or (0 < len(present) < len(cells)),
        })

    return {
        "found": True,
        "category_id": category,
        "products": products,                      # 列头：参与对比的商品
        "rows": rows,                              # 行：价格/库存/各参数
        "diff_keys": [row["key"] for row in rows if row["diff"]],
        "missing_note": "「暂未收录」表示参数表没有该项，不代表不支持",
        "notice": store.DEMO_NOTICE,
    }


def _search_docs(args: SearchDocsIn) -> dict:
    """说明书原文检索：只返回片段与出处，不做生成式改写。

    返回字段：
        sources  混检（向量 + 关键词）命中的片段，含文档名、页码、链接
        total    片段数
        refused  零命中时为 True，调用方应回答「资料里没有找到」而不是编造
    """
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
    """一条工具声明：名字、给 LLM 看的说明、入参模型、实现函数。

    字段：
        name         工具名，HTTP/MCP/LLM 三处共用同一个字符串；
        description  自然语言说明，写清「能做什么 + 返回什么」，
                     LLM 选工具和 MCP 客户端展示都依赖它；
        args_model   Pydantic 模型，负责校验并自动生成 JSON Schema；
        fn           实现函数，入参是已校验的模型实例，返回 dict。

    frozen=True：注册表在进程内是常量，避免运行时被意外改写。
    """

    name: str
    description: str
    args_model: type[BaseModel]
    fn: Callable[[BaseModel], dict]

    def schema(self) -> dict:
        """导出 OpenAI function-calling / MCP 通用结构的工具描述。

        input_schema 由 Pydantic 从 args_model 生成，
        所以参数约束（枚举、范围、必填）只写一处，三端自动同步。
        """
        return {"name": self.name, "description": self.description,
                "input_schema": self.args_model.model_json_schema()}


# 注册表：dict 按名字索引，run_tool 直接查表；
# 顺序即 schemas() 的输出顺序，保持「筛选 → 详情 → 对比 → 查文档」的认知顺序。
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
    """给 LLM（function calling）或 MCP 客户端看的工具清单。

    返回每项 {name, description, input_schema}，可直接塞进
    OpenAI 兼容的 tools 参数；MCP 服务器也复用同一份定义。
    """
    return [tool.schema() for tool in TOOLS.values()]


def run_tool(name: str, payload: dict) -> dict:
    """按名字调用工具的统一入口（HTTP /api/shop/compare、MCP、测试都走这里）。

    步骤：
        ① 查注册表，未知工具抛 KeyError；
        ② 用 args_model 校验 payload，非法参数抛 pydantic.ValidationError；
        ③ 调用实现函数，返回纯 dict 事实。

    只做「查表 + 校验 + 调用」，不重试、不兜底、不改写结果——
    出错就明确报错，让上层决定怎么呈现。
    """
    tool = TOOLS.get(name)
    if tool is None:
        raise KeyError(f"未知工具：{name}")
    return tool.fn(tool.args_model.model_validate(payload))
