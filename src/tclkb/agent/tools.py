"""Agent 工具层：给 shop/toolkit 包一层「统一信封 + 模型友好参数」。

为什么不直接把 toolkit 的工具交给模型
------------------------------------
toolkit 的 args_model 是严格枚举（``category_id: Literal[...]``），实测模型
会填中文「电视」，会在 Pydantic 层直接失败、这一轮就白跑了（docs/31 §12）。
所以这一层做三件事，工具实现本身仍然只有一份：

    ① 参数放宽 + 归一：品类允许中文别名，wrapper 里换算成 id 再交给 toolkit 校验；
    ② 统一返回信封 ``{ok, data, evidence, error, meta}``，错误用错误码而不是异常，
       模型看到 ``invalid_args`` 才有机会自我修正；
    ③ 补上只有 Agent 才需要的两个工具：``ask_user``（信息不足时提问）
       与 ``select_candidate``（把「第二个」换算成 product_id）。

返回一律是 JSON 字符串：ToolMessage 的 content 必须是文本，模型也只读文本。
"""

from __future__ import annotations

import json
import time
from typing import Annotated, Any

from langchain_core.tools import StructuredTool
from langgraph.prebuilt import InjectedState
from pydantic import BaseModel, Field

from ..shop import relevance, store
from ..shop import toolkit as shop_toolkit

# 品类中文别名 → 品类 id。配置里的品类名是权威来源，这里只做兜底映射，
# 防止模型在描述里看到中文名后直接照抄成参数。
CATEGORY_ALIASES: dict[str, str] = {
    "电视": "tv", "电视机": "tv", "彩电": "tv",
    "空调": "air_conditioner", "空气调节器": "air_conditioner",
    "冰箱": "refrigerator", "电冰箱": "refrigerator",
    "洗衣机": "washer", "洗干一体机": "washer",
    "显示器": "monitor", "智慧屏": "tv",
    "智能锁": "smart_lock", "门锁": "smart_lock",
}


def normalize_category(value: str) -> str:
    """把模型给的品类写法归一成配置里的 id。

    步骤：去空白 → 小写 → 别名表 → 配置里的 id/name 反查。
    归一不了就原样返回，让 toolkit 的枚举校验报 invalid_args，
    模型能据此改口（而不是我们猜一个品类）。
    """
    text = (value or "").strip()
    if not text:
        return ""
    lowered = text.lower()
    if lowered in CATEGORY_ALIASES:
        return CATEGORY_ALIASES[lowered]
    try:
        for item in store.categories():
            if lowered in {item["id"].lower(), str(item.get("name", "")).lower()}:
                return item["id"]
    except Exception:  # noqa: BLE001 - 数据库不可用时让上层报 unavailable
        pass
    return text


def envelope(*, tool: str, ok: bool, data: Any = None, evidence: list[dict] | None = None,
             error: dict | None = None, started: float = 0.0,
             is_mock: bool = True) -> dict:
    """构造统一返回信封（docs/31 §7.1）。

    字段：
        ok        业务是否成功；参数错、查不到、服务不可用都是 False
        data      业务数据；失败时为 None
        evidence  可展示的出处条目（型号/文档名/页码/链接/值）
        error     {code, message}；code 取 not_found/invalid_args/not_allowed/unavailable
        meta      {tool, ms, is_mock}：耗时与「是否演示数据」，方便排查
    """
    return {
        "ok": ok,
        "data": data,
        "evidence": evidence or [],
        "error": error,
        "meta": {
            "tool": tool,
            "ms": int((time.perf_counter() - started) * 1000) if started else 0,
            "is_mock": is_mock,
        },
    }


def _error_code(exc: Exception) -> str:
    """把异常映射成错误码；只暴露模型能据以改口的分类，不带堆栈。"""
    name = type(exc).__name__
    if name in {"ValidationError", "ValueError"}:
        return "invalid_args"
    if name in {"KeyError"}:
        return "not_found"
    return "unavailable"


def _price_text(sku: dict) -> str:
    """价格的可读文本：「¥4,999」。证据里带它，模型照抄就不会编数字。"""
    try:
        return f"¥{float(sku['price']['sale']):,.0f}"
    except Exception:  # noqa: BLE001 - 结构异常时退化为空，不阻断整轮
        return ""


def _candidate_evidence(candidate: dict) -> list[dict]:
    """把一个候选卡拆成证据条目：商品身份一条，参数各一条。

    为什么参数单独成条：回答里引用「55 英寸」时必须能回溯到
    「哪份说明书第几页」，这是本项目「必须带出处」的底线。
    """
    model = candidate.get("display_model") or candidate.get("model")
    items = [{
        "kind": "product",
        "product_id": candidate.get("product_id"),
        "model": model,
        "title": candidate.get("title"),
        "value": _price_text(candidate),
        "open_url": candidate.get("detail_url") or f"/api/shop/products/{candidate.get('product_id')}",
    }]
    for fact in candidate.get("facts") or []:
        source = fact.get("source") or {}
        items.append({
            "kind": "param",
            "model": model,
            "name": fact.get("name"),
            "value": fact.get("value"),
            "doc_title": source.get("doc_title"),
            "page": source.get("page"),
            "open_url": source.get("open_url"),
        })
    return items


