"""导购 Agent 核心（P3-A）：约束抽取 → 商品检索 → 证据装配 → 拒答。

整体流程（对应下面的四个小节）：
    ① 约束抽取：一句话 → ``Constraints``（品类/预算/槽位/能效/有货/歧义）；
    ② 槽位核对：逐个商品比对参数表，得到 match / mismatch / unknown；
    ③ 证据装配：把可核对的事实装进候选的 ``facts``，再生成中文理由；
    ④ 主流程：分流资料检索、歧义、无品类、无候选，最后返回统一结构。

设计原则：
    · 规则抽取不调用 LLM，结果可回归、可解释，失败能定位到具体正则；
    · 商品过滤走 SQL，事实来自数据库与说明书参数，模型没有编造入口；
    · 推荐理由只引用 ``product_parameters`` 里的值和出处，缺参数就明说。

对外返回结构见 ``guide()``：
    constraints / candidates / refused / reply / next_question / relaxations / trace
每个候选的 ``facts`` 是给评测用的「可核对事实」：
    kind=parameter 的事实必须能在该商品的参数表里逐字找到；
    kind=identity 的事实来自型号名，必须说明「参数表未单独收录」；
    kind=price / stock 的事实必须与演示价、演示库存一致；
    kind=unknown 表示用户要的规格没收录，不能据此判断「不支持」。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

from ..serve import catalog
from . import knowledge, multi_intent, negation, narrative, scenarios, store

# 品类口语词 → 品类 id。只做「命中即认为提到」，不做优先级；
# 同时命中多个品类会交给 parse_category 判成歧义，而不是随便挑一个。
CATEGORY_KEYWORDS: dict[str, tuple[str, ...]] = {
    "tv": ("电视", "智屏", "液晶电视", "大屏"),
    "refrigerator": ("冰箱", "冷藏", "冷冻"),
    "air_conditioner": ("空调", "挂机", "柜机", "冷暖"),
    "washer": ("洗衣机", "洗烘", "滚筒", "波轮"),
    "monitor": ("显示器", "电竞屏", "办公屏"),
    # smart_lock 目前没有在售 SKU，但配置里已有品类；先认词，
    # 等商品接入后不需要再改解析代码（对应 docs/24 R1）。
    "smart_lock": ("智能门锁", "智能锁", "指纹锁", "密码锁", "门锁"),
}

# 品类 id → 中文名。用于否定/场景摘要等没有数据库品类列表的场景，
# 避免把 air_conditioner 这种 id 直接展示给用户。
CATEGORY_NAMES: dict[str, str] = {
    "tv": "电视", "refrigerator": "冰箱", "air_conditioner": "空调",
    "washer": "洗衣机", "monitor": "显示器", "smart_lock": "智能门锁",
}

# 每个品类「最值得展示」的参数 key，按顺序取。
# 用途：候选卡在没有命中槽位时，也要补 1–2 条有出处的参数作为推荐理由；
# 对比工具也用它决定参数行的先后顺序。key 必须与 product_parameters 一致。
CATEGORY_PRIORITY: dict[str, tuple[str, ...]] = {
    "tv": ("screen_size", "speaker_power", "rated_power"),
    "refrigerator": ("total_volume", "energy_level", "noise_level", "freezing_capacity"),
    "air_conditioner": ("cooling_capacity_w", "apf", "energy_level", "applicable_area"),
    "washer": ("wash_spin", "drying_capacity", "energy_level", "spin_speed"),
    "monitor": ("resolution", "product_size", "power"),
}

# 匹数 → 制冷量（W）。只用于把口语「3 匹」转成可核对的参数区间；
# 这是行业近似值，不是精确换算，所以核对时仍带 15% 容差（见 TOLERANCE）。
PI_TO_W = {1: 2600, 1.5: 3500, 2: 5100, 3: 7200, 5: 12000}

# 槽位 kind → 前端展示用中文标签。Slot 构造时若没显式给 label 就查这张表。
SLOT_LABELS = {
    "screen_size_in": "屏幕尺寸",
    "monitor_size_in": "屏幕尺寸",
    "volume_l": "容量",
    "cooling_w": "制冷量",
    "wash_kg": "洗涤容量",
}

# 这些说法表示「不再要求现货」，命中时不能因为句子里含「有货」就设 in_stock。
# 与 session.CANCEL_STOCK_WORDS 保持一致；此处单独定义是为了不让 guide 反向依赖 session。
STOCK_CANCEL_WORDS = ("有货没货都行", "不限有货", "不限制有货", "库存不限", "缺货也行")

# 这些词更像「查资料/排障」，不是选型；命中后走文档检索而不是商品筛选。
KNOWLEDGE_QUERY_MARKERS = (
    "故障", "报错", "错误代码", "说明书", "保养", "清洗", "怎么修",
    "维修", "不制冷", "不脱水", "不启动", "漏水", "异响",
)

# 槽位核对容差。尺寸/公斤用绝对值，容量/制冷量用相对值：
#   · 300 升说「左右」，282–285 L 都算合理，用 15% 相对容差；
#   · 75 寸说「左右」，73–77 寸都算合理，用 ±2 英寸；
#   · 10 公斤说「左右」，9.4–10.6 kg 都算合理，用 ±0.6 kg。
# 容差过小会把可选范围压成空集，过大则会把明显不匹配的型号混进来。
TOLERANCE = {
    "screen_size_in": 2.0,
    "monitor_size_in": 2.0,
    "volume_l": 0.15,      # 相对值：|实际-目标| / 目标
    "cooling_w": 0.15,
    "wash_kg": 0.6,
}


@dataclass
class Slot:
    """用户提到的一个可核对规格，例如「300 升」「3 匹」「75 寸」。

    字段：
        kind  槽位类型，决定去参数表查哪个 key，以及用哪种容差。
              取值：screen_size_in / monitor_size_in / volume_l / cooling_w / wash_kg
        value 归一化后的数值。匹数在这里已经换算成 W，方便和参数表直接比。
        raw   用户原话片段（如「300升」），只用于回显和排查，不参与匹配。
        label 中文展示名（如「容量」），由 __post_init__ 按 kind 自动补。
    """

    kind: str
    value: float
    raw: str
    label: str = ""

    def __post_init__(self) -> None:
        """构造后补默认标签，保证每处展示都能拿到中文名。"""
        if not self.label:
            self.label = SLOT_LABELS.get(self.kind, self.kind)

    def to_dict(self) -> dict:
        """转成 JSON 友好的 dict，供 API 返回和 trace 记录使用。"""
        return {"kind": self.kind, "value": self.value, "raw": self.raw,
                "label": self.label or SLOT_LABELS.get(self.kind, self.kind)}

    @classmethod
    def from_dict(cls, data: dict) -> "Slot":
        """从会话状态里的 JSON 还原槽位（P3-C 多轮合并要用）。

        label 允许缺失：老状态里可能只存了 kind/value，构造时由 __post_init__ 补齐。
        """
        return cls(kind=str(data["kind"]), value=float(data["value"]),
                   raw=str(data.get("raw") or ""), label=str(data.get("label") or ""))


@dataclass
class Constraints:
    """一句话里抽出的全部硬约束；规则抽取和 LLM 抽取最终都落到这个结构。

    字段：
        message              用户原话，保留用于追问和排查。
        category             命中的品类 id（tv/refrigerator/...）；歧义或未识别时为 None。
        category_name        品类中文名，展示和回复用；由 category 反查得到。
        budget_min           预算下限（元）；只说上限时为 None。
        budget_max           预算上限（元）；「左右」会留 10% 余量后放这里。
        budget_raw           预算原话片段，只用于回显，不参与筛选。
        slots                尺寸/容量/匹数/公斤等可核对槽位列表（见 Slot）。
        energy_level         能效等级「一级/二级/三级」；没提为 None。
        in_stock             用户是否要求「只看有货/现货」。
        ambiguous_categories 同时命中的多个品类中文名；非空时主流程会追问，不筛选。
        excluded_energy_levels  用户明确排除的能效等级（P4，如「不要一级能效」）。
        excluded_categories     用户明确排除的品类 id（P4，如「不要冰箱」）。
        negation_warning        否定表达无法确定作用域时的提示；空串表示正常。
        scenario                命中的场景 id（P4，如 baby）；未命中为 None。
        scenario_name           场景中文名，展示用。
        scenario_keywords       命中的场景触发词，用于回显「为什么命中」。
    """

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
    excluded_energy_levels: list[str] = field(default_factory=list)
    excluded_categories: list[str] = field(default_factory=list)
    negation_warning: str = ""
    scenario: str | None = None
    scenario_name: str | None = None
    scenario_keywords: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        """序列化成 API/trace 使用的结构；预算统一标 is_mock=true。"""
        return {
            "category": self.category,
            "category_name": self.category_name,
            "budget": {"min": self.budget_min, "max": self.budget_max,
                       "raw": self.budget_raw, "is_mock": True},
            "slots": [slot.to_dict() for slot in self.slots],
            "energy_level": self.energy_level,
            "in_stock": self.in_stock,
            "ambiguous_categories": self.ambiguous_categories,
            "excluded_energy_levels": self.excluded_energy_levels,
            "excluded_categories": self.excluded_categories,
            # 前端条件标签直接展示中文名，不需要在前端再维护一份品类映射。
            "excluded_category_names": [
                CATEGORY_NAMES.get(category_id, category_id)
                for category_id in self.excluded_categories
            ],
            "negation_warning": self.negation_warning,
            "scenario": self.scenario,
            "scenario_name": self.scenario_name,
            "scenario_keywords": self.scenario_keywords,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Constraints":
        """从会话状态 JSON 还原约束（P3-C）。

        与 ``to_dict`` 互为逆操作；slot 逐个走 Slot.from_dict。
        注意 to_dict 把预算包了一层 {min,max,raw,is_mock}，这里按同样结构解包。
        """
        budget = data.get("budget") or {}
        return cls(
            message=str(data.get("message") or ""),
            category=data.get("category"),
            category_name=data.get("category_name"),
            budget_min=budget.get("min"),
            budget_max=budget.get("max"),
            budget_raw=str(budget.get("raw") or ""),
            slots=[Slot.from_dict(slot) for slot in data.get("slots") or []],
            energy_level=data.get("energy_level"),
            in_stock=bool(data.get("in_stock")),
            ambiguous_categories=list(data.get("ambiguous_categories") or []),
            excluded_energy_levels=list(data.get("excluded_energy_levels") or []),
            excluded_categories=list(data.get("excluded_categories") or []),
            negation_warning=str(data.get("negation_warning") or ""),
            scenario=data.get("scenario"),
            scenario_name=data.get("scenario_name"),
            scenario_keywords=list(data.get("scenario_keywords") or []),
        )

    def summary(self) -> str:
        """把约束拼成一句中文，例如「冰箱、预算 ≤ ¥3000、容量 300 L」。

        只用于回复和 trace 展示；没有条件时返回「未提取到明确条件」。
        """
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
        for level in self.excluded_energy_levels:
            parts.append(f"排除{level}能效")
        for category_id in self.excluded_categories:
            parts.append(f"排除{CATEGORY_NAMES.get(category_id, category_id)}")
        if self.scenario_name:
            parts.append(f"{self.scenario_name}场景")
        return "、".join(parts) or "未提取到明确条件"


# ------------------------------------------------------------
# ① 约束抽取
# ------------------------------------------------------------

def _money(number: str, wan: str | None) -> float:
    """把「1.2 万」这类文本换成元；第二个参数是正则捕获到的「万」字（可能为空）。

    例：_money("1.2", "万") -> 12000.0；_money("5000", None) -> 5000.0。
    """
    value = float(number)
    return value * 10000 if wan else value


def parse_budget(message: str) -> tuple[float | None, float | None, str]:
    """从口语里抽预算区间，返回 (min, max, raw)。

    匹配顺序（先具体、后宽泛，避免「3000-5000」被单值规则先吃掉）：
        ① 区间：3000-5000 / 3000到5000 / 3000至5000
        ② 「万」：1万以内 / 1.2万左右 / 2万以上
        ③ 常用说法：预算5000、5000以内、不超过5000、5000以上、7999元左右
        ④ 兜底：只说「7999元」也按上限附近处理，留 10% 余量

    语义约定：
        · 「以内/以下/不超过/最多」→ 只设上限；
        · 「以上/起步」→ 只设下限；
        · 「左右/上下/附近」→ 目标值 × 1.1 作为上限（给一点浮动空间）；
        · 明确说「预算5000」时就是 5000，不再加余量。
    所有金额都是演示价口径，API 返回时会标 is_mock=true。
    """
    # 先去掉千分位逗号，避免「5,000」被拆成两个数。
    text = message.replace(",", "").replace("，", "")
    # ① 区间写法先于单值匹配：「3000-5000」不能被当成两个独立预算。
    match = re.search(r"(\d{3,6})\s*(?:-|~|到|至)\s*(\d{3,6})", text)
    if match:
        low, high = float(match.group(1)), float(match.group(2))
        return min(low, high), max(low, high), match.group(0)
    # ② 「1 万以内」「1.2 万左右」这类以「万」为单位的口语预算。
    #    万只作为单位换算，不改变「以内/以上/左右」的语义。
    match = re.search(r"(\d+(?:\.\d+)?)\s*万\s*(?:元|块)?\s*"
                      r"(以内|以下|之内|封顶|左右|上下|附近|以上|起步)?", text)
    if match:
        value = float(match.group(1)) * 10000
        if match.group(2) in {"以上", "起步"}:
            return value, None, match.group(0).strip()
        if match.group(2) in {"左右", "上下", "附近"}:
            value = round(value * 1.1, 2)
        return None, value, match.group(0).strip()
    # ③ 常用预算说法。每条是 (正则, 语义)：max 只设上限，min 只设下限，
    #    target 表示「左右」，最后会乘 1.1 变成上限。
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
    """识别品类，返回 (唯一品类 id | None, 全部命中的品类 id 列表)。

    逻辑：
        1. 用 CATEGORY_KEYWORDS 里的口语词 + 数据库里的品类中文名逐个匹配；
        2. 只命中一个 → 直接返回；
        3. 命中多个或一个都没有 → 返回 None 和命中列表，
           交给主流程追问（「先看哪一个」「你想看哪类家电」），不瞎猜。
    """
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
    """按品类抽取规格槽位；不同品类认的单位不同，避免把「10 公斤」当容量。

    每个品类最多抽一个槽位：
        · 电视/显示器：75寸 / 32英寸 → 屏幕尺寸（kind 不同，容差相同）；
        · 冰箱：300升 / 300L → 容积；
        · 空调：3匹 → 7200 W；或直接说 3500W → 制冷量；
        · 洗衣机：10公斤 / 10kg → 洗涤容量。
    没识别出品类时直接返回空列表，因为槽位含义依赖品类。
    """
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
    """规则抽取主入口：一句话 → Constraints。

    步骤：
        1. 品类（可能得到歧义列表）；
        2. 预算区间；
        3. 按品类抽尺寸/容量/匹数/公斤；
        4. 能效等级与「只看有货」；
        5. 把歧义 id 翻成中文名，便于直接回显给用户。

    categories 允许外部传入，测试可注入假品类；默认查数据库。
    """
    categories = categories if categories is not None else store.categories()
    category, ambiguous = parse_category(message, categories)
    by_id = {c["id"]: c["name"] for c in categories}

    # 否定表达先于正向品类落定：用户说「不要冰箱，要空调」时，
    # parse_category 会同时命中两个品类，必须先剔除被排除的那个。
    neg = negation.analyze(message, CATEGORY_KEYWORDS)
    if neg.categories:
        ambiguous = [cid for cid in ambiguous if cid not in neg.categories]
        if category in neg.categories:
            category = None
        if category is None and len(ambiguous) == 1:
            category, ambiguous = ambiguous[0], []

    budget_min, budget_max, budget_raw = parse_budget(message)
    scenario = scenarios.detect(message)
    constraints = Constraints(
        message=message,
        category=category,
        category_name=by_id.get(category) if category else None,
        budget_min=budget_min,
        budget_max=budget_max,
        budget_raw=budget_raw,
        slots=parse_slots(message, category),
        # 先取全部「X级能效」，再剔除被否定的等级，最后一条生效。
        # 这样「不要一级能效，要二级能效」不会被先出现的「一级」带偏。
        # 否定作用域无法判断时整句放弃，不把「一级」误当成正向需求。
        energy_level=None if neg.abandoned else next((level for level in reversed(
            re.findall(r"(一级|二级|三级)\s*能效", message))
            if level not in neg.energy_levels), None),
        # 「有货没货都行」虽然含「有货」，语义恰恰是取消现货要求，先排除这类说法。
        in_stock=(
            not any(word in message for word in STOCK_CANCEL_WORDS)
            and any(word in message for word in ("现货", "有货", "现在能买"))
        ),
        ambiguous_categories=[by_id.get(cid, cid) for cid in ambiguous],
        excluded_energy_levels=neg.energy_levels,
        excluded_categories=neg.categories,
        negation_warning=neg.warning,
        scenario=scenario["id"] if scenario else None,
        scenario_name=scenario["name"] if scenario else None,
        scenario_keywords=scenario.get("matched_keywords", []) if scenario else [],
    )
    return constraints


# ------------------------------------------------------------
# ② 槽位核对（参数优先，型号名兜底）
# ------------------------------------------------------------

# 这些参数天生应该是数字。若库里存的是「约」「-」之类无数字的文本，
# 视为未收录，不能拿来做推荐理由（否则会出现「容量 约」这种废话）。
NUMERIC_KEYS = {
    "screen_size", "total_volume", "fridge_volume", "freezer_volume",
    "cooling_capacity_w", "wash_spin", "drying_capacity", "noise_level",
    "speaker_power", "rated_power", "apf", "heating_power", "spin_speed",
    "power", "annual_energy", "weight", "freezing_capacity", "cooling_capacity",
}


def meaningful(param: dict | None) -> bool:
    """判断一条参数是否「有实际内容」。

    返回 False 的情况：
        · 参数不存在；
        · 值是空串、暂未收录、约、-、—、无；
        · 数值型 key 的值里连一个数字都没有。
    为什么单独抽出来：候选事实、对比单元格、槽位核对三处都要用同一套判断，
    否则会出现「参数表里有这条，但展示成空值」的不一致。
    """
    if not param:
        return False
    value = str(param.get("value") or "").strip()
    if value in {"", "暂未收录", "约", "-", "—", "无"}:
        return False
    if param.get("key") in NUMERIC_KEYS and not re.search(r"\d", value):
        return False
    return True


def _param(detail: dict, keys: tuple[str, ...]) -> dict | None:
    """按 key 优先级从商品详情里取第一条「有意义」的参数。

    keys 允许兜底顺序，例如容积先找 total_volume 再找 fridge_volume；
    全部没命中或只有空值则返回 None（调用方按 unknown 处理）。
    """
    params = (detail.get("product") or {}).get("parameters") or []
    by_key = {p["key"]: p for p in params}
    for key in keys:
        param = by_key.get(key)
        if meaningful(param):
            return param
    return None


def _param_number(param: dict) -> float | None:
    """从参数的展示文本里取第一个数字。

    例：「282.0l」→ 282.0；「7330W」→ 7330.0；「一级」→ None。
    为什么不直接用 value_num：catalog 对外只返回展示值，这里保持同一数据源，
    避免参数表和详情页展示两套数字。
    """
    match = re.search(r"(\d+(?:\.\d+)?)", str(param.get("value") or ""))
    return float(match.group(1)) if match else None


def _size_from_hint_or_model(sku: dict, model: str) -> float | None:
    """屏幕尺寸兜底：知识库的 size_hint 优先，其次才从型号名猜。

    为什么需要这一层：商城扩容后大量新型号（如 Q8E、V8E）的说明书
    没有抽出 screen_size 参数，型号名里也不含尺寸数字；
    但知识库的 products.size_hint 已登记了档位（来自型号解析），
    用它可以把「尺寸未知」压到最少，避免 75 寸查询混进 55 寸机器。
    仍属 identity 证据（不伪造参数表出处）。
    """
    hint = str(sku.get("size_hint") or "").strip()
    if hint.isdigit():
        return float(hint)
    return _model_size_inches(model)


def _model_size_inches(model: str) -> float | None:
    """从型号名开头猜尺寸：75T7E → 75，PID32... → 32，L55... → 55。

    仅在参数表没有单独收录 screen_size 时兜底；
    走这条路的证据必须标成 identity，不能伪装成参数表事实。
    """
    match = re.match(r"^(?:PID|L)?(\d{2})", model or "")
    return float(match.group(1)) if match else None


def _model_wash_kg(model: str) -> float | None:
    """从洗衣机型号猜容量：XQG100... → 10.0 kg。

    规则：型号开头两位/三位数字，≥50 时按「10 公斤写成 100」处理（除以 10）。
    同样只作 identity 兜底，参数表有 wash_spin 时优先用参数表。
    """
    match = re.match(r"^(?:XQG)?(\d{2,3})", model or "")
    if not match:
        return None
    value = float(match.group(1))
    return value / 10 if value >= 50 else value


def _model_cooling_w(model: str) -> float | None:
    """从空调型号猜制冷量：KFR-72... → 7200 W。

    行业命名里型号数字通常代表百瓦（72 → 7200W）。
    同样只在 cooling_capacity_w 缺失时兜底，并标成 identity。
    """
    match = re.search(r"KFRd?-(\d{2,3})", model or "")
    if not match:
        return None
    return float(match.group(1)) * 100


def _match_slot(slot: Slot, detail: dict) -> dict:
    """核对一个用户槽位是否被某商品满足。

    返回三态：
        match     命中，fact 是可直接展示的证据（parameter 或 identity）；
        mismatch  明确不满足，调用方应剔除该商品；
        unknown   参数表和型号名都判断不了，不能剔除，要标注「暂未收录」。

    步骤：
        1. 按槽位类型依次尝试参数表 key（见每个分支）；
        2. 参数表没有时用型号名兜底（identity），并记录 via；
        3. 用 TOLERANCE 比较实际值与用户目标；
        4. 命中后按 via 生成 parameter / identity 事实。
    """
    sku = detail.get("sku") or {}
    model = sku.get("model", "")
    # 型号名用于解析尺寸/容量等档案信息（必须用知识库原名）；
    # 展示时换成虚构品牌型号，避免把原厂型号带进商城界面。
    shown_model = sku.get("display_model") or model
    param = None
    actual = None
    via = ""
    unit = ""
    tolerance = TOLERANCE.get(slot.kind, 0)

    if slot.kind == "screen_size_in":
        # 电视优先查 screen_size；库里有的记录用 cm，需要换算成英寸。
        param = _param(detail, ("screen_size",))
        value = _param_number(param) if param else None
        if value is not None:
            actual = value / 2.54 if (value > 100 or "cm" in (param.get("value") or "").lower()) else value
            unit = param.get("unit") or ""
            via = "parameter"
        else:
            actual = _size_from_hint_or_model(sku, model)
            via = "identity" if actual is not None else ""
    elif slot.kind == "monitor_size_in":
        # 显示器参数表没有可靠的尺寸字段：先看知识库尺寸档位，再从型号名开头取。
        actual = _size_from_hint_or_model(sku, model)
        via = "identity" if actual is not None else ""
    elif slot.kind == "volume_l":
        # 冰箱先看总容积，再看冷藏室容积；冷冻室不拿来冒充「300 升」。
        param = _param(detail, ("total_volume", "fridge_volume"))
        actual = _param_number(param) if param else None
        unit = param.get("unit") or "L" if param else ""
        via = "parameter" if actual is not None else ""
    elif slot.kind == "cooling_w":
        # 空调优先用参数表的制冷量；缺失时用 KFR-72 这类型号数字兜底。
        param = _param(detail, ("cooling_capacity_w",))
        actual = _param_number(param) if param else None
        if actual is not None:
            unit = param.get("unit") or "W"
            via = "parameter"
        else:
            actual = _model_cooling_w(model)
            via = "identity" if actual is not None else ""
    elif slot.kind == "wash_kg":
        # 洗烘一体机优先看洗涤容量 wash_spin，再看烘干容量。
        param = _param(detail, ("wash_spin", "drying_capacity"))
        actual = _param_number(param) if param else None
        if actual is not None:
            unit = "kg"
            via = "parameter"
        else:
            actual = _model_wash_kg(model)
            via = "identity" if actual is not None else ""

    # 参数和型号都判断不了：不剔除，交给上层标「暂未收录」。
    if actual is None:
        return {"status": "unknown", "fact": None}

    # 容量/制冷量用相对容差，尺寸/公斤用绝对容差。
    if slot.kind in {"volume_l", "cooling_w"}:
        ok = abs(actual - slot.value) / max(slot.value, 1) <= tolerance
    else:
        ok = abs(actual - slot.value) <= tolerance

    if not ok:
        return {"status": "mismatch", "fact": None}

    # 走参数表：证据可以点开原文；走型号名：只能说明「型号名标注」，不给假出处。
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
            "kind": "identity", "key": "model", "name": "型号", "value": shown_model,
            "slot": slot.label,
            "note": f"{shown_model} 的型号或尺寸档位标注 {actual:g} 档；参数表未单独收录该规格",
            "source": None,
        }
    return {"status": "match", "fact": fact}


def _match_energy(detail: dict, level: str | None,
                  excluded: list[str] | None = None) -> dict:
    """核对能效等级，返回 {status: none|match|mismatch|unknown, fact}。

        用户没提能效           → none（不产生事实）
        命中被排除的能效        → mismatch（P4 否定表达）
        参数表没有 energy_level → unknown（保留商品，标注暂未收录）
        参数值与需求一致        → match（生成带出处的 parameter 事实）
        明确不一致              → mismatch（调用方剔除）

    「排除」优先于「正向」：同时说「不要一级，要二级」时，一级商品必须剔除。
    """
    excluded = excluded or []
    param = _param(detail, ("energy_level",))
    value = str((param or {}).get("value") or "")
    if excluded and meaningful(param) and any(level in value for level in excluded):
        return {"status": "mismatch", "fact": None}
    if not level:
        return {"status": "none", "fact": None}
    if not meaningful(param):
        return {"status": "unknown", "fact": None}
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
    """把一条 product_parameters 记录装成 evidence fact。

    字段：
        kind   固定 parameter；
        key/name/value  参数键、中文名、展示值；
        note   给用户看的说明，默认「可点开出处核对」；
        source 文档名、页码、可打开链接；缺文档映射时字段可能为 None。
    """
    return {
        "kind": "parameter", "key": param["key"],
        "name": param.get("name") or param["key"], "value": param.get("value"),
        "note": note or "参数表记录，可点开出处核对",
        "source": {"doc_title": param.get("doc_title"), "page": param.get("page"),
                   "open_url": param.get("open_url")},
    }


def _price_fact(sku: dict) -> dict:
    """价格事实：来自 shop_sku 售价，不生成出处链接。

    对用户只展示「星澜价」这一商业口径；数据来源仍由 API 的
    ``price.is_mock`` 标记，不在界面上出现内部口径说明。
    """
    return {"kind": "price", "key": "sale_price", "name": "星澜价",
            "value": f"¥{sku['price']['sale']:,.0f}", "note": "商城在售价",
            "source": None}


def _stock_fact(sku: dict) -> dict:
    """库存事实：来自 shop_inventory 汇总。

    有货显示「N 件」，无货显示「暂时缺货」；不暴露具体仓库分布。
    """
    stock = sku["stock"]
    return {"kind": "stock", "key": "available", "name": "现货库存",
            "value": f"{stock['available']} 件" if stock["in_stock"] else "暂时缺货",
            "note": "全国仓可售数量", "source": None}


def _candidate(detail: dict, matched: list[dict], slots: list[Slot],
               energy_unknown: bool = False) -> dict:
    """把一个通过硬约束的商品装成候选卡（含 facts 和中文 reasons）。

    步骤：
        1. 收集槽位/能效命中的参数证据；
        2. 按品类优先级补 1–2 条有出处的参数（避免卡片只有价格）；
        3. 追加价格、库存事实（都标演示数据）；
        4. 用户提了但参数表没有的规格，追加 unknown 事实；
        5. 按事实类型生成 reasons 文案。

    参数：
        detail           store.product_detail 的返回（sku + product.parameters）
        matched          _match_slot/_match_energy 的结果列表
        slots            用户原始槽位，用来计算 unknown_slots
        energy_unknown   用户要能效但参数表没有 → 追加一条 unknown
    """
    sku = detail["sku"]
    product = detail.get("product") or {}
    facts: list[dict] = []
    for item in matched:
        if item["fact"]:
            facts.append(item["fact"])
    unknown_slots = [slot for slot in slots
                     if not any(m["fact"] and m["fact"]["slot"] == slot.label for m in matched)]

    # 按品类优先级补事实，最多补到「命中槽位数 + 2 条」，避免卡片过长。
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

    # 理由文案按事实类型区分：参数带文档名/页码，价格与库存只给商业口径，
    # unknown 只写「暂时无法确认」，绝不写成「不支持」。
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
            reasons.append(f"{fact['name']} {fact['value']}")
        elif fact["kind"] == "stock":
            reasons.append(f"{fact['name']} {fact['value']}")

    return {
        "product_id": sku["product_id"],
        "sku_id": sku["sku_id"],
        # model 保留知识库原名（内部追溯用），display_model 是商城对外展示型号。
        "model": sku["model"],
        "display_model": sku.get("display_model"),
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
    """给候选打排序分，分越高越靠前。

    评分项：
        · 参数证据 +10 / 型号名证据 +6（有出处的优先）；
        · 有货 +2；
        · 参数完整度：最多 +2.5（param_count 封顶 5 条）；
        · 预算贴合度：越接近上限越高，最多 +2。
    分数只用于同品类内排序，不改变硬约束是否通过。
    """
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


def _relaxations(constraints: Constraints, total_in_category: int) -> list[dict]:
    """候选为空时，生成用户可以自己执行的放宽建议。

    返回 ``[{label, value, topic}]``：
        label  展示文案；
        value  点击后作为新一轮用户原话发回的文本；空串表示只能手动改；
        topic  budget / slot / stock / general，便于前端分组。

    只针对用户提过的条件给建议（预算、尺寸、容量、匹数、公斤、有货），
    不主动推荐具体型号，也不偷偷降级条件。
    """
    tips: list[dict] = []
    if constraints.budget_max is not None:
        target = round(constraints.budget_max * 1.2 / 100) * 100
        tips.append({
            "label": f"把预算上限从 ¥{constraints.budget_max:g} 放宽到 ¥{target:g} 左右",
            "value": f"预算 {target:g} 元",
            "topic": "budget",
        })
    for slot in constraints.slots:
        if slot.kind in {"screen_size_in", "monitor_size_in"}:
            target = slot.value + (10 if slot.kind == "screen_size_in" else 3)
            tips.append({"label": f"把尺寸从 {slot.value:g} 英寸放宽到 {target:g} 英寸",
                         "value": f"{target:g} 英寸", "topic": "slot"})
        elif slot.kind == "volume_l":
            target = round(slot.value * 1.15)
            tips.append({"label": f"把容量从 {slot.value:g} L 放宽到 {target:g} L 左右",
                         "value": f"{target:g} 升", "topic": "slot"})
        elif slot.kind == "cooling_w":
            # 制冷量换相邻匹数档位，避免给出 8268W 这种用户不会说的数。
            options = [2600, 3500, 5100, 7200, 12000]
            target = next((value for value in options if value > slot.value), options[-1])
            tips.append({"label": f"把匹数从 {slot.value:g} W 换到约 {target:g} W 的档位",
                         "value": f"{target:g} 瓦", "topic": "slot"})
        elif slot.kind == "wash_kg":
            target = slot.value + 1
            tips.append({"label": f"把洗涤容量从 {slot.value:g} kg 放宽到 {target:g} kg",
                         "value": f"{target:g} 公斤", "topic": "slot"})
    if constraints.in_stock:
        tips.append({"label": "取消「只看有货」，缺货型号也可以先看看",
                     "value": "有货没货都行", "topic": "stock"})
    if not tips and total_in_category:
        tips.append({"label": "减少一个硬性条件，或换一个品类",
                     "value": "", "topic": "general"})
    return tips


def relaxations_for(constraints: Constraints, total_in_category: int) -> list[dict]:
    """放宽建议对工具层同样公开：候选为空时给调用方可直接展示的建议。"""
    return _relaxations(constraints, total_in_category)


def select_candidates(constraints: Constraints, limit: int = 3) -> dict:
    """按约束筛选并装配候选。

    自然语言导购和工具层（toolkit）共用这一份实现：
    先 SQL 过滤品类/预算/库存，再逐商品核对槽位与能效。

    未知参数的处理分两层，避免「查不到就拒答」和「查不到就硬推」两种错误：
        · 候选只差某个附加槽位 → 保留，标注「暂未收录」；
        · 用户明确提出的所有槽位对该商品都拿不出证据 → 不推荐，
          单独计数（unknown_only），由上层在回复里如实说明，
          而不是说「不支持」。
    """
    # 品类总量不叠加预算/库存，用于拒答时说明「一共多少，筛完剩多少」。
    total_in_category = store.list_products(category=constraints.category, limit=1)["total"]
    # 第一层硬过滤放 SQL：品类、预算、库存；最多取 60 个再逐条核对参数。
    listed = store.list_products(
        category=constraints.category,
        min_price=constraints.budget_min,
        max_price=constraints.budget_max,
        in_stock=constraints.in_stock or None,
        limit=60,
    )
    candidates: list[dict] = []
    # 一次取回这批候选的知识库参数：逐个调用 product_detail 会重复扫文档全表，
    # 扩容到 300+ 商品后单次推荐会超过 Agent 单轮软超时。
    knowledge_map = catalog.products_by_ids(
        [sku["product_id"] for sku in listed["products"]])
    # 用户提了槽位、但该商品对所有槽位都只有 unknown 的数量：
    # 这些商品不能当推荐结果（没有一条能对上用户的条件），
    # 但要在回复里说明「暂未收录」，与「不支持」区分开。
    unknown_only = 0
    for sku in listed["products"]:
        # 列表接口已经带回价格、库存与展示型号，这里只补知识库参数。
        product = knowledge_map.get(sku["product_id"])
        if product is None:
            continue
        # 第二层硬过滤：槽位与能效。参数缺失不算 mismatch，保留并标 unknown。
        detail = {"sku": sku, "product": product}
        matched = [_match_slot(slot, detail) for slot in constraints.slots]
        energy = _match_energy(detail, constraints.energy_level,
                               constraints.excluded_energy_levels)
        if any(item["status"] == "mismatch" for item in matched) or energy["status"] == "mismatch":
            continue
        # 所有槽位都拿不出证据 → 不算候选，只计数。至少命中一个槽位才保留，
        # 这样「1.5 匹空调」不会把制冷量未知的机器当成 1.5 匹推给用户。
        if constraints.slots and all(item["status"] == "unknown" for item in matched):
            unknown_only += 1
            continue
        if energy["fact"]:
            matched.append(energy)
        candidate = _candidate(detail, matched, constraints.slots,
                               energy_unknown=energy["status"] == "unknown")
        # 场景只带它真正要比较的参数，避免把整张参数表塞进每个候选。
        scenario_keys = scenarios.parameter_keys(constraints.scenario,
                                                  constraints.category)
        if scenario_keys:
            candidate["parameters"] = {
                param["key"]: {"value": param.get("value"),
                               "source": {"doc_title": param.get("doc_title"),
                                          "page": param.get("page"),
                                          "open_url": param.get("open_url")}}
                for param in (detail.get("product") or {}).get("parameters") or []
                if param.get("key") in scenario_keys
            }
        candidates.append(candidate)

    # 排序只影响展示顺序；limit 限制在 1–6，避免一次返回过多卡片。
    candidates.sort(key=lambda item: _score(item, constraints), reverse=True)
    # 场景加权在同品类内重排；参数缺失的候选保留，不会被场景剔除。
    scenarios.annotate(candidates, constraints.scenario, constraints.category)
    # total_matched 是截断前的通过数：用于验收「否定后候选数严格变少」，
    # 也便于前端说明「共匹配 N 个，展示前 M 个」。
    total_matched = len(candidates)
    return {
        "candidates": candidates[:max(1, min(limit, 6))],
        "total_in_category": total_in_category,
        "total_matched": total_matched,
        # 因槽位信息未收录而未列入推荐的商品数（回复里要如实告知）
        "unknown_only": unknown_only,
    }


# ------------------------------------------------------------
# ④ 主流程
# ------------------------------------------------------------

def _trace(tool: str, args: dict, result: dict, started: float) -> list[dict]:
    """记录一次工具调用，返回前端「本次依据」面板用的列表。

    字段：
        step        调用序号（当前单轮只有 1 步，多轮扩展时递增）；
        tool        工具名，如 search_products / search_docs；
        args        实际入参（已归一化，不含用户原话之外的敏感信息）；
        result      结果摘要（候选数、品类总量或原文段数），不是完整结果；
        elapsed_ms  耗时，仅展示，不参与确定性比较。

    started 是调用前的 time.perf_counter() 时间点。
    """
    return [{
        "step": 1, "tool": tool,
        "args": args, "result": result,
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
    }]


def guide(message: str, limit: int = 3, extractor: str = "rule") -> dict:
    """导购主入口：一句话 → 推荐/资料/拒答，返回统一结构。

    参数：
        message    用户原始输入，1–500 字（HTTP 层已校验）。
        limit      最多返回几个候选，最终限制在 1–6。
        extractor  rule   = 规则抽取（默认，确定性、零网络）；
                   llm    = 模型抽取，任何失败自动回退规则；
                   replay = 回放录制结果，只供测试，不联网。

    返回字段：
        mode          recommend（选型）或 knowledge（资料检索）；
        constraints   抽取出的约束 dict；
        candidates    候选列表（knowledge 模式为空）；
        sources       原文片段（仅 knowledge 模式）；
        refused       是否没有可用结果；
        reply         给用户看的中文回复；
        next_question 下一轮追问（可能为空）；
        relaxations   无候选时的放宽建议；
        trace         工具调用记录；
        extractor     抽取来源与回退原因；
        notice        数据口径提醒（演示数据 / 原文检索）。

    分流顺序：空输入 → 抽取 → 资料类问题 → 歧义品类 → 未识别品类 →
    正常筛选 → 无候选拒答 / 有候选返回。
    """
    if extractor not in {"rule", "llm", "replay"}:
        raise ValueError(f"未知抽取方式：{extractor}")
    message = (message or "").strip()
    if not message:
        # 空输入不报错：给一句追问即可，保持前端交互连贯。
        return {
            "mode": "recommend",
            "message": message, "constraints": None, "candidates": [], "refused": True,
            "reply": "请先说说你想看什么：品类、预算，或者使用场景都可以。",
            "next_question": "你想看哪类家电？",
            "relaxations": [], "trace": [], "notice": store.DEMO_NOTICE,
            "extractor": {"source": "rule", "mode": "rule",
                          "fallback": False, "reason": ""},
        }

    constraints, meta = extract(message, extractor)
    return respond(constraints, message, limit, meta)


def extract(message: str, extractor: str = "rule") -> tuple[Constraints, dict]:
    """按指定方式抽取约束，返回 (约束, 来源元信息)。

    三种方式：
        rule    纯规则，零网络，回归可逐字段核对（默认）；
        llm     模型优先，任何失败回退规则；
        replay  回放录制结果，只供测试，不联网。

    P3-C 会话层复用这个入口，保证单轮与多轮使用同一套抽取和回退逻辑。
    未知方式抛 ValueError，由 HTTP 层转成 400。
    """
    if extractor not in {"rule", "llm", "replay"}:
        raise ValueError(f"未知抽取方式：{extractor}")
    if extractor == "rule":
        # 确定性路径：不联网，结果可逐字段回归。
        return parse_constraints(message), {
            "source": "rule", "mode": "rule", "fallback": False, "reason": ""}
    # 延迟导入：extractor 依赖 guide 的 Constraints，避免模块级循环引用。
    from . import extractor as extractor_module
    if extractor == "replay":
        return extractor_module.extract_constraints(message, mode="replay")
    return extractor_module.extract_or_fallback(message)


def _respond(constraints: Constraints, message: str, limit: int = 3,
             meta: dict | None = None) -> dict:
    """用已解析好的约束跑完分流，返回统一结构（不带 P4 附加提示）。

    P3-C 会话层会先把多轮约束合并成同一个 Constraints，再调用这里；
    单轮 ``guide()`` 也走这条路径，保证多轮与单轮的推荐、拒答、
    资料检索行为完全一致，不存在两套规则。

    参数：
        constraints  已合并/已抽取的硬约束；
        message      本轮用户原话（资料检索和回复文案要用）；
        limit        最多返回几个候选，内部再夹到 1–6；
        meta         抽取来源（rule / llm / replay），缺省按规则标注。
    """
    meta = meta or {"source": "rule", "mode": "rule",
                    "fallback": False, "reason": ""}
    # 分流 1：故障/说明书类问题走资料检索，不做商品筛选，也不生成结论。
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
            "extractor": meta,
            "notice": "原文检索，未做生成式改写",
        }
    # 分流 2：同时提到多个品类 → 请用户二选一，不猜。
    if constraints.ambiguous_categories:
        return {
            "mode": "recommend",
            "message": message, "constraints": constraints.to_dict(), "candidates": [],
            "refused": True,
            "reply": f"你提到了多个品类：{'、'.join(constraints.ambiguous_categories)}。"
                     "一次先看一个品类，推荐会更准确。",
            "next_question": "这次先看哪一个品类？",
            "relaxations": [], "trace": [], "extractor": meta,
            "notice": store.DEMO_NOTICE,
        }
    # 分流 3：一个品类都没识别出来 → 追问品类，不返回全站商品。
    if not constraints.category:
        return {
            "mode": "recommend",
            "message": message, "constraints": constraints.to_dict(), "candidates": [],
            "refused": True,
            "reply": "我还没判断出你想看哪类家电。可以告诉我「电视 / 冰箱 / 空调 / 洗衣机 / 显示器」。",
            "next_question": "你想看哪类家电？",
            "relaxations": [], "trace": [], "extractor": meta,
            "notice": store.DEMO_NOTICE,
        }

    started = time.perf_counter()
    selection = select_candidates(constraints, limit)
    candidates = selection["candidates"]
    total_in_category = selection["total_in_category"]
    total_matched = selection["total_matched"]
    trace = _trace("search_products", {
        "category_id": constraints.category,
        "budget_min": constraints.budget_min,
        "budget_max": constraints.budget_max,
        "in_stock": constraints.in_stock,
        "slots": [slot.to_dict() for slot in constraints.slots],
        "energy_level": constraints.energy_level,
        "limit": limit,
    }, {"candidates": len(candidates), "total_in_category": total_in_category,
        "total_matched": total_matched, "refused": not candidates}, started)

    # 分流 4：有品类但筛不出候选 → 如实说明数量，并给可执行的放宽建议。
    if not candidates:
        reply = (f"在 {constraints.category_name} 的 {total_in_category} 个在售型号里，"
                 f"没有找到同时满足「{constraints.summary()}」的型号。")
        # 槽位信息缺失不等于「不支持」：把这类商品数量说清楚，避免用户误以为没有。
        unknown_only = selection.get("unknown_only", 0)
        if unknown_only:
            labels = "、".join(slot.label for slot in constraints.slots)
            reply += (f"另有 {unknown_only} 款的{labels}暂未收录，"
                      "无法确认是否满足，所以没有列入推荐。")
        return {
            "mode": "recommend",
            "message": message, "constraints": constraints.to_dict(), "candidates": [],
            "refused": True, "reply": reply,
            "next_question": "要放宽哪个条件再试一次？",
            "relaxations": _relaxations(constraints, total_in_category),
            "matched_total": 0,
            "trace": trace,
            "extractor": meta,
            "notice": store.DEMO_NOTICE,
        }

    # 分流 5：有候选。没提预算时顺手追问一次，但不阻断展示。
    reply = (f"按「{constraints.summary()}」在 {total_in_category} 个在售"
             f"{constraints.category_name}里筛出 {len(candidates)} 个候选。"
             "推荐理由只引用参数表、产品资料与商城在售价；没有收录的规格会明确标注。")
    unknown_only = selection.get("unknown_only", 0)
    if unknown_only:
        labels = "、".join(slot.label for slot in constraints.slots)
        reply += (f"另有 {unknown_only} 款的{labels}暂未收录，"
                  "无法确认是否满足，已排除在推荐之外。")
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
        "matched_total": total_matched,
        "trace": trace,
        "extractor": meta,
        "notice": store.DEMO_NOTICE,
    }


def respond(constraints: Constraints, message: str, limit: int = 3,
            meta: dict | None = None) -> dict:
    """在基础分流结果上追加 P4 的提示：场景、否定警告、被忽略的第二意图。

    单独包一层而不是改 ``_respond`` 的每个 return：
    所有分流路径都会自动获得同样的附加信息，不会漏掉某一条分支。
    """
    result = _respond(constraints, message, limit, meta)

    # 场景命中时附上偏好与出处；参数只影响排序，不改变硬筛选。
    info = scenarios.describe(constraints.scenario, constraints.category)
    if info is not None:
        info["matched_keywords"] = list(constraints.scenario_keywords)
        result["scenario"] = info
    else:
        result["scenario"] = None

    extras: list[str] = []
    if constraints.negation_warning:
        extras.append(constraints.negation_warning)
    multi = multi_intent.analyze(message)
    if multi:
        extras.append(multi["note"])

    # 生成层：只有「模型抽取成功」且进入商品推荐分支时才改写正文。
    # 规则抽取、资料检索、歧义追问都保持模板原文，避免多一次模型调用，
    # 也保证确定性回归用例不受网络影响。
    composed = None
    if (meta.get("source") == "llm"
            and result.get("mode") == "recommend"
            and (result.get("constraints") or {}).get("category")):
        composed = narrative.compose_guide_reply(
            message=message, result=result,
            scenario=result.get("scenario"), extras=extras)

    if composed:
        # 模型正文 + 系统固定附加提示；extras 不交给模型自由发挥。
        result["reply"] = " ".join([composed, *extras]).strip()
        # 是否追问预算已写进正文（ask_budget），清掉模板追问避免重复。
        result["next_question"] = ""
        result["compose"] = "llm"
        result["notice"] = "正文由模型基于数据库结果改写，型号、价格与出处未做改动"
    else:
        if extras:
            result["reply"] = (result.get("reply", "").rstrip() + " " + " ".join(extras)).strip()
        result["compose"] = "template"
    return result
