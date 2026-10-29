"""LLM 约束抽取（P3-B2）：模型只负责「听懂」，不负责「事实」。

分工：
    · LLM 把一句话解析成 JSON 草稿（品类/预算/槽位/能效/歧义）；
    · Pydantic + 本地范围校验决定草稿是否可用；
    · 任何一步失败（没 key、超时、JSON 不合法、字段越界）都回退规则抽取，
      用户拿到的仍然是同一套 Constraints，导购流程不受影响。

回归不烧配额：
    · ``scripts/shop_llm_record.py`` 把 19 题的真实响应录成
      ``scripts/fixtures/shop_llm_extractions.json``；
    · 测试用 ``mode="replay"`` 回放，不联网；
    · 只有设置 ``SHOP_LLM_LIVE=1`` 时才跑真实模型。
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from ..serve import llm
from . import guide, store

PROJECT_ROOT = Path(__file__).resolve().parents[3]
FIXTURE_PATH = PROJECT_ROOT / "scripts" / "fixtures" / "shop_llm_extractions.json"

SLOT_KINDS = ("screen_size_in", "monitor_size_in", "volume_l", "cooling_w", "wash_kg")

# 槽位的合理物理范围 (最小值, 最大值)。模型偶尔会把「3 匹」直接当 cooling_w，
# 超出范围就判草稿无效并回退规则，避免用荒谬参数去筛商品。
SLOT_RANGES: dict[str, tuple[float, float]] = {
    "screen_size_in": (20, 120),
    "monitor_size_in": (15, 60),
    "volume_l": (50, 900),
    "cooling_w": (1000, 25000),
    "wash_kg": (1, 30),
}
# 能效等级白名单：模型可能输出「一级能效」，校验后会去掉「能效」再比对
ENERGY_LEVELS = ("一级", "二级", "三级")
PI_TO_W = guide.PI_TO_W  # 匹→瓦换算表，与规则抽取共用一份


class ExtractionError(RuntimeError):
    """LLM 抽取失败；调用方负责回退规则。

    覆盖：调用失败、返回不是 JSON、字段校验失败、品类越界。
    统一成一种异常，``extract_or_fallback`` 只需捕获一次。
    """


# ------------------------------------------------------------
# 草稿结构：字段名与 Constraints 对齐，但不含任何中文文案
# ------------------------------------------------------------

class SlotDraft(BaseModel):
    """模型输出里的单个槽位。

    kind   槽位类型，只能是 SLOT_KINDS 里的值；
    value  归一化后的数值（匹数应已换算成 W）。
    """

    # extra="forbid"：模型多输出未定义字段直接判非法，
    # 防止「看起来解析成功、其实塞了奇怪字段」的情况悄悄过关。
    model_config = ConfigDict(extra="forbid")
    kind: Literal["screen_size_in", "monitor_size_in", "volume_l",
                  "cooling_w", "wash_kg"]
    value: float = Field(..., gt=0)


class ExtractionDraft(BaseModel):
    """模型输出的一句话解析草稿，经校验后才允许转成 Constraints。

    字段：
        category               唯一品类 id；说不清或没提为 None
        budget_min / max       预算区间（元），缺省 None
        slots                  最多 3 个结构化槽位
        energy_level           能效等级「一级/二级/三级」
        in_stock               用户是否要求现货
        ambiguous_categories   同时提到多个品类时列出它们；与 category 互斥
    """

    model_config = ConfigDict(extra="forbid")
    category: str | None = None
    # 上限 100 万：挡住模型把「1万」算成 1 亿这类数量级错误
    budget_min: float | None = Field(None, ge=0, le=1_000_000)
    budget_max: float | None = Field(None, ge=0, le=1_000_000)
    slots: list[SlotDraft] = Field(default_factory=list, max_length=3)
    energy_level: str | None = None
    in_stock: bool = False
    ambiguous_categories: list[str] = Field(default_factory=list, max_length=5)

    @model_validator(mode="after")
    def _shape(self) -> "ExtractionDraft":
        """结构层面的合理性校验，全部不通过就抛 ValueError。

        检查项：
            ① 预算不能反序；
            ② 同一槽位不能出现两次（否则筛选取哪个值不明确）；
            ③ 槽位数值必须落在 SLOT_RANGES 内；
            ④ 能效等级必须合法，并归一化掉多余的「能效」二字。
        """
        if (self.budget_min is not None and self.budget_max is not None
                and self.budget_min > self.budget_max):
            raise ValueError("budget_min 不能大于 budget_max")
        kinds = [slot.kind for slot in self.slots]
        if len(set(kinds)) != len(kinds):
            raise ValueError("同一槽位不能重复")
        for slot in self.slots:
            low, high = SLOT_RANGES[slot.kind]
            if not low <= slot.value <= high:
                raise ValueError(f"{slot.kind} 的取值 {slot.value:g} 超出范围")
        if self.energy_level:
            level = self.energy_level.replace("能效", "").strip()
            if level not in ENERGY_LEVELS:
                raise ValueError(f"能效等级不合法：{self.energy_level}")
            self.energy_level = level  # 就地归一化，下游只认「一级/二级/三级」
        return self


@lru_cache(maxsize=1)
def _categories() -> list[dict]:
    """品类列表缓存：抽取过程中会反复用到，进程内只查一次库。"""
    return store.categories()


def _category_map() -> dict[str, str]:
    """品类 id → 中文名，用于校验合法性以及给 Constraints 填 category_name。"""
    return {category["id"]: category["name"] for category in _categories()}


def _check_categories(draft: ExtractionDraft) -> None:
    """品类白名单校验：模型可能编出不存在的品类 id。

    规则：
        · category 非空时必须在白名单内；
        · ambiguous_categories 的每一项也必须在白名单内；
        · 二者不能同时非空（要么确定，要么歧义）。
    """
    allowed = set(_category_map())
    if draft.category is not None and draft.category not in allowed:
        raise ExtractionError(f"品类不在支持范围：{draft.category}")
    for category_id in draft.ambiguous_categories:
        if category_id not in allowed:
            raise ExtractionError(f"歧义品类不在支持范围：{category_id}")
    if draft.category and draft.ambiguous_categories:
        raise ExtractionError("category 与 ambiguous_categories 不能同时非空")


# ------------------------------------------------------------
# Prompt
# ------------------------------------------------------------

# 系统提示词：只描述「怎么把中文翻成字段」，不提供任何商品事实。
# 预算语义是这里最容易出错的部分，所以逐条列出边界情况（万、左右、区间、裸价格）。
SYSTEM_PROMPT = """你是家电导购的需求解析器。只输出一个 JSON 对象，不要解释、不要 Markdown。