def _evidence_for(tool: str, data: dict) -> list[dict]:
    """按工具类型从业务数据里抽出处条目（给前端展示 + 给 verify 用）。

    不同工具的数据结构不同，这里显式分派，不做「万能递归」——
    递归会把 summary 里的数字也算成证据，反而放松了校验。
    """
    if tool == "search_products":
        evidence: list[dict] = []
        for candidate in data.get("candidates") or []:
            evidence.extend(_candidate_evidence(candidate))
        return evidence
    if tool == "get_product":
        product = data.get("product") or {}
        sku = data.get("sku") or {}
        items = [{
            "kind": "product",
            "product_id": sku.get("product_id"),
            "model": sku.get("display_model") or sku.get("model"),
            "title": sku.get("title"),
            "value": _price_text(sku) if sku else "",
        }]
        for param in product.get("parameters") or []:
            items.append({
                "kind": "param",
                "model": sku.get("display_model") or sku.get("model"),
                "name": param.get("name"),
                "value": param.get("value"),
                "doc_title": param.get("doc_title"),
                "page": param.get("page"),
                "open_url": param.get("open_url"),
            })
        return items
    if tool == "compare_products":
        items = [{"kind": "product", "product_id": p.get("product_id"),
                  "model": p.get("model"), "title": p.get("title"),
                  "value": _price_text(p)} for p in data.get("products") or []]
        for row in data.get("rows") or []:
            for cell in row.get("cells") or []:
                source = cell.get("source") or {}
                items.append({
                    "kind": "param", "name": row.get("name"), "value": cell.get("value"),
                    "doc_title": source.get("doc_title"), "page": source.get("page"),
                    "open_url": source.get("open_url"),
                })
        return items
    if tool == "search_docs":
        return [{
            "kind": "doc",
            "doc_title": source.get("doc_title"),
            "page": source.get("page"),
            "open_url": source.get("open_url"),
            "value": (source.get("text") or "")[:80],
        } for source in data.get("sources") or []]
    # ---- M2：订单与设备 ----
    # 订单类证据的 value 用订单号：回答里出现「SL2026…」时能回溯到查过的那笔单。
    if tool in {"get_orders", "get_order"}:
        orders = data.get("orders") if tool == "get_orders" else [data.get("order") or {}]
        return [{"kind": "order", "value": order.get("order_no"),
                 "title": order.get("status_text"),
                 "model": None} for order in orders or [] if order.get("order_no")]
    if tool == "get_delivery_estimate":
        return [{"kind": "order", "value": data.get("order_no"),
                 "title": data.get("estimate"), "model": None}] if data.get("order_no") else []
    if tool in {"get_devices", "check_warranty"}:
        devices = data.get("devices") if tool == "get_devices" else [data.get("device") or {}]
        return [{"kind": "device", "model": item.get("model"),
                 "value": f"保修至 {item.get('warranty_end')}" if item.get("warranty_end")
                 else "保修信息未登记"} for item in devices or [] if item.get("model")]
    return []


def _call(tool: str, payload: dict) -> str:
    """执行一次 toolkit 调用并包成信封，返回给模型的 JSON 文本。

    任何异常都转成 ``ok=false``：抛出去会让 LangGraph 直接中断整轮，
    模型也就失去了「看到参数错→改参数重试」的机会。
    """
    started = time.perf_counter()
    try:
        data = shop_toolkit.run_tool(tool, payload)
    except Exception as exc:  # noqa: BLE001 - 见函数说明
        code = _error_code(exc)
        message = str(exc).splitlines()[0][:200] if str(exc) else type(exc).__name__
        return json.dumps(envelope(tool=tool, ok=False, error={"code": code, "message": message},
                                   started=started), ensure_ascii=False)

    evidence = _evidence_for(tool, data)
    # 业务上的「没找到」不算报错，但要让模型知道不能编：refused/found=False 一并回传。
    ok = not (data.get("refused") is True or data.get("found") is False)
    error = None
    if not ok:
        code = "not_found" if data.get("found") is False else "not_found"
        error = {"code": code, "message": data.get("message") or "没有找到匹配的结果"}
    return json.dumps(envelope(tool=tool, ok=ok, data=data, evidence=evidence,
                               error=error, started=started), ensure_ascii=False)


# ------------------------------------------------------------
# 入参模型（对模型友好：品类收字符串，型号可直接点名）
# ------------------------------------------------------------

class SearchProductsArgs(BaseModel):
    """search_products 的入参。

    category_id  品类 id（tv / air_conditioner / refrigerator / washer / monitor /
                 smart_lock），写中文别名也能识别；
    budget_min / budget_max  预算区间（元）；
    in_stock     只看有货；
    screen_size_in / monitor_size_in  尺寸（英寸）；volume_l 容量（升）；
    cooling_w    制冷量（瓦）；wash_kg 洗涤公斤数；
    energy_level 能效等级；
    limit        返回候选数。
    """

    category_id: str = Field(..., description="品类 id：tv/air_conditioner/refrigerator/washer/monitor/smart_lock")
    budget_min: float | None = Field(None, ge=0, description="预算下限（元）")
    budget_max: float | None = Field(None, ge=0, description="预算上限（元）")
    in_stock: bool = Field(False, description="只看有货")
    screen_size_in: float | None = Field(None, gt=0, description="电视尺寸（英寸）")
    monitor_size_in: float | None = Field(None, gt=0, description="显示器尺寸（英寸）")
    volume_l: float | None = Field(None, gt=0, description="冰箱容量（升）")
    cooling_w: float | None = Field(None, gt=0, description="空调制冷量（瓦）；1 匹≈2500W")
    wash_kg: float | None = Field(None, gt=0, description="洗衣机容量（公斤）")
    energy_level: str | None = Field(None, description="能效等级：一级/二级/三级")
    limit: int = Field(3, ge=1, le=6, description="返回候选数")


class GetProductArgs(BaseModel):
    """get_product 的入参：product_id 与 model 二选一。

    模型和用户通常只知道型号（55T7E），所以允许直接按型号查；
    两个都给时以 product_id 为准。
    """

    product_id: int | None = Field(None, gt=0, description="商品 id（来自工具返回的 product_id）")
    model: str | None = Field(None, max_length=60, description="商品型号，如 55T7E")


class CompareProductsArgs(BaseModel):
    """compare_products 的入参：2–4 个 id 或型号，两者可混用。"""

    product_ids: list[int] = Field(default_factory=list, max_length=4, description="商品 id 列表")
    models: list[str] = Field(default_factory=list, max_length=4, description="型号列表")


class SearchDocsArgs(BaseModel):
    """search_docs 的入参：query 必填；category_id 可选；top_k 片段数。"""

    query: str = Field(..., min_length=1, max_length=500, description="检索问题")
    category_id: str = Field("", max_length=60, description="可选品类过滤")
    top_k: int = Field(3, ge=1, le=8, description="返回片段数")


