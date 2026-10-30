"""否定表达（P4）：只支持「能效」和「品类」两个维度。

为什么只做两个维度
------------------
规则抽取目前只认品类、预算、槽位、能效、有货。品牌/颜色/安装方式根本
没有解析，给它们做否定会自相矛盾——正向都不认识，否定更无从谈起。

作用域规则（写死，不做语义猜测）
--------------------------------
否定词只否定**紧邻的名词短语**，不跨越标点和「的」字：

    「不要一级能效的冰箱」→ 否定 energy_level=一级，不是否定冰箱
    「除了空调」          → 否定 category=air_conditioner
    「不要冰箱」          → 否定 category=refrigerator

识别不确定时**放弃否定**，返回 warning，按正向解析。错误否定是沉默的
错误（用户看不出系统删了什么），比明确说「没懂」危险得多。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# 否定词。按长度降序排列，避免「不要」先匹配掉「不想要」的一部分。
NEGATION_WORDS = ("不想要", "不想要", "不要", "别要", "除了", "排除", "不含", "去掉")

# 能效等级的口语写法。只认紧邻否定词出现的等级。
ENERGY_LEVELS = ("一级", "二级", "三级")

# 品类口语词。与 guide.CATEGORY_KEYWORDS 保持同一套 id，
# 这里不 import guide，避免 guide -> negation -> guide 的循环引用。
DEFAULT_CATEGORY_TERMS: dict[str, tuple[str, ...]] = {
    "tv": ("电视", "智屏", "液晶电视", "大屏"),
    "refrigerator": ("冰箱", "冷藏", "冷冻"),
    "air_conditioner": ("空调", "挂机", "柜机", "冷暖"),
    "washer": ("洗衣机", "洗烘", "滚筒", "波轮"),
    "monitor": ("显示器", "电竞屏", "办公屏"),
    "smart_lock": ("智能门锁", "智能锁", "指纹锁", "密码锁", "门锁"),
}

# 句读：否定作用域遇到这些字符就结束，避免把后半句的条件也否掉。
CLAUSE_BREAKS = "，。；！？,.;!?"


@dataclass
class NegationResult:
    """一句话里的否定解析结果。

    字段：
        energy_levels  要排除的能效等级（如 ["一级"]）；
        categories     要排除的品类 id（如 ["refrigerator"]）；
        warning        放弃否定时的提示；空串表示正常执行；
        abandoned      是否因为复杂句放弃了否定。
    """

    energy_levels: list[str] = field(default_factory=list)
    categories: list[str] = field(default_factory=list)
    warning: str = ""
    abandoned: bool = False

    def to_dict(self) -> dict:
        """转成 JSON 结构，供 Constraints/API 返回。"""
        return {"energy_levels": list(self.energy_levels),
                "categories": list(self.categories),
                "warning": self.warning, "abandoned": self.abandoned}


def _category_terms(categories: dict[str, tuple[str, ...]] | None) -> dict[str, tuple[str, ...]]:
    """合并调用方传入的品类词与内置词表。

    调用方（guide）会传入数据库里的品类中文名，避免配置改名后否定失效；
    内置词表保证独立调用 negation.analyze 时也能工作。
    """
    merged = dict(DEFAULT_CATEGORY_TERMS)
    for cid, words in (categories or {}).items():
        merged[cid] = tuple(dict.fromkeys((*merged.get(cid, ()), *words)))
    return merged


def _immediate_clause(message: str, start: int) -> str:
    """取否定词之后到最近句读之前的片段，作为作用域候选。"""
    end = len(message)
    for index in range(start, len(message)):
        if message[index] in CLAUSE_BREAKS:
            end = index
            break
    return message[start:end]


def _has_two_categories(text: str, terms: dict[str, tuple[str, ...]]) -> bool:
    """判断片段里是否出现了两个及以上品类，用于识别「空调和冰箱」这类复杂句。"""
    found = set()
    for cid, words in terms.items():
        if any(word in text for word in words):
            found.add(cid)
    return len(found) >= 2


def analyze(message: str,
            categories: dict[str, tuple[str, ...]] | None = None) -> NegationResult:
    """解析否定表达，返回排除项或「放弃否定」的警告。

    实现步骤：
        1. 逐个找否定词；
        2. 取否定词之后到句读之前的片段；
        3. 片段开头紧邻的是能效等级 → 排除能效；
        4. 否则开头紧邻的是品类词 → 排除品类；
        5. 片段里同时出现两个品类（如「空调和冰箱」）→ 复杂句，整句放弃否定；
        6. 否定词后既不是能效也不是品类 → 放弃否定并给出提示。

    只处理一层否定；多个否定词各自独立判断，结果取并集。
    """
    terms = _category_terms(categories)
    result = NegationResult()
    text = message or ""
    matched = False

    for word in NEGATION_WORDS:
        start = 0
        while True:
            index = text.find(word, start)
            if index < 0:
                break
            start = index + len(word)
            clause = _immediate_clause(text, start).strip()
            if not clause:
                continue

            # 复杂句优先判断：一个否定片段里出现两个品类，作用域就说不清。
            # 例：「不要一级能效的空调和冰箱」——能效和两个品类混在一起，
            # 无法确定用户到底想排除哪一个，整句放弃。
            if _has_two_categories(clause, terms):
                result.abandoned = True
                result.warning = "没理解你的排除条件，已按原话筛选。"
                result.energy_levels = []
                result.categories = []
                return result

            # ① 紧邻能效等级（允许「一级能效」「一级」两种写法）。
            energy = re.match(r"^(一级|二级|三级)\s*(?:能效)?", clause)
            if energy:
                result.energy_levels.append(energy.group(1))
                matched = True
                continue

            # ② 紧邻品类词。只取最开头命中的那个品类，后面的「的冰箱」
            # 不会因为出现在片段里就被否定。
            for cid, words in terms.items():
                if any(clause.startswith(name) for name in words):
                    result.categories.append(cid)
                    matched = True
                    break
            else:
                # ③ 否定词后面不是能效/品类：按「没理解」处理，不执行否定。
                if "的" not in clause and not any(ch.isdigit() for ch in clause):
                    result.abandoned = True
                    result.warning = "没理解你的排除条件，已按原话筛选。"
                    continue

    # 去重但保持顺序，方便回显。
    result.energy_levels = list(dict.fromkeys(result.energy_levels))
    result.categories = list(dict.fromkeys(result.categories))
    if not matched and not result.warning:
        result.abandoned = False
    return result