可选品类 category_id：
tv=电视，refrigerator=冰箱，air_conditioner=空调，washer=洗衣机，monitor=显示器。

可用槽位 slots[].kind：
- screen_size_in：电视屏幕尺寸（英寸）
- monitor_size_in：显示器尺寸（英寸）
- volume_l：冰箱容积（升）
- cooling_w：空调制冷量（W）。1匹=2600，1.5匹=3500，2匹=5100，3匹=7200，5匹=12000
- wash_kg：洗衣机容量（公斤）

预算 budget_min / budget_max（人民币元）：
- 「以内/以下/不超过/最多」→ budget_max
- 「以上/起步」→ budget_min
- 「左右/上下/附近」→ budget_max = 目标值 × 1.1
- 「3000-5000」→ budget_min=3000，budget_max=5000
- 「预算5000」「价格5000」没有左右/以内字样时，budget_max=5000，不要加余量
- 只说「7999元」这种没有「预算」字样、也不是区间的价格 → 视为预算上限，budget_max = 7999 × 1.1
- 「1万」「1.2万」→ 先换算成 10000 / 12000，再按上面的规则处理

其他规则：
- 用户没提到的字段：数值填 null，数组填 []，in_stock 填 false；不要猜。
- 同时提到两个及以上品类时，category 填 null，ambiguous_categories 填这些品类 id。
- 只说一个品类时，ambiguous_categories 为 []。
- energy_level 只填「一级」「二级」「三级」之一，或 null。
- 用户说「有货/现货/现在能买」时 in_stock=true。

只允许这些字段，输出格式：
{"category": null, "budget_min": null, "budget_max": null,
 "slots": [{"kind": "volume_l", "value": 300}],
 "energy_level": null, "in_stock": false, "ambiguous_categories": []}