class AskUserArgs(BaseModel):
    """ask_user 的入参：一句话问题 + 可点选的选项（最多 4 个）。"""

    question: str = Field(..., min_length=2, max_length=120, description="要问用户的一句话")
    options: list[str] = Field(default_factory=list, max_length=4,
                               description="可点击的选项，例如「3000 元以内」")


class SelectCandidateArgs(BaseModel):
    """select_candidate 的入参：上一条搜索结果里的第几个候选（从 1 开始）。"""

    index: int = Field(..., ge=1, le=6, description="候选序号，从 1 开始")


class ListOrdersArgs(BaseModel):
    """get_orders 的入参：最近几笔 + 可选的订单状态过滤。"""

    limit: int = Field(5, ge=1, le=10, description="返回最近的订单数")
    status: str = Field("", max_length=20,
                        description="状态过滤：created/paid/shipped/completed/cancelled，留空为全部")


class OrderRefArgs(BaseModel):
    """get_order / get_delivery_estimate 的入参：订单号或订单 id 二选一。"""

    order_no: str = Field("", max_length=40, description="订单号，例如 SL20261030xxxx")
    order_id: int | None = Field(None, gt=0, description="订单 id（工具返回里的 order_id）")


class CheckWarrantyArgs(BaseModel):
    """check_warranty 的入参：按型号或按序号定位设备，默认取第一台。

    刻意不暴露 device_id：一旦模型能直接传 id，它就能绕开「让用户选」，
    从 ambiguous 候选里自己挑一台。id 只能由 select_device 在服务端换算。
    """

    model: str = Field("", max_length=60, description="设备型号，例如 55T3E")
    index: int = Field(0, ge=0, le=10, description="名下设备序号，从 1 开始；0 表示第一台")


class SelectDeviceArgs(BaseModel):
    """select_device 的入参：上一轮候选设备里的第几台（从 1 开始）。"""

    index: int = Field(..., ge=1, le=10, description="候选设备序号，从 1 开始")


class PrepareAddToCartArgs(BaseModel):
    """prepare_add_to_cart 的入参：商品与数量（数量默认 1）。"""

    product_id: int | None = Field(None, gt=0, description="商品 id；与 model 二选一")
    model: str = Field("", max_length=60, description="商品型号，如 55T3E")
    quantity: int = Field(1, ge=1, le=10, description="数量")


class PrepareTicketArgs(BaseModel):
    """prepare_ticket 的入参：型号 + 故障现象（必填），可指定名下第几台设备。"""

    model: str = Field("", max_length=60, description="要报修的型号，如 55T3E")
    symptom: str = Field(..., min_length=2, max_length=200, description="故障现象，例如「不制冷」")
    device_index: int = Field(0, ge=0, le=10, description="名下设备序号，从 1 开始；0 表示按型号匹配")


class EscalateArgs(BaseModel):
    """escalate_to_human 的入参：一句话说明为什么转人工。"""

    reason: str = Field(..., min_length=2, max_length=120, description="转人工的原因")


# ------------------------------------------------------------
# 工具实现
# ------------------------------------------------------------

def _slots_from_args(args: SearchProductsArgs) -> list[dict]:
    """把分散的尺寸/容量参数收成 toolkit 需要的 slots 列表。

    只保留非空的项：模型经常把不相关的尺寸也带上，空值会把筛选条件放宽。
    """
    pairs = (
        ("screen_size_in", "screen_size_in"),
        ("monitor_size_in", "monitor_size_in"),
        ("volume_l", "volume_l"),
        ("cooling_w", "cooling_w"),
        ("wash_kg", "wash_kg"),
    )
    slots = []
    for field_name, kind in pairs:
        value = getattr(args, field_name)
        if value:
            slots.append({"kind": kind, "value": float(value)})
    return slots[:3]  # toolkit 侧最多 3 个槽位


def search_products(args: SearchProductsArgs) -> str:
    """结构化筛选在售商品：品类 + 预算 + 尺寸/容量/制冷量 + 能效。

    什么时候该用：用户描述需求（「3000 到 4000 的 55 寸电视」）。
    什么时候不该用：问某个型号的参数（用 get_product）、
    问操作或故障（用 search_docs）、已经拿到候选只是做比较（用 compare_products）。
    """
    payload = {
        "category_id": normalize_category(args.category_id),
        "budget_min": args.budget_min,
        "budget_max": args.budget_max,
        "in_stock": args.in_stock,
        "slots": _slots_from_args(args),
        "limit": args.limit,
    }
    if args.energy_level:
        payload["energy_level"] = args.energy_level
    return _call("search_products", payload)


def _resolve_product_id(model: str) -> int | None:
    """把型号换成 product_id；支持「55T7E」与「TCL 55T7E」这类写法。

    匹配顺序：display_model/model 精确相等 → 包含关系。取不到返回 None，
    调用方据此返回 not_found，绝不猜一个最像的商品。
    """
    text = (model or "").strip()
    if not text:
        return None
    found = store.list_products(q=text, limit=10)
    products = found.get("products") or []
    upper = text.upper()
    for item in products:
        for key in ("display_model", "model", "model_normalized"):
            value = str(item.get(key) or "").upper()
            if value and value == upper:
                return int(item["product_id"])
    for item in products:
        for key in ("display_model", "model"):
            value = str(item.get(key) or "").upper()
            if value and (upper in value or value in upper):
                return int(item["product_id"])
    return None


def get_product(args: GetProductArgs) -> str:
    """读取单个商品详情：演示价、库存、全部参数及其文档名与页码。

    什么时候该用：用户点名型号（「55T7E 多少钱」「75T7E 支持 120Hz 吗」）。
    什么时候不该用：还没有具体型号时先用 search_products。
    """
    product_id = args.product_id
    if not product_id and args.model:
        product_id = _resolve_product_id(args.model)
        if not product_id:
            # 型号查不到是「业务上的没有」，用 not_found 让模型改问或改查。
            return json.dumps(envelope(
                tool="get_product", ok=False,
                error={"code": "not_found", "message": f"没有找到型号 {args.model}"},
                started=time.perf_counter()), ensure_ascii=False)
    if not product_id:
        return json.dumps(envelope(
            tool="get_product", ok=False,
            error={"code": "invalid_args", "message": "product_id 与 model 至少给一个"},
            started=time.perf_counter()), ensure_ascii=False)
    return _call("get_product", {"product_id": int(product_id)})


