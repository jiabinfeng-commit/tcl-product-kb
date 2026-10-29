"""导购 Agent 核心（P3-A）：约束抽取 → 商品检索 → 证据装配 → 拒答。

第一版刻意不调用 LLM：
    · 抽取用规则，结果可回归、可解释；
    · 商品过滤走 SQL，事实来自数据库与说明书参数；
    · 推荐理由只引用 ``product_parameters`` 里的值和出处，缺参数就明说。
后续接 LLM 时只替换 ``parse_constraints``，工具与证据层不变。

对外返回结构见 ``guide()``：
    constraints / candidates / refused / reply / next_question / relaxations
每个候选的 ``facts`` 是给评测用的「可核对事实」：
    kind=parameter 的事实必须能在该商品的参数表里逐字找到；
    kind=price / stock 的事实必须与演示价、演示库存一致。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

from . import knowledge, store

CATEGORY_KEYWORDS: dict[str, tuple[str, ...]] = {
    "tv": ("电视", "智屏", "液晶电视", "大屏"),
    "refrigerator": ("冰箱", "冷藏", "冷冻"),
    "air_conditioner": ("空调", "挂机", "柜机", "冷暖"),
    "washer": ("洗衣机", "洗烘", "滚筒", "波轮"),
    "monitor": ("显示器", "电竞屏", "办公屏"),
}

CATEGORY_PRIORITY: dict[str, tuple[str, ...]] = {
    "tv": ("screen_size", "speaker_power", "rated_power"),
    "refrigerator": ("total_volume", "energy_level", "noise_level", "freezing_capacity"),
    "air_conditioner": ("cooling_capacity_w", "apf", "energy_level", "applicable_area"),
    "washer": ("wash_spin", "drying_capacity", "energy_level", "spin_speed"),
    "monitor": ("resolution", "product_size", "power"),
}

# 匹数 → 制冷量（W）。只用于把口语转成可核对的参数区间。
PI_TO_W = {1: 2600, 1.5: 3500, 2: 5100, 3: 7200, 5: 12000}

SLOT_LABELS = {
    "screen_size_in": "屏幕尺寸",
    "monitor_size_in": "屏幕尺寸",
    "volume_l": "容量",
    "cooling_w": "制冷量",
    "wash_kg": "洗涤容量",
}

# 这些词更像「查资料/排障」，不是选型；命中后走文档检索而不是商品筛选。
KNOWLEDGE_QUERY_MARKERS = (
    "故障", "报错", "错误代码", "说明书", "保养", "清洗", "怎么修",
    "维修", "不制冷", "不脱水", "不启动", "漏水", "异响",
)

TOLERANCE = {
    "screen_size_in": 2.0,
    "monitor_size_in": 2.0,
    "volume_l": 0.15,      # 相对值
    "cooling_w": 0.15,
    "wash_kg": 0.6,
}


@dataclass
class Slot:
    kind: str
    value: float
    raw: str
    label: str = ""

    def __post_init__(self) -> None:
        if not self.label:
            self.label = SLOT_LABELS.get(self.kind, self.kind)

    def to_dict(self) -> dict:
        return {"kind": self.kind, "value": self.value, "raw": self.raw,
                "label": self.label or SLOT_LABELS.get(self.kind, self.kind)}


@dataclass
class Constraints:
    message: str
    category: str | None = None
    category_name: str | None = None
    budget_min: float | None = None
    budget_max: float | None = None
    budget_raw: str = ""
    slots: list[Slot] = field(default_factory=list)
    energy_level: str | None = None
    in_stock: bool = False
    ambiguous_categories: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "category": self.category,
            "category_name": self.category_name,
            "budget": {"min": self.budget_min, "max": self.budget_max,
                       "raw": self.budget_raw, "is_mock": True},
            "slots": [slot.to_dict() for slot in self.slots],
            "energy_level": self.energy_level,
            "in_stock": self.in_stock,
            "ambiguous_categories": self.ambiguous_categories,
        }

    def summary(self) -> str:
        parts = []
        if self.category_name:
            parts.append(self.category_name)
        if self.budget_max is not None and self.budget_min is not None:
            parts.append(f"预算 ¥{self.budget_min:g}–¥{self.budget_max:g}")
        elif self.budget_max is not None:
            parts.append(f"预算 ≤ ¥{self.budget_max:g}")
        elif self.budget_min is not None:
            parts.append(f"预算 ≥ ¥{self.budget_min:g}")
        for slot in self.slots:
            unit = {"screen_size_in": " 英寸", "monitor_size_in": " 英寸",
                    "volume_l": " L", "cooling_w": " W", "wash_kg": " kg"}[slot.kind]
            parts.append(f"{slot.label} {slot.value:g}{unit}")
        if self.energy_level:
            parts.append(f"{self.energy_level}能效")
        if self.in_stock:
            parts.append("只看有货")
        return "、".join(parts) or "未提取到明确条件"


# ------------------------------------------------------------
# ① 约束抽取
# ------------------------------------------------------------

def _money(number: str, wan: str | None) -> float:
    value = float(number)
    return value * 10000 if wan else value


def parse_budget(message: str) -> tuple[float | None, float | None, str]:
    """返回 (min, max, raw)。口语预算一律按演示价处理，不冒充真实价格。"""
    text = message.replace(",", "").replace("，", "")
    # 3000-5000 / 3000到5000 先于单值匹配
    match = re.search(r"(\d{3,6})\s*(?:-|~|到|至)\s*(\d{3,6})", text)
    if match:
        low, high = float(match.group(1)), float(match.group(2))
        return min(low, high), max(low, high), match.group(0)
    # 「1 万以内」「1.2 万左右」这类以「万」为单位的口语预算。
    match = re.search(r"(\d+(?:\.\d+)?)\s*万\s*(?:元|块)?\s*"
                      r"(以内|以下|之内|封顶|左右|上下|附近|以上|起步)?", text)
    if match:
        value = float(match.group(1)) * 10000
        if match.group(2) in {"以上", "起步"}:
            return value, None, match.group(0).strip()
        if match.group(2) in {"左右", "上下", "附近"}:
            value = round(value * 1.1, 2)
        return None, value, match.group(0).strip()
    patterns = [
        (r"(?:预算|价格|价位)\s*(?:在|是|大概|约)?\s*(\d+(?:\.\d+)?)\s*(万)?\s*(?:元|块)?\s*(?:以内|以下|之内|封顶|左右|上下|附近)?", "max"),
        (r"(\d+(?:\.\d+)?)\s*(万)?\s*(?:元|块)\s*(?:以内|以下|之内|封顶)", "max"),
        (r"(\d{3,6}(?:\.\d+)?)\s*(万)?\s*(?:元|块)?\s*(?:以内|以下|之内|封顶)", "max"),
        (r"(?:不超过|不高于|最多)\s*(\d+(?:\.\d+)?)\s*(万)?\s*(?:元|块)?", "max"),
        (r"(\d+(?:\.\d+)?)\s*(万)?\s*(?:元|块)?\s*(?:以上|起步)", "min"),
        (r"(\d{3,6}(?:\.\d+)?)\s*(万)?\s*(?:元|块)?\s*(?:左右|上下|附近)", "target"),
    ]
    for pattern, kind in patterns:
        match = re.search(pattern, text)
        if not match:
            continue
        value = _money(match.group(1), match.group(2))
        raw = match.group(0).strip()
        if kind == "max":
            return None, value, raw
        if kind == "min":
            return value, None, raw
        return None, round(value * 1.1, 2), raw
    # 兜底：只说「9999 元」也当预算上限附近处理（同样留 10% 余量）。
    match = re.search(r"(\d{3,6}(?:\.\d+)?)\s*(?:元|块)", text)
    if match:
        value = float(match.group(1))
        return None, round(value * 1.1, 2), match.group(0).strip()
    return None, None, ""


def parse_category(message: str, categories: list[dict]) -> tuple[str | None, list[str]]:
    found: list[str] = []
    for category in categories:
        cid = category["id"]
        words = set(CATEGORY_KEYWORDS.get(cid, ()))
        words.add(category["name"])
        if any(word and word in message for word in words):
            found.append(cid)
    if len(found) == 1:
        return found[0], []
    return None, found


def parse_slots(message: str, category: str | None) -> list[Slot]:
    slots: list[Slot] = []
    if category in {"tv", "monitor"}:
        match = re.search(r"(\d{2,3})\s*(?:寸|英寸|吋)", message)
        if match:
            kind = "screen_size_in" if category == "tv" else "monitor_size_in"
            slots.append(Slot(kind, float(match.group(1)), match.group(0)))
    if category == "refrigerator":
        match = re.search(r"(\d{2,4})\s*(?:升|L|l)", message)
        if match:
            slots.append(Slot("volume_l", float(match.group(1)), match.group(0)))
    if category == "air_conditioner":
        match = re.search(r"(\d(?:\.\d)?)\s*(?:匹|P|p)", message)
        if match and float(match.group(1)) in PI_TO_W:
            slots.append(Slot("cooling_w", float(PI_TO_W[float(match.group(1))]),
                              match.group(0)))
        else:
            match = re.search(r"(\d{4,5})\s*(?:W|w|瓦)", message)
            if match:
                slots.append(Slot("cooling_w", float(match.group(1)), match.group(0)))
    if category == "washer":
        match = re.search(r"(\d{1,2}(?:\.\d)?)\s*(?:公斤|kg|KG|千克)", message)
        if match:
            slots.append(Slot("wash_kg", float(match.group(1)), match.group(0)))
    return slots


def parse_constraints(message: str, categories: list[dict] | None = None) -> Constraints:
    categories = categories if categories is not None else store.categories()
    category, ambiguous = parse_category(message, categories)
    by_id = {c["id"]: c["name"] for c in categories}
    budget_min, budget_max, budget_raw = parse_budget(message)
    constraints = Constraints(
        message=message,
        category=category,
        category_name=by_id.get(category) if category else None,
        budget_min=budget_min,
        budget_max=budget_max,
        budget_raw=budget_raw,
        slots=parse_slots(message, category),
        energy_level=next((level for level in ("一级", "二级", "三级")
                           if f"{level}能效" in message), None),
        in_stock=any(word in message for word in ("现货", "有货", "现在能买")),
        ambiguous_categories=[by_id.get(cid, cid) for cid in ambiguous],
    )
    return constraints


# ------------------------------------------------------------
# ② 槽位核对（参数优先，型号名兜底）
# ------------------------------------------------------------

NUMERIC_KEYS = {
    "screen_size", "total_volume", "fridge_volume", "freezer_volume",
    "cooling_capacity_w", "wash_spin", "drying_capacity", "noise_level",
    "speaker_power", "rated_power", "apf", "heating_power", "spin_speed",
    "power", "annual_energy", "weight", "freezing_capacity", "cooling_capacity",
}


def meaningful(param: dict | None) -> bool:
    if not param:
        return False
    value = str(param.get("value") or "").strip()
    if value in {"", "暂未收录", "约", "-", "—", "无"}:
        return False
    if param.get("key") in NUMERIC_KEYS and not re.search(r"\d", value):
        return False
    return True


def _param(detail: dict, keys: tuple[str, ...]) -> dict | None:
    params = (detail.get("product") or {}).get("parameters") or []
    by_key = {p["key"]: p for p in params}
    for key in keys:
        param = by_key.get(key)
        if meaningful(param):
            return param
    return None


def _param_number(param: dict) -> float | None:
    """从参数展示值里取第一个数字（catalog 不返回 value_num）。"""
    match = re.search(r"(\d+(?:\.\d+)?)", str(param.get("value") or ""))
    return float(match.group(1)) if match else None


def _model_size_inches(model: str) -> float | None:
    match = re.match(r"^(?:PID|L)?(\d{2})", model or "")
    return float(match.group(1)) if match else None


def _model_wash_kg(model: str) -> float | None:
    match = re.match(r"^(?:XQG)?(\d{2,3})", model or "")
    if not match:
        return None
    value = float(match.group(1))
    return value / 10 if value >= 50 else value


def _model_cooling_w(model: str) -> float | None:
    match = re.search(r"KFRd?-(\d{2,3})", model or "")
    if not match:
        return None
    return float(match.group(1)) * 100


def _match_slot(slot: Slot, detail: dict) -> dict:
    """返回 {status: match|mismatch|unknown, fact: dict|None}。"""
    model = (detail.get("sku") or {}).get("model", "")
    param = None
    actual = None
    via = ""
    unit = ""
    tolerance = TOLERANCE.get(slot.kind, 0)

    if slot.kind == "screen_size_in":
        param = _param(detail, ("screen_size",))
        value = _param_number(param) if param else None
        if value is not None:
            actual = value / 2.54 if (value > 100 or "cm" in (param.get("value") or "").lower()) else value
            unit = param.get("unit") or ""
            via = "parameter"
        else:
            actual = _model_size_inches(model)
            via = "identity" if actual is not None else ""
    elif slot.kind == "monitor_size_in":
        actual = _model_size_inches(model)
        via = "identity" if actual is not None else ""
    elif slot.kind == "volume_l":
        param = _param(detail, ("total_volume", "fridge_volume"))
        actual = _param_number(param) if param else None
        unit = param.get("unit") or "L" if param else ""
        via = "parameter" if actual is not None else ""
    elif slot.kind == "cooling_w":
        param = _param(detail, ("cooling_capacity_w",))
        actual = _param_number(param) if param else None
        if actual is not None:
            unit = param.get("unit") or "W"
            via = "parameter"
        else:
            actual = _model_cooling_w(model)
            via = "identity" if actual is not None else ""
    elif slot.kind == "wash_kg":
        param = _param(detail, ("wash_spin", "drying_capacity"))
        actual = _param_number(param) if param else None
        if actual is not None:
            unit = "kg"
            via = "parameter"
        else:
            actual = _model_wash_kg(model)
            via = "identity" if actual is not None else ""

    if actual is None:
        return {"status": "unknown", "fact": None}

    if slot.kind in {"volume_l", "cooling_w"}:
        ok = abs(actual - slot.value) / max(slot.value, 1) <= tolerance
    else:
        ok = abs(actual - slot.value) <= tolerance

    if not ok:
        return {"status": "mismatch", "fact": None}

    if via == "parameter" and param:
        fact = {
            "kind": "parameter", "key": param["key"], "name": param.get("name") or param["key"],
            "value": param.get("value"), "slot": slot.label,
            "note": f"{slot.label}与需求一致",
            "source": {"doc_title": param.get("doc_title"), "page": param.get("page"),
                       "open_url": param.get("open_url")},
        }
    else:
        fact = {
            "kind": "identity", "key": "model", "name": "型号", "value": model,
            "slot": slot.label,
            "note": f"{model} 的型号名标注 {actual:g} 档位；参数表未单独收录该规格",
            "source": None,
        }
    return {"status": "match", "fact": fact}


def _match_energy(detail: dict, level: str | None) -> dict:
    if not level:
        return {"status": "none", "fact": None}
    param = _param(detail, ("energy_level",))
    if not meaningful(param):
        return {"status": "unknown", "fact": None}
    value = str(param.get("value") or "")
    if level not in value:
        return {"status": "mismatch", "fact": None}
    return {"status": "match", "fact": {
        "kind": "parameter", "key": "energy_level",
        "name": param.get("name") or "能效等级", "value": param.get("value"),
        "slot": "能效等级", "note": f"{level}能效与需求一致",
        "source": {"doc_title": param.get("doc_title"), "page": param.get("page"),
                   "open_url": param.get("open_url")},
    }}


# ------------------------------------------------------------
# ③ 证据装配
# ------------------------------------------------------------

def _param_fact(param: dict, note: str = "") -> dict:
    return {
        "kind": "parameter", "key": param["key"],
        "name": param.get("name") or param["key"], "value": param.get("value"),
        "note": note or "参数表记录，可点开出处核对",
        "source": {"doc_title": param.get("doc_title"), "page": param.get("page"),
                   "open_url": param.get("open_url")},
    }


def _price_fact(sku: dict) -> dict:
    return {"kind": "price", "key": "sale_price", "name": "演示价",
            "value": f"¥{sku['price']['sale']:,.0f}", "note": "价格 is_mock=true",
            "source": None}


def _stock_fact(sku: dict) -> dict:
    stock = sku["stock"]
    return {"kind": "stock", "key": "available", "name": "演示库存",
            "value": f"{stock['available']} 件" if stock["in_stock"] else "暂时缺货",
            "note": "库存 is_mock=true", "source": None}


def _candidate(detail: dict, matched: list[dict], slots: list[Slot],
               energy_unknown: bool = False) -> dict:
    sku = detail["sku"]
    product = detail.get("product") or {}
    facts: list[dict] = []
    for item in matched:
        if item["fact"]:
            facts.append(item["fact"])
    unknown_slots = [slot for slot in slots
                     if not any(m["fact"] and m["fact"]["slot"] == slot.label for m in matched)]

    used = {fact["key"] for fact in facts}
    params = product.get("parameters") or []
    by_key = {p["key"]: p for p in params}
    for key in CATEGORY_PRIORITY.get(sku["category_id"], ()):
        param = by_key.get(key)
        if meaningful(param) and key not in used:
            facts.append(_param_fact(param))
            used.add(key)
        if len(facts) >= len(matched) + 2:
            break

    facts.append(_price_fact(sku))
    facts.append(_stock_fact(sku))

    for slot in unknown_slots:
        facts.append({"kind": "unknown", "key": slot.kind, "name": slot.label,
                      "value": "暂未收录", "slot": slot.label,
                      "note": "参数表没有这项，不能据此判断是否满足", "source": None})
    if energy_unknown:
        facts.append({"kind": "unknown", "key": "energy_level", "name": "能效等级",
                      "value": "暂未收录", "slot": "能效等级",
                      "note": "参数表没有能效等级，不能据此判断是否满足", "source": None})

    reasons = []
    for fact in facts:
        if fact["kind"] == "unknown":
            reasons.append(f"{fact['name']}：暂未收录，不能据此确认")
        elif fact["kind"] == "identity":
            reasons.append(fact["note"])
        elif fact["kind"] == "parameter":
            source = fact["source"] or {}
            page = f" 第 {source['page']} 页" if source.get("page") else ""
            reasons.append(f"{fact['name']} {fact['value']}（{source.get('doc_title') or '产品资料'}{page}）")
        elif fact["kind"] == "price":
            reasons.append(f"{fact['name']} {fact['value']}（演示数据）")
        elif fact["kind"] == "stock":
            reasons.append(f"{fact['name']} {fact['value']}（演示数据）")

    return {
        "product_id": sku["product_id"],
        "sku_id": sku["sku_id"],
        "model": sku["model"],
        "title": sku["title"],
        "category_id": sku["category_id"],
        "category_name": sku["category_name"],
        "image_url": sku.get("image_url"),
        "price": sku["price"],
        "stock": sku["stock"],
        "matched_slots": [slot.label for slot in slots
                          if any(m["fact"] and m["fact"]["slot"] == slot.label for m in matched)],
        "unknown_slots": [slot.label for slot in unknown_slots],
        "param_count": product.get("param_count", 0),
        "facts": facts,
        "reasons": reasons,
    }


def _score(candidate: dict, constraints: Constraints) -> float:
    score = 0.0
    for fact in candidate["facts"]:
        if fact.get("slot"):
            if fact["kind"] == "parameter":
                score += 10
            elif fact["kind"] == "identity":
                score += 6
    if candidate["stock"]["in_stock"]:
        score += 2
    score += min(candidate["param_count"], 5) * 0.5
    if constraints.budget_max:
        target = constraints.budget_max
        score += max(0.0, 1 - abs(candidate["price"]["sale"] - target) / target) * 2
    return score


def _relaxations(constraints: Constraints, total_in_category: int) -> list[str]:
    tips: list[str] = []
    if constraints.budget_max is not None:
        tips.append(f"把预算上限从 ¥{constraints.budget_max:g} 放宽到 "
                    f"¥{constraints.budget_max * 1.2:,.0f} 左右")
    for slot in constraints.slots:
        if slot.kind in {"screen_size_in", "monitor_size_in"}:
            tips.append(f"把尺寸从 {slot.value:g} 英寸改成相邻档位")
        elif slot.kind == "volume_l":
            tips.append("把容量区间放宽 10%–15%")
        elif slot.kind == "cooling_w":
            tips.append("把匹数换成相邻档位")
        elif slot.kind == "wash_kg":
            tips.append("把洗涤容量换成相邻档位")
    if constraints.in_stock:
        tips.append("取消「只看有货」")
    if not tips and total_in_category:
        tips.append("减少一个硬性条件，或换一个品类")
    return tips


def relaxations_for(constraints: Constraints, total_in_category: int) -> list[str]:
    """放宽建议对工具层同样公开：候选为空时给调用方可直接展示的建议。"""
    return _relaxations(constraints, total_in_category)


def select_candidates(constraints: Constraints, limit: int = 3) -> dict:
    """按约束筛选并装配候选。

    自然语言导购和工具层（toolkit）共用这一份实现：
    先 SQL 过滤品类/预算/库存，再逐商品核对槽位与能效，
    参数缺失只标 unknown，不因为「查不到」就判不支持。
    """
    total_in_category = store.list_products(category=constraints.category, limit=1)["total"]
    listed = store.list_products(
        category=constraints.category,
        min_price=constraints.budget_min,
        max_price=constraints.budget_max,
        in_stock=constraints.in_stock or None,
        limit=60,
    )
    candidates: list[dict] = []
    for sku in listed["products"]:
        detail = store.product_detail(sku["product_id"])
        if detail is None:
            continue
        matched = [_match_slot(slot, detail) for slot in constraints.slots]
        energy = _match_energy(detail, constraints.energy_level)
        if any(item["status"] == "mismatch" for item in matched) or energy["status"] == "mismatch":
            continue
        if energy["fact"]:
            matched.append(energy)
        candidates.append(_candidate(detail, matched, constraints.slots,
                                     energy_unknown=energy["status"] == "unknown"))

    candidates.sort(key=lambda item: _score(item, constraints), reverse=True)
    return {
        "candidates": candidates[:max(1, min(limit, 6))],
        "total_in_category": total_in_category,
    }


# ------------------------------------------------------------
# ④ 主流程
# ------------------------------------------------------------

def _trace(tool: str, args: dict, result: dict, started: float) -> list[dict]:
    return [{
        "step": 1, "tool": tool,
        "args": args, "result": result,
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
    }]


def guide(message: str, limit: int = 3, extractor: str = "rule") -> dict:
    """extractor 取值：rule（默认，确定性）/ llm（模型抽取，失败回退规则）/
    replay（只供测试回放录制结果，不联网）。"""
    if extractor not in {"rule", "llm", "replay"}:
        raise ValueError(f"未知抽取方式：{extractor}")
    message = (message or "").strip()
    if not message:
        return {
            "mode": "recommend",
            "message": message, "constraints": None, "candidates": [], "refused": True,
            "reply": "请先说说你想看什么：品类、预算，或者使用场景都可以。",
            "next_question": "你想看哪类家电？",
            "relaxations": [], "trace": [], "notice": store.DEMO_NOTICE,
            "extractor": {"source": "rule", "mode": "rule",
                          "fallback": False, "reason": ""},
        }

    if extractor == "rule":
        constraints = parse_constraints(message)
        extractor_meta = {"source": "rule", "mode": "rule",
                          "fallback": False, "reason": ""}
    else:
        # 延迟导入：extractor 依赖 guide 的 Constraints，避免模块级循环引用。
        from . import extractor as extractor_module
        if extractor == "replay":
            constraints, extractor_meta = extractor_module.extract_constraints(
                message, mode="replay")
        else:
            constraints, extractor_meta = extractor_module.extract_or_fallback(message)
    if any(marker in message for marker in KNOWLEDGE_QUERY_MARKERS):
        started = time.perf_counter()
        result = knowledge.answer_from_docs(message, constraints.category or "")
        trace = _trace("search_docs",
                       {"query": message, "category_id": constraints.category or "", "top_k": 3},
                       {"sources": len(result["sources"])}, started)
        return {
            "mode": "knowledge",
            "message": message,
            "constraints": constraints.to_dict(),
            "candidates": [],
            "sources": result["sources"],
            "refused": result["refused"],
            "reply": result["reply"],
            "next_question": "" if not result["refused"] else "可以补充具体型号或故障现象再问。",
            "relaxations": [],
            "trace": trace,
            "extractor": extractor_meta,
            "notice": "原文检索，未做生成式改写",
        }
    if constraints.ambiguous_categories:
        return {
            "mode": "recommend",
            "message": message, "constraints": constraints.to_dict(), "candidates": [],
            "refused": True,
            "reply": f"你提到了多个品类：{'、'.join(constraints.ambiguous_categories)}。"
                     "一次先看一个品类，推荐会更准确。",
            "next_question": "这次先看哪一个品类？",
            "relaxations": [], "trace": [], "extractor": extractor_meta,
            "notice": store.DEMO_NOTICE,
        }
    if not constraints.category:
        return {
            "mode": "recommend",
            "message": message, "constraints": constraints.to_dict(), "candidates": [],
            "refused": True,
            "reply": "我还没判断出你想看哪类家电。可以告诉我「电视 / 冰箱 / 空调 / 洗衣机 / 显示器」。",
            "next_question": "你想看哪类家电？",
            "relaxations": [], "trace": [], "extractor": extractor_meta,
            "notice": store.DEMO_NOTICE,
        }

    started = time.perf_counter()
    selection = select_candidates(constraints, limit)
    candidates = selection["candidates"]
    total_in_category = selection["total_in_category"]
    trace = _trace("search_products", {
        "category_id": constraints.category,
        "budget_min": constraints.budget_min,
        "budget_max": constraints.budget_max,
        "in_stock": constraints.in_stock,
        "slots": [slot.to_dict() for slot in constraints.slots],
        "energy_level": constraints.energy_level,
        "limit": limit,
    }, {"candidates": len(candidates), "total_in_category": total_in_category,
        "refused": not candidates}, started)

    if not candidates:
        reply = (f"在当前离线商城（{constraints.category_name}，共 {total_in_category} 个在售型号）里，"
                 f"没有找到同时满足「{constraints.summary()}」的型号。")
        return {
            "mode": "recommend",
            "message": message, "constraints": constraints.to_dict(), "candidates": [],
            "refused": True, "reply": reply,
            "next_question": "要放宽哪个条件再试一次？",
            "relaxations": _relaxations(constraints, total_in_category),
            "trace": trace,
            "extractor": extractor_meta,
            "notice": store.DEMO_NOTICE,
        }

    reply = (f"按「{constraints.summary()}」在 {total_in_category} 个在售"
             f"{constraints.category_name}里筛出 {len(candidates)} 个候选。"
             "推荐理由只引用参数表和演示价格、库存；没有收录的规格会明确标注。")
    next_question = ""
    if constraints.budget_max is None and constraints.budget_min is None:
        next_question = "预算大概多少？告诉我上限，我可以再缩小范围。"
    return {
        "mode": "recommend",
        "message": message,
        "constraints": constraints.to_dict(),
        "candidates": candidates,
        "refused": False,
        "reply": reply,
        "next_question": next_question,
        "relaxations": [],
        "trace": trace,
        "extractor": extractor_meta,
        "notice": store.DEMO_NOTICE,
    }