"""


# ------------------------------------------------------------
# 调用与校验
# ------------------------------------------------------------

def _strip_fence(text: str) -> str:
    """去掉模型可能多包的 Markdown 代码围栏（```json ... ```）。

    即使提示词要求只输出 JSON，模型仍常加围栏；这里做一次宽容处理。
    """
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _parse_draft(raw: str) -> ExtractionDraft:
    """把模型返回的原始文本解析成已校验的 ExtractionDraft。

    步骤：
        ① 去围栏后 json.loads，失败 → ExtractionError；
        ② 顶层必须是对象（数组/字符串都算错）；
        ③ Pydantic 校验字段与取值，失败只回传第一条错误，避免刷屏；
        ④ 品类白名单校验。
    """
    try:
        payload = json.loads(_strip_fence(raw))
    except json.JSONDecodeError as exc:
        raise ExtractionError(f"返回不是合法 JSON：{exc.msg}") from exc
    if not isinstance(payload, dict):
        raise ExtractionError("返回的 JSON 不是对象")
    try:
        draft = ExtractionDraft.model_validate(payload)
    except ValidationError as exc:
        first = exc.errors()[0]
        raise ExtractionError(f"字段校验失败：{first['msg']}") from exc
    _check_categories(draft)
    return draft


def live_draft(message: str) -> ExtractionDraft:
    """真实调用模型；失败一律抛 ExtractionError，由上层回退。

    解析任务要稳定复现：temperature=0；500 tokens 足够输出一个 JSON；
    45 秒超时避免一次慢请求把导购页面挂住。
    """
    config = replace(llm.LLMConfig.from_settings(),
                     temperature=0.0, max_tokens=500, timeout=45)
    try:
        raw = llm.chat(SYSTEM_PROMPT, message, cfg=config, json_mode=True)
    except llm.LLMError as exc:
        raise ExtractionError(f"模型调用失败：{exc}") from exc
    return _parse_draft(raw)


def replay_draft(message: str) -> ExtractionDraft:
    """用录制好的 fixture 回放，回归测试不联网、不烧配额。

    fixture 的 items 是 {问题原文: 模型返回的 JSON}；
    回放同样走 _parse_draft，所以校验逻辑和真实调用完全一致。
    """
    if not FIXTURE_PATH.is_file():
        raise ExtractionError("没有录制文件，先跑 scripts/shop_llm_record.py")
    payload = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    item = (payload.get("items") or {}).get(message)
    if item is None:
        raise ExtractionError("录制文件里没有这条问题")
    return _parse_draft(json.dumps(item, ensure_ascii=False))


def to_constraints(message: str, draft: ExtractionDraft) -> guide.Constraints:
    """把已校验的草稿转成导购流程统一使用的 Constraints。

    · category_name 用中文名，供摘要展示；
    · raw 填格式化数值，仅作展示用，筛选只看 kind/value；
    · ambiguous_categories 转换时由 id 映射成中文名。
    """
    names = _category_map()
    return guide.Constraints(
        message=message,
        category=draft.category,
        category_name=names.get(draft.category) if draft.category else None,
        budget_min=draft.budget_min,
        budget_max=draft.budget_max,
        slots=[guide.Slot(kind=slot.kind, value=slot.value, raw=f"{slot.value:g}")
               for slot in draft.slots],
        energy_level=draft.energy_level,
        in_stock=draft.in_stock,
        ambiguous_categories=[names[category_id]
                              for category_id in draft.ambiguous_categories],
    )


def extract_constraints(message: str,
                        mode: Literal["llm", "replay"] = "llm"
                        ) -> tuple[guide.Constraints, dict]:
    """抽取约束并附带来源元信息。

    meta 字段：
        source    llm
        mode      llm（真实调用）/ replay（回放 fixture）
        fallback  固定 False —— 走到这里说明抽取成功
        reason    空串
    """
    draft = live_draft(message) if mode == "llm" else replay_draft(message)
    meta = {"source": "llm", "mode": mode, "fallback": False, "reason": ""}
    return to_constraints(message, draft), meta


def extract_or_fallback(message: str) -> tuple[guide.Constraints, dict]:
    """LLM 优先，失败回到规则；返回值带上来源，方便页面和评测核对。

    任何异常（缺 key、超时、JSON 非法、越界）都回退到
    ``guide.parse_constraints``，保证导购永远可用；
    回退原因截断到 300 字，既够排查又不会把整段堆栈塞进响应。
    """
    try:
        return extract_constraints(message, mode="llm")
    except Exception as exc:  # noqa: BLE001 - 任何失败都不该让导购不可用
        constraints = guide.parse_constraints(message)
        return constraints, {
            "source": "rule",
            "mode": "rule",
            "fallback": True,
            "reason": f"{type(exc).__name__}: {exc}"[:300],
        }