def compare_products(args: CompareProductsArgs) -> str:
    """同品类 2–4 个型号逐项对比，差异项与「暂未收录」都标出来。

    参数可用商品 id 或型号；型号会先换算成 id，换算不到就整体拒绝——
    少一列会让对比表产生误导。
    """
    ids = [int(value) for value in args.product_ids]
    for model in args.models:
        resolved = _resolve_product_id(model)
        if not resolved:
            return json.dumps(envelope(
                tool="compare_products", ok=False,
                error={"code": "not_found", "message": f"没有找到型号 {model}"},
                started=time.perf_counter()), ensure_ascii=False)
        ids.append(resolved)
    if len(ids) < 2:
        return json.dumps(envelope(
            tool="compare_products", ok=False,
            error={"code": "invalid_args", "message": "至少需要两个可对比的型号或 product_id"},
            started=time.perf_counter()), ensure_ascii=False)
    return _call("compare_products", {"product_ids": ids[:4]})


def _gate_service_docs(text: str, query: str) -> str:
    """对 service 域的检索结果应用排障闸门，必要时重建信封。

    为什么在工具层做而不是改 ``knowledge.search_docs``：后者同时服务旧导购
    工具层、商城知识检索接口和 MCP 客户端，改语义会波及三条已冻结的路径；
    这里只影响 Agent 的 service 域，回归面可控。

    闸门规则见 ``relevance.filter_sources``：分数门槛始终生效，排障内容过滤
    只在 query 本身带故障信号时启用。全被筛掉时把信封改成 not_found，
    否则模型拿到空列表仍可能编答案。

    参数：
        text    ``_call`` 返回的信封 JSON 文本；
        query   模型生成的检索词，用于判断是否启用排障过滤。

    返回：原文本（没有片段被筛掉）或重建后的信封 JSON。
    """
    try:
        payload = json.loads(text)
    except (TypeError, ValueError):
        # 信封格式异常时不要假装过滤过：原样返回，让上报错留给上层。
        return text
    data = payload.get("data") or {}
    sources = data.get("sources") or []
    kept = relevance.filter_sources(sources, query)
    if len(kept) == len(sources):
        return text
    data["sources"] = kept
    data["total"] = len(kept)
    data["refused"] = not kept
    payload["data"] = data
    if kept:
        # 证据必须与保留的片段一致，否则 verify 会拿被筛掉的页面当出处。
        payload["evidence"] = _evidence_for("search_docs", data)
    else:
        payload["ok"] = False
        payload["evidence"] = []
        payload["error"] = {
            "code": "not_found",
            "message": "检索到的片段与故障描述无关，资料里没有可用的排障原文",
        }
    return json.dumps(payload, ensure_ascii=False)


def search_docs(args: SearchDocsArgs,
                state: Annotated[dict, InjectedState] | None = None) -> str:
    """在产品说明书里检索故障、操作、保养等原文；返回片段、文档名、页码与链接。

    什么时候该用：问「怎么除霜」「E3 报错什么意思」这类操作/故障问题。
    什么时候不该用：问价格、库存、选型（那些用商品工具）；
    涉及拆机、电路、制冷剂、燃气的操作必须转人工，不要检索后照抄。

    ``state`` 只用于判断当前域，不进入给模型看的 schema：service 域会再过
    一道排障闸门，guide 域保持裸检索（导购问的是商品/操作，不需要排障过滤）。
    离线直接调用时不传 state，等同 guide 行为。
    """
    text = _call("search_docs", {"query": args.query,
                                 "category_id": normalize_category(args.category_id) if args.category_id else "",
                                 "top_k": args.top_k})
    if (state or {}).get("domain") != "service":
        return text
    return _gate_service_docs(text, args.query)


def ask_user(args: AskUserArgs, state: Annotated[dict, InjectedState]) -> str:
    """信息不足时向用户提一个问题，并结束本轮（不猜参数、不硬答）。

    什么时候该用：缺关键条件且无法从上下文推断（比如还没说什么品类、预算跨度太大）。
    什么时候不该用：能把问题答清楚时（追问会打断用户）。
    """
    data = {"question": args.question, "options": args.options}
    # 这条输出是固定模板，不含事实陈述，所以 evidence 为空、也不进证据校验。
    return json.dumps(envelope(tool="ask_user", ok=True, data=data,
                               started=time.perf_counter(), is_mock=False),
                      ensure_ascii=False)


def _last_candidates(state: dict) -> list[dict]:
    """取最近一次 search_products 的候选列表。

    优先读会话级字段 ``last_candidates``：指代必须跨轮存活，而 observations
    每轮清空（它是本轮证据域）。回落到 observations 只为兼容没有该字段的旧状态。
    """
    stored = state.get("last_candidates") or []
    if stored:
        return stored
    for observation in reversed(state.get("observations") or []):
        if observation.get("tool") == "search_products" and observation.get("ok"):
            return (observation.get("data") or {}).get("candidates") or []
    return []


def select_candidate(args: SelectCandidateArgs,
                     state: Annotated[dict, InjectedState]) -> str:
    """把「第一个/第二个」换算成具体商品，并返回它的详情。

    为什么需要它：用户说「第二个怎么样」时，模型只看到文字列表，
    没有可靠方式把序号映射回 product_id；这里是唯一做换算的地方。
    """
    candidates = _last_candidates(state)
    if not candidates:
        return json.dumps(envelope(
            tool="select_candidate", ok=False,
            error={"code": "not_found", "message": "本轮还没有候选列表，先调用 search_products"},
            started=time.perf_counter()), ensure_ascii=False)
    if args.index > len(candidates):
        return json.dumps(envelope(
            tool="select_candidate", ok=False,
            error={"code": "invalid_args",
                   "message": f"只有 {len(candidates)} 个候选，序号从 1 开始"},
            started=time.perf_counter()), ensure_ascii=False)
    candidate = candidates[args.index - 1]
    return _call("get_product", {"product_id": int(candidate["product_id"])})


# ------------------------------------------------------------
# M2：订单 / 设备只读工具 + 两阶段写操作
# ------------------------------------------------------------

def _respond(tool: str, data: dict, *, started: float, ok: bool = True,
             error: dict | None = None, is_mock: bool = True) -> str:
    """把业务数据包成信封并序列化（新工具的公共出口，减少重复）。

    证据统一由 ``_evidence_for`` 从 data 里抽，保证「前端展示的依据」
    与「verify 校验的证据」来自同一处。
    """
    return json.dumps(envelope(tool=tool, ok=ok, data=data,
                               evidence=_evidence_for(tool, data) if ok else [],
                               error=error, started=started, is_mock=is_mock),
                      ensure_ascii=False)


def get_orders(args: ListOrdersArgs, state: Annotated[dict, InjectedState]) -> str:
    """列出当前用户最近订单：订单号、状态、金额、商品。

    什么时候该用：用户问「我的订单到哪了」「最近买了什么」。
    什么时候不该用：还没登录/没有订单时不要反复查（返回 not_found 就停）。
    """
    from . import actions

    started = time.perf_counter()
    user_id = str(state.get("user_id") or "")
    data = actions.list_orders(user_id, limit=args.limit, status=args.status)
    if not data.get("orders"):
        return _respond("get_orders", data, started=started, ok=False, error={
            "code": "not_found",
            "message": "当前身份名下没有订单（演示环境未登录时没有订单数据）",
        })
    return _respond("get_orders", data, started=started)


def get_order(args: OrderRefArgs, state: Annotated[dict, InjectedState]) -> str:
    """按订单号或订单 id 查一笔订单的详情（含商品明细与状态）。

    只查当前身份名下的订单：别的账号的订单号查不到，也不会泄露「存在」。
    """
    from . import actions

    started = time.perf_counter()
    reference = args.order_no or (str(args.order_id) if args.order_id else "")
    order = actions.find_order(str(state.get("user_id") or ""), reference)
    if order is None:
        return _respond("get_order", {}, started=started, ok=False, error={
            "code": "not_found", "message": f"没有找到订单 {reference or '（未提供订单号）'}",
        })
    return _respond("get_order", {"order": order}, started=started)


def get_delivery_estimate(args: OrderRefArgs, state: Annotated[dict, InjectedState]) -> str:
    """给出某笔订单的配送时效判断（演示数据，必须如实说明是 mock）。

    时效来自状态映射表，不承诺具体时点——承诺话术会被证据校验拒掉。
    """
    from . import actions

    started = time.perf_counter()
    reference = args.order_no or (str(args.order_id) if args.order_id else "")
    order = actions.find_order(str(state.get("user_id") or ""), reference)
    if order is None:
        return _respond("get_delivery_estimate", {}, started=started, ok=False, error={
            "code": "not_found", "message": f"没有找到订单 {reference or '（未提供订单号）'}",
        })
    return _respond("get_delivery_estimate", actions.delivery_estimate(order),
                    started=started)


def get_devices(state: Annotated[dict, InjectedState]) -> str:
    """列出名下已登记的设备（型号、序列号、购买日期、保修截止）。

    售后场景的第一步：先知道用户有哪些设备，再谈保修与报修。
    """
    from . import actions

    started = time.perf_counter()
    data = actions.list_devices(str(state.get("user_id") or ""))
    if not data.get("devices"):
        return _respond("get_devices", data, started=started, ok=False, error={
            "code": "not_found",
            "message": "名下还没有登记设备；可以直接说型号，我按型号帮你查",
        })
    return _respond("get_devices", data, started=started)


def check_warranty(args: CheckWarrantyArgs, state: Annotated[dict, InjectedState]) -> str:
    """查某台设备的保修状态：保修截止日、剩余天数、是否在保内。

    用户问「还在保修吗」「过保了吗」时用；只回答工具给出的日期与天数。

    同型号有多台时**不回答**，只返回候选：把保修字段从返回里拿掉，
    模型就没有可以引用的日期，也就没有猜错的机会。消歧交给用户。
    """
    from . import actions

    started = time.perf_counter()
    user_id = str(state.get("user_id") or "")
    not_found = _respond("check_warranty", {}, started=started, ok=False, error={
        "code": "not_found",
        "message": f"名下没有找到 {args.model or '该'} 设备",
    })

    if args.model:
        matches = actions.find_devices(user_id, model=args.model)
        if not matches:
            return not_found
        if len(matches) > 1:
            return _respond("check_warranty", {
                "ambiguous": True,
                "candidates": [{
                    "device_id": item.get("device_id"),
                    "model": item.get("model"),
                    # 只留可区分信息，不留保修日期：日期一旦出现，模型就能猜一台
                    # 且能通过证据校验（真实踩过「二选一随便挑」）。
                    "serial_tail": str(item.get("serial_no") or "")[-4:],
                    "purchased_at": item.get("purchased_at"),
                } for item in matches],
            }, started=started, ok=False, error={
                "code": "ambiguous",
                "message": "名下有多台同型号设备，需要用户指定是哪一台",
            })
        device = matches[0]
    else:
        device = actions.find_device(user_id, index=args.index)
        if device is None:
            return not_found

    return _respond("check_warranty", {
        "device": device,
        "warranty_end": device.get("warranty_end"),
        "days_left": device.get("days_left"),
        "in_warranty": device.get("in_warranty"),
    }, started=started)


def _warranty_for_device(user_id: str, device_id: int) -> str:
    """按 device_id 取保修信息（仅供服务端换算函数调用，不对模型暴露）。"""
    from . import actions

    started = time.perf_counter()
    device = next((item for item in actions.list_devices(user_id).get("devices") or []
                   if int(item.get("device_id") or 0) == int(device_id)), None)
    if device is None:
        return _respond("check_warranty", {}, started=started, ok=False, error={
            "code": "not_found",
            "message": "名下没有这台设备",
        })
    return _respond("check_warranty", {
        "device": device,
        "warranty_end": device.get("warranty_end"),
        "days_left": device.get("days_left"),
        "in_warranty": device.get("in_warranty"),
    }, started=started)


def select_device(args: SelectDeviceArgs, state: Annotated[dict, InjectedState]) -> str:
    """把「第一台/第二台」换算成具体设备，并返回它的保修信息。

    候选来自上一轮 check_warranty 的 ambiguous 返回，由 tools 节点抬到
    state.last_devices。这是唯一的「序号 → device_id」换算点，模型不能自己猜 id。
    """
    started = time.perf_counter()
    candidates = state.get("last_devices") or []
    if not candidates:
        return _respond("select_device", {}, started=started, ok=False, error={
            "code": "not_found",
            "message": "本轮还没有候选设备，先调用 check_warranty",
        })
    if args.index > len(candidates):
        return _respond("select_device", {}, started=started, ok=False, error={
            "code": "invalid_args",
            "message": f"只有 {len(candidates)} 台候选，序号从 1 开始",
        })
    device_id = int(candidates[args.index - 1].get("device_id") or 0)
    if not device_id:
        return _respond("select_device", {}, started=started, ok=False, error={
            "code": "unavailable",
            "message": "候选设备缺少 id，无法定位",
        })
    return _warranty_for_device(str(state.get("user_id") or ""), device_id)


def prepare_add_to_cart(args: PrepareAddToCartArgs,
                        state: Annotated[dict, InjectedState]) -> str:
    """准备加购：只校验商品与库存，返回待确认草稿（不写购物车）。

    真正写入要等用户点「确认」，由图的 commit 节点完成；
    模型调用这个工具只代表「我想加这件」，不代表「已经加了」。
    """
    from . import actions

    return json.dumps(actions.prepare_add_to_cart(
        user_id=str(state.get("user_id") or ""),
        product_id=args.product_id, model=args.model, quantity=args.quantity),
        ensure_ascii=False)


def prepare_ticket(args: PrepareTicketArgs,
                   state: Annotated[dict, InjectedState]) -> str:
    """准备报修：校验收敛信息并生成工单草稿（不写 svc_order）。

    故障描述必填：没有描述就建单，师傅上门也无从下手。
    """
    from . import actions

    return json.dumps(actions.prepare_ticket(
        user_id=str(state.get("user_id") or ""),
        model=args.model, symptom=args.symptom, device_index=args.device_index),
        ensure_ascii=False)


def escalate_to_human(args: EscalateArgs, state: Annotated[dict, InjectedState]) -> str:
    """转人工：返回固定话术，结束本轮（不落库、不调用其它工具）。

    为什么是工具而不是节点：模型需要能主动判断「我答不了」；
    但话术是固定的，所以它不进证据校验，也不会被模型改写。
    """
    started = time.perf_counter()
    text = ("这个问题需要人工客服进一步处理。已经为你记录，"
            f"人工同事会尽快联系你（{args.reason[:40]}）。")
    return _respond("escalate_to_human", {"text": text, "reason": args.reason},
                    started=started, is_mock=False)


def _adapt(model_cls: type[BaseModel], fn: Any):
    """把「接收 pydantic 模型」的实现函数适配成 LangChain 工具函数。

    LangChain 在给了 args_schema 之后，会用解析好的字段当关键字参数调用
    func；而我们的实现都写成 ``fn(args_model)``。这个包装只做一次转换，
    避免每个工具函数都重复写一遍「解包 11 个参数」。
    """
    def runner(**kwargs) -> str:
        """接收 LangChain 传来的关键字参数，构造模型后交给实现。"""
        return fn(model_cls(**kwargs))

    return runner


# 域 → 工具名（M3 分组）。分组只影响「这次模型能看到哪些工具」，
# 不影响工具本身的行为；每个域都保留 ask_user，追问在哪个域都可能需要。
DOMAIN_TOOL_NAMES: dict[str, tuple[str, ...]] = {
    "guide": ("search_products", "get_product", "compare_products", "search_docs",
              "select_candidate", "ask_user", "prepare_add_to_cart"),
    "service": ("search_docs", "get_devices", "check_warranty", "select_device",
                "prepare_ticket", "escalate_to_human", "ask_user"),
    "order": ("get_orders", "get_order", "get_delivery_estimate",
              "escalate_to_human", "ask_user"),
    # 闲聊域一个工具都不给：只回应招呼与感谢，任何业务请求都该被 router 分到别的域。
    "chat": (),
}


def group_by_domain(tools: list[StructuredTool]) -> dict[str, list[StructuredTool]]:
    """把工具清单按域切开。

    表里点名而实际不存在的工具直接跳过：这样新增/下线工具时不会因为漏改表而崩，
    但少了工具的那个域会在测试里暴露出来（工具数断言）。
    """
    by_name = {tool.name: tool for tool in tools}
    return {domain: [by_name[name] for name in names if name in by_name]
            for domain, names in DOMAIN_TOOL_NAMES.items()}


def build_tools() -> list[StructuredTool]:
    """构造给模型用的工具清单。

    顺序即模型看到的顺序：先「找商品」，再「看详情/对比/查文档」，
    最后是两个交互工具。each tool 的 description 都写清「什么时候不该用」，
    这是降低选错工具率最有效的一条（docs/31 §16）。
    """
    def search_docs_tool(query: str, category_id: str = "", top_k: int = 3,
                         state: Annotated[dict, InjectedState] = None) -> str:
        """带域感知的说明书检索：签名里显式写 state，ToolNode 才会注入。

        不能用 ``_adapt`` 包装：它只接收 args 模型，会把 InjectedState 挡掉，
        导致 service 域的排障闸门永远不生效。
        """
        return search_docs(
            SearchDocsArgs(query=query, category_id=category_id, top_k=top_k), state)

    def select_candidate_tool(index: int, state: Annotated[dict, InjectedState]) -> str:
        """带状态的工具：签名必须显式写出 index 与 state，InjectedState 才会被识别。"""
        return select_candidate(SelectCandidateArgs(index=index), state)

    def ask_user_tool(question: str, options: list[str],
                      state: Annotated[dict, InjectedState]) -> str:
        """同上：state 由 ToolNode 注入，不进入给模型看的 schema。"""
        return ask_user(AskUserArgs(question=question, options=options), state)

    # ---- M2 工具：订单 / 设备 / 写操作 / 转人工 ----
    # 这六个都依赖身份，所以签名里显式带 state（InjectedState 由 ToolNode 注入）。
    def get_orders_tool(limit: int = 5, status: str = "",
                        state: Annotated[dict, InjectedState] = None) -> str:
        """订单列表：limit 条数、status 过滤。"""
        return get_orders(ListOrdersArgs(limit=limit, status=status), state)

    def get_order_tool(order_no: str = "", order_id: int | None = None,
                       state: Annotated[dict, InjectedState] = None) -> str:
        """订单详情：订单号或 id 二选一。"""
        return get_order(OrderRefArgs(order_no=order_no, order_id=order_id), state)

    def get_delivery_estimate_tool(order_no: str = "", order_id: int | None = None,
                                   state: Annotated[dict, InjectedState] = None) -> str:
        """配送时效：订单号或 id 二选一。"""
        return get_delivery_estimate(OrderRefArgs(order_no=order_no, order_id=order_id),
                                     state)

    def get_devices_tool(state: Annotated[dict, InjectedState] = None) -> str:
        """名下设备：无参数，身份从 state 读。

        ⚠️ 注册时不要传 args_schema：LangChain 依据入参模型的字段判断哪些参数
        由框架注入，入参模型一个字段都没有时注入会整个跳过，state 拿到 None
        （真实踩过：这里抛 AttributeError）。无参工具交给框架从签名推导。
        """
        return get_devices(state)

    def check_warranty_tool(model: str = "", index: int = 0,
                            state: Annotated[dict, InjectedState] = None) -> str:
        """保修查询：型号或序号；多台同型号时只返回候选，等用户选定。"""
        return check_warranty(CheckWarrantyArgs(model=model, index=index), state)

    def select_device_tool(index: int,
                           state: Annotated[dict, InjectedState] = None) -> str:
        """用户从候选设备里选第几台：把序号换算成 device_id 并查保修。"""
        return select_device(SelectDeviceArgs(index=index), state)

    def prepare_add_to_cart_tool(product_id: int | None = None, model: str = "",
                                 quantity: int = 1,
                                 state: Annotated[dict, InjectedState] = None) -> str:
        """加购第一段：只生成草稿，等用户确认。"""
        return prepare_add_to_cart(
            PrepareAddToCartArgs(product_id=product_id, model=model, quantity=quantity),
            state)

    def prepare_ticket_tool(model: str = "", symptom: str = "", device_index: int = 0,
                            state: Annotated[dict, InjectedState] = None) -> str:
        """报修第一段：只生成草稿，等用户确认。"""
        return prepare_ticket(
            PrepareTicketArgs(model=model, symptom=symptom, device_index=device_index),
            state)

    def escalate_to_human_tool(reason: str,
                               state: Annotated[dict, InjectedState] = None) -> str:
        """转人工：固定话术收尾。"""
        return escalate_to_human(EscalateArgs(reason=reason), state)

    return [
        StructuredTool.from_function(
            _adapt(SearchProductsArgs, search_products), name="search_products",
            description=("按品类/预算/尺寸/容量/制冷量/能效筛选在售商品，返回候选及出处。"
                         "用户描述需求时用；只想看某个已知型号时不要用。"),
            args_schema=SearchProductsArgs),
        StructuredTool.from_function(
            _adapt(GetProductArgs, get_product), name="get_product",
            description=("读取单个商品详情：价格、库存、全部参数与文档页码。"
                         "已知型号时用；未知型号先用 search_products。"),
            args_schema=GetProductArgs),
        StructuredTool.from_function(
            _adapt(CompareProductsArgs, compare_products), name="compare_products",
            description=("同品类 2–4 个型号逐项对比参数与差异。"
                         "只在已经确定要比哪几个型号时用，不要用它来找商品。"),
            args_schema=CompareProductsArgs),
        StructuredTool.from_function(
            search_docs_tool, name="search_docs",
            description=("检索产品说明书原文（故障、操作、保养），返回片段与页码。"
                         "价格/库存/选型问题不要用它。"),
            args_schema=SearchDocsArgs),
        StructuredTool.from_function(
            select_candidate_tool, name="select_candidate",
            description=("把「第几个」换算成具体商品并返回详情。"
                         "只有用户用序号指代上一条搜索结果时才用。"),
            args_schema=SelectCandidateArgs),
        StructuredTool.from_function(
            ask_user_tool, name="ask_user",
            description=("信息不足时向用户提一个问题并结束本轮。"
                         "缺品类或缺关键规格时用；能直接回答时不要用。"),
            args_schema=AskUserArgs),
        # ---- M2：订单 ----
        StructuredTool.from_function(
            get_orders_tool, name="get_orders",
            description=("列出当前用户最近订单（订单号、状态、金额）。"
                         "用户问「我的订单到哪了」时先用它，不要猜订单号。"),
            args_schema=ListOrdersArgs),
        StructuredTool.from_function(
            get_order_tool, name="get_order",
            description=("按订单号或订单 id 读取一笔订单详情。"
                         "已知订单号时用；不知道订单号先用 get_orders。"),
            args_schema=OrderRefArgs),
        StructuredTool.from_function(
            get_delivery_estimate_tool, name="get_delivery_estimate",
            description=("按订单状态给出配送时效（演示数据）。"
                         "只能基于订单状态解释，不要承诺具体送达时间。"),
            args_schema=OrderRefArgs),
        # ---- M2：售后 ----
        StructuredTool.from_function(
            get_devices_tool, name="get_devices",
            description=("列出用户名下已登记的设备与保修截止日。"
                         "售后问题先查设备；用户已知型号时也可以直接用 check_warranty。")),
        StructuredTool.from_function(
            check_warranty_tool, name="check_warranty",
            description=("查某台设备的保修状态（截止日与剩余天数）。"
                         "只复述工具返回的日期，不要自己推算保修政策。"
                         "若返回 ambiguous，说明名下有同型号多台，必须让用户选，不要自己挑。"),
            args_schema=CheckWarrantyArgs),
        StructuredTool.from_function(
            select_device_tool, name="select_device",
            description=("用户回答「第一台/第二台」时，用它把序号换算成设备并查保修。"
                         "只在 check_warranty 返回候选之后使用；不要用它猜用户没指定的设备。")),
        # ---- M2：写操作（第一段）与转人工 ----
        StructuredTool.from_function(
            prepare_add_to_cart_tool, name="prepare_add_to_cart",
            description=("准备把某件商品加入购物车，返回待确认信息——真正写入要等用户确认。"
                         "用户明确说「加入购物车」时用；只是询价时不要用。"),
            args_schema=PrepareAddToCartArgs),
        StructuredTool.from_function(
            prepare_ticket_tool, name="prepare_ticket",
            description=("准备报修工单（型号 + 故障现象），返回待确认信息——"
                         "真正建单要等用户确认。用户明确要求报修时用。"),
            args_schema=PrepareTicketArgs),
        StructuredTool.from_function(
            escalate_to_human_tool, name="escalate_to_human",
            description=("转人工客服：当问题超出知识库与工具能力、或用户明确要求人工时用。"),
            args_schema=EscalateArgs),
    ]


# 工具名 → 给前端时间线看的中文标签，避免前端自己维护一份映射。
TOOL_LABELS: dict[str, str] = {
    "search_products": "查询商品",
    "get_product": "读取详情",
    "compare_products": "对比型号",
    "search_docs": "检索说明书",
    "select_candidate": "定位候选",
    "ask_user": "向你确认",
    "get_orders": "查询订单",
    "get_order": "读取订单",
    "get_delivery_estimate": "查询配送时效",
    "get_devices": "查询名下设备",
    "check_warranty": "查询保修",
    "select_device": "定位设备",
    "prepare_add_to_cart": "准备加购",
    "prepare_ticket": "准备报修",
    "escalate_to_human": "转人工",
}


def summarize_args(name: str, args: dict) -> str:
    """把工具参数压成一行中文摘要，供 SSE 的 tool.call 事件展示。

    只做展示，不参与决策；参数为空时退回工具名，避免时间线出现空行。
    """
    if not args:
        return TOOL_LABELS.get(name, name)
    if name == "search_products":
        parts = []
        if args.get("category_id"):
            parts.append(str(args["category_id"]))
        if args.get("budget_min") or args.get("budget_max"):
            parts.append(f"{args.get('budget_min') or 0:.0f}–{args.get('budget_max') or '不限'} 元")
        if args.get("screen_size_in"):
            parts.append(f"{args['screen_size_in']:.0f} 英寸")
        return " · ".join(parts) or TOOL_LABELS[name]
    if name == "search_docs":
        return str(args.get("query", ""))[:40] or TOOL_LABELS[name]
    if name in {"get_product", "select_candidate"}:
        value = args.get("model") or args.get("product_id") or args.get("index")
        return f"{TOOL_LABELS.get(name, name)} {value}" if value else TOOL_LABELS.get(name, name)
    if name in {"get_order", "get_delivery_estimate"}:
        value = args.get("order_no") or args.get("order_id")
        return f"{TOOL_LABELS.get(name, name)} {value}" if value else TOOL_LABELS.get(name, name)
    if name == "check_warranty":
        return f"查询保修 {args.get('model') or '第一台设备'}"
    if name == "prepare_add_to_cart":
        return f"准备加购 {args.get('model') or args.get('product_id') or ''}".strip()
    if name == "prepare_ticket":
        return f"准备报修 {args.get('model') or ''}：{str(args.get('symptom') or '')[:20]}"
    if name == "escalate_to_human":
        return "转人工客服"
    if name == "select_device":
        return f"定位第 {args.get('index') or 1} 台设备"
    return TOOL_LABELS.get(name, name)


def summarize_result(observation: dict) -> str:
    """把工具结果压成一行中文摘要（tool.result 事件）。

    宁可写「没有匹配」也不要留空：前端时间线靠它告诉用户「查了但没查到」。
    """
    tool = observation.get("tool", "")
    data = observation.get("data") or {}
    if not observation.get("ok"):
        error = observation.get("error") or {}
        return error.get("message") or "没有查到结果"
    if tool == "search_products":
        return f"匹配 {data.get('matched', 0)} 个候选（该品类在售 {data.get('total_in_category', 0)} 个）"
    if tool == "get_product":
        sku = data.get("sku") or {}
        return f"{sku.get('display_model') or sku.get('model')} · {_price_text(sku)}"
    if tool == "compare_products":
        return f"对比 {len(data.get('products') or [])} 个型号"
    if tool == "search_docs":
        return f"命中 {data.get('total', 0)} 段原文"
    if tool == "ask_user":
        return "等你补充信息"
    if tool == "get_orders":
        return f"最近 {len(data.get('orders') or [])} 笔订单"
    if tool == "get_order":
        order = data.get("order") or {}
        return f"{order.get('order_no')} · {order.get('status_text') or order.get('status')}"
    if tool == "get_delivery_estimate":
        return str(data.get("estimate") or "已给出时效判断")
    if tool == "get_devices":
        return f"名下 {len(data.get('devices') or [])} 台设备"
    if tool in {"check_warranty", "select_device"}:
        device = data.get("device") or {}
        return f"{device.get('model')} · " + (
            "保内" if data.get("in_warranty") else "已过保")
    if tool == "prepare_add_to_cart":
        return "已准备，等待确认"
    if tool == "prepare_ticket":
        return "报修草稿已生成，等待确认"
    if tool in {"commit_add_to_cart", "commit_ticket", "commit"}:
        action = data.get("action")
        if action == "cancelled":
            return "已取消"
        if action == "duplicate":
            return "已提交过，没有重复执行"
        if action == "service_ticket":
            return f"已建单 {data.get('order_no') or ''}".strip()
        if action == "add_to_cart":
            return f"已加入购物车（共 {data.get('total_quantity') or 0} 件）"
        return "已提交" if observation.get("ok", True) else "提交失败"
    if tool == "escalate_to_human":
        return "已转人工"
    return "完成"
