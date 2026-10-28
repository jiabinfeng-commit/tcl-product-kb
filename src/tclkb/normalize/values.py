"""
值归一化（Value Normalization）。

为什么值归一化是"必须有"而不是"最好有"？
--------------------------------------
因为它的产出直接决定**参数对比功能能不能做**。

    型号A：刷新率 144Hz
    型号B：刷新率 144 赫兹      ← 写法不同
    型号C：刷新率 144HZ

如果三个值原样存进库，"筛选 144Hz 以上的电视"会漏掉 B 和 C。

三层归一化
----------
  ① 数值 + 单位分离：   "144Hz"        → (144.0, "hz")
  ② 数值归一化：        "1.5万"        → (15000.0, "")
                       "10公斤"       → (10.0, "kg")
  ③ 枚举归一化：        "UHD"/"4K"     → "4K"
                        "一级能效"     → "一级"

输出保留「原始值 + 归一化值」两套：
    value_raw   保真，用于展示和溯源
    value_num   数值，用于比较、筛选、排序
    value_text  归一化文本，用于精确匹配
**三个都存，不是冗余，是三种用途。**
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..config.schemas import ParameterDef, ValueType

# ============================================================
# 单位别名表：各种写法 → 标准单位
# ============================================================

UNIT_ALIASES: dict[str, str] = {
    # 频率
    "hz": "hz", "HZ": "hz", "Hz": "hz", "赫兹": "hz", "赫": "hz",
    # 电压
    "v": "v", "V": "v", "伏": "v", "伏特": "v",
    # 电流
    "a": "a", "A": "a", "安": "a", "安培": "a",
    # 功率
    "w": "w", "W": "w", "瓦": "w", "瓦特": "w",
    # 声压
    "db": "db", "dB": "db", "DB": "db", "分贝": "db",
    # 质量
    "kg": "kg", "KG": "kg", "Kg": "kg", "公斤": "kg", "千克": "kg",
    # 容积
    "l": "l", "L": "l", "升": "l", "公升": "l",
    # 长度（屏幕）
    "英寸": "inch", "寸": "inch", "吋": "inch", "inch": "inch", "in": "inch",
    # 面积
    "㎡": "m2", "m2": "m2", "M2": "m2", "平方米": "m2", "平米": "m2",
    # 转速
    "rpm": "rpm", "RPM": "rpm", "转/分": "rpm", "转每分": "rpm",
    # 压强
    "pa": "pa", "Pa": "pa", "PA": "pa", "帕": "pa", "帕斯卡": "pa",
    # 时间
    "ms": "ms", "MS": "ms", "毫秒": "ms",
    "个月": "month", "月": "month",
    # 匹数（空调）
    "匹": "hp", "p": "hp", "HP": "hp",
    # 像素（分辨率用）
    "万像素": "wanpx", "万": "wan",
}

# 数值倍率
MULTIPLIERS: dict[str, float] = {
    "万": 1e4, "千": 1e3, "k": 1e3, "K": 1e3,
}

# 中文数词 → 阿拉伯数字
# 为什么需要：说明书里真实存在「百级分区背光」这种写法，
# 纯数字正则抓不到，会被判成"数值型但未找到数字"。
CJK_NUMERALS: dict[str, float] = {
    "十": 10, "百": 100, "千": 1000, "万": 10000,
}


# ============================================================
# 枚举别名表：非标准写法 → 标准枚举值
# ============================================================
# 只覆盖实测见过的写法。新增品类时在这里追加，或改用配置驱动。

ENUM_ALIASES: dict[str, dict[str, str]] = {
    "resolution": {
        "4K": "4K", "UHD": "4K", "超高清": "4K", "3840X2160": "4K", "3840×2160": "4K",
        "1080P": "1080P", "FHD": "1080P", "全高清": "1080P", "1920X1080": "1080P",
        "720P": "720P", "HD": "720P", "高清": "720P",
        "8K": "8K", "7680X4320": "8K",
        "2K": "2K", "QHD": "2K", "1440P": "2K",
    },
    "energy_level": {
        "一级": "一级", "1级": "一级", "一级能效": "一级", "一级节能": "一级",
        "二级": "二级", "2级": "二级", "二级能效": "二级",
        "三级": "三级", "3级": "三级", "三级能效": "三级",
        "四级": "四级", "4级": "四级",
        "五级": "五级", "5级": "五级",
    },
    "cooling_type": {"风冷": "风冷", "风冷无霜": "风冷", "直冷": "直冷", "混冷": "混冷"},
    "inverter": {
        "变频": "变频", "全直流变频": "变频", "直流变频": "变频",
        "定频": "定频", "定速": "定频",
    },
    "heating": {"冷暖": "冷暖", "冷暖型": "冷暖", "单冷": "单冷", "单冷型": "单冷"},
    "wash_type": {"滚筒": "滚筒", "滚筒式": "滚筒", "波轮": "波轮", "波轮式": "波轮"},
    "security_level": {
        "A级": "A级", "B级": "B级", "C级": "C级", "超B级": "超B级",
        "A": "A级", "B": "B级", "C": "C级",
    },
}

# 布尔值的各种说法
TRUE_WORDS = {"支持", "有", "是", "yes", "y", "√", "✓", "具备", "内置"}
FALSE_WORDS = {"不支持", "无", "否", "no", "n", "×", "x", "✗", "没有"}


# ============================================================
# 结果
# ============================================================

@dataclass(slots=True)
class NormalizedValue:
    value_raw: str = ""
    value_num: float | None = None
    value_text: str = ""
    unit: str = ""
    enum_value: str = ""
    warnings: list[str] = field(default_factory=list)
    # 范围值和不同测试基准的量值可以展示，但不能按配置单位参与 SQL 标量比较。
    preserved_only: bool = False

    @property
    def is_empty(self) -> bool:
        return self.value_num is None and not self.value_text

    def to_dict(self) -> dict:
        d: dict = {"value_raw": self.value_raw}
        if self.value_num is not None:
            d["value_num"] = self.value_num
        if self.value_text:
            d["value_text"] = self.value_text
        if self.unit:
            d["unit"] = self.unit
        if self.enum_value:
            d["enum_value"] = self.enum_value
        if self.warnings:
            d["warnings"] = self.warnings
        return d


# ============================================================
# 工具
# ============================================================

_FULLWIDTH_NUM = str.maketrans("０１２３４５６７８９．", "0123456789.")

# 抓「数值 + 可选单位」：12 / 1.5 / 10万 / 144Hz / 1000nit
NUM_UNIT = re.compile(
    r"([+-]?[0-9]+(?:\.[0-9]+)?)\s*"
    r"(万|千|[A-Za-z]{1,4}|[μu]?[A-Za-z]{1,3}|㎡|平方米|平米|英寸|[吋寸升瓦帕匹赫分贝毫秒月]|个月)?"
)

_CJK_SPACE = re.compile(r"\s+")


def _clean(s: str) -> str:
    s = s.translate(_FULLWIDTH_NUM)
    s = s.replace("\u00a0", " ").replace("\u200b", "")
    return _CJK_SPACE.sub(" ", s).strip()


def unit_signature(unit: str) -> tuple[str, str] | None:
    """识别完整单位，保留分母和加权方式。

    仅采用显式别名，不混淆大小写代表的量级。kg/12h 与 kg/24h 是不同测试基准，
    不假定它们可以线性折算。
    """
    unit = re.sub(r"\s+", "", unit).replace("／", "/").replace("（", "(").replace("）", ")")
    unit = re.sub(r"kW[•·⋅*]h", "kWh", unit)
    atoms = {**{unit: unit for unit in UNIT_ALIASES.values()}, **UNIT_ALIASES,
             "kWh": "kwh", "kwh": "kwh",
             "h": "h", "小时": "h", "hour": "h", "hours": "h",
             "y": "y", "年": "y", "year": "y", "d": "d", "天": "d", "日": "d",
             "min": "min", "分钟": "min"}
    if unit in {"dB(A)", "db(A)", "DB(A)"}:
        return "db(A)", ""
    if unit in atoms:
        return atoms[unit], ""
    parts = unit.split("/")
    if len(parts) != 2 or parts[0] not in atoms:
        return None
    denominator = re.fullmatch(r"(\d+(?:\.\d+)?)?([^0-9]+)", parts[1])
    if not denominator or denominator[2] not in atoms:
        return None
    factor = float(denominator[1] or 1)
    if factor <= 0:
        return None
    base = atoms[denominator[2]]
    return atoms[parts[0]], (f"{factor:g}" if factor != 1 else "") + base


def complete_measurement(text: str) -> tuple[str, str] | None:
    """只接受带已知完整单位的量值，不能只命中数字前缀。"""
    match = re.fullmatch(r"\s*([+-]?\d+(?:\.\d+)?)\s*(\S.*?)\s*", _clean(text))
    if match and unit_signature(match[2]) is not None:
        return match[1], match[2]
    return None


def valid_numeric_evidence(value: NormalizedValue) -> bool:
    return (value.value_num is not None or value.preserved_only) and not any(
        word in warning for warning in value.warnings
        for word in ("未知单位", "单位不一致", "无法", "近似"))


# ============================================================
# 主归一化
# ============================================================

def normalize_value(raw: str, pdef: ParameterDef) -> NormalizedValue:
    """按参数定义归一化一个值。

    这是本模块的主入口。**归一化策略取决于 value_type**：
        数值型 → 抽数值 + 统一单位
        枚举型 → 映射到 allowed_values 里的标准值
        布尔型 → 映射到 true/false
        文本型 → 只做基础清洗
    """
    out = NormalizedValue(value_raw=_clean(raw or ""))
    if not out.value_raw:
        return out
    text = out.value_raw
    # Compare source and schema through the SAME explicit unit alias map.
    # Do not lowercase arbitrary SI prefixes: mW/kW still require conversion.
    target_unit = UNIT_ALIASES.get(pdef.normalized_unit, pdef.normalized_unit)

    if pdef.value_type in (ValueType.NUMBER, ValueType.INTEGER):
        # AD5a 说明书 p32 的适用面积是 22-32，不能截成单值 22。
        # 没有区间字段时保留完整原文，避免筛选/对比把下限当精确值。
        interval = re.fullmatch(
            r"\s*\d+(?:\.\d+)?\s*[-~～—至]\s*\d+(?:\.\d+)?\s*([A-Za-z0-9㎡℃°/²]*)", text)
        if interval:
            out.preserved_only = True
            unit_raw = interval.group(1)
            std = UNIT_ALIASES.get(unit_raw) or UNIT_ALIASES.get(unit_raw.lower()) if unit_raw else None
            out.unit = std or unit_raw or target_unit or ""
            if unit_raw and not std:
                out.warnings.append(f"未知单位「{unit_raw}」")
            elif std and target_unit and std != target_unit and not pdef.dimensionless:
                out.warnings.append(f"单位不一致：值={std} 期望={target_unit}（未做换算）")
            out.value_text = text + (pdef.unit or "" if not unit_raw else "")
            out.warnings.append("范围值保留原文，未折算为单值")
            return out
        # ⚠️ 先处理「N*M」乘法规格（实测踩的坑）：
        #    电视音响功率写成 `2*10W(±15%)`（2 个 10W 喇叭 = 20W）。
        #    初版的正则只匹配到第一个数字 → 归一化成 `2.0w`，
        #    比真实值小 10 倍，而且**看起来完全正常**，很难发现。
        #    判据：`数字 * 数字` 且后面跟单位 → 相乘。
        mul = re.match(r"^\s*(\d+(?:\.\d+)?)\s*[x×*]\s*(\d+(?:\.\d+)?)\s*([A-Za-z%℃°]*)", text)
        if mul:
            a, b = float(mul.group(1)), float(mul.group(2))
            unit_raw = (mul.group(3) or "").strip()
            num = a * b
            std = UNIT_ALIASES.get(unit_raw) or UNIT_ALIASES.get(unit_raw.lower())
            out.value_num = int(num) if pdef.value_type is ValueType.INTEGER else num
            out.unit = std or (unit_raw or (target_unit or "" if not pdef.dimensionless else ""))
            if not std and unit_raw:
                out.warnings.append(f"未知单位「{unit_raw}」")
            if target_unit and std and std != target_unit and not pdef.dimensionless:
                out.warnings.append(f"单位不一致：值={std} 期望={target_unit}（未做换算）")
            out.value_text = f"{out.value_num:g}{out.unit}"
            out.warnings.append(f"乘法规格 {a}×{b} → {out.value_num:g}")
            return out

        # 简单单位正则不能静默丢掉 /12h、•h/y 或 (A)，即使数字前缀看似合理。
        scalar = re.fullmatch(r"([+-]?\d+(?:\.\d+)?)\s*(.+)", text)
        if scalar and re.search(r"[/／•·⋅(（]", scalar[2]):
            unit_raw = scalar[2]
            signature = unit_signature(unit_raw)
            target = unit_signature(target_unit) if target_unit else None
            out.value_text, out.unit = text, re.sub(r"\s+", "", unit_raw)
            if signature is None:
                out.warnings.append(f"未知单位「{unit_raw}」（完整量值保留）")
                return out
            compatible = signature == target or not target_unit
            if signature == ("db(A)", "") and target == ("db", ""):
                compatible = True
            if pdef.dimensionless and signature[0] == signature[1]:
                compatible = True
            if not compatible:
                # 同分子、不同时间基准的原值仍可展示，但不能直接做 SQL 标量比较。
                time_basis = r"(?:\d+(?:\.\d+)?)?(?:h|d|y|min)"
                if (target and signature[0] == target[0]
                        and re.fullmatch(time_basis, signature[1])
                        and re.fullmatch(time_basis, target[1])):
                    out.preserved_only = True
                    out.warnings.append(f"计量基准不同：原文{out.unit}，配置{target_unit}；保留原文且不折算为单值")
                else:
                    out.warnings.append(f"单位不一致：值={out.unit} 期望={target_unit}（未做换算）")
                return out
            num = float(scalar[1])
            out.value_num = int(num) if pdef.value_type is ValueType.INTEGER else num
            return out

        m = NUM_UNIT.search(text)
        if not m:
            # 兜底：识别中文数词（"百级分区" → 100）
            cjk = next((c for c in CJK_NUMERALS if c in text), None)
            if cjk:
                out.value_num = CJK_NUMERALS[cjk]
                out.unit = target_unit or ""
                out.value_text = f"{out.value_num:g}{out.unit}"
                out.warnings.append(f"中文数词「{cjk}」→ {out.value_num:g}（近似）")
                return out
            out.warnings.append("数值型但未找到数字")
            return out
        num = float(m.group(1))
        unit_raw = (m.group(2) or "").strip()

        # 倍率（万/千/k）
        if unit_raw in MULTIPLIERS:
            num *= MULTIPLIERS[unit_raw]
            unit_raw = ""
            out.warnings.append(f"含倍率 {m.group(2)}，已换算")

        # 单位归一
        if unit_raw:
            std = UNIT_ALIASES.get(unit_raw) or UNIT_ALIASES.get(unit_raw.lower())
            if std:
                out.unit = std
                # 参数自带目标单位时，检查是否一致
                want = target_unit
                if want and std != want and not pdef.dimensionless:
                    out.warnings.append(f"单位不一致：值={std} 期望={want}（未做换算）")
            else:
                out.warnings.append(f"未知单位「{unit_raw}」")
                out.unit = unit_raw
        elif target_unit and not pdef.dimensionless:
            # 没写单位 —— 如果参数自带单位，认为就是那个单位（说明书表格里常见）
            out.unit = target_unit
            out.warnings.append("原文未给单位，按参数定义单位填充")

        out.value_num = int(num) if pdef.value_type is ValueType.INTEGER else num
        out.value_text = f"{out.value_num}{out.unit}" if out.unit else str(out.value_num)
        return out

    if pdef.value_type is ValueType.ENUM:
        out.value_text = _normalize_enum(text, pdef, out)
        return out

    if pdef.value_type is ValueType.BOOLEAN:
        low = text.lower()
        if any(w in text for w in TRUE_WORDS) or low in TRUE_WORDS:
            out.value_text = "true"
        elif any(w in text for w in FALSE_WORDS) or low in FALSE_WORDS:
            out.value_text = "false"
        else:
            out.value_text = text
            out.warnings.append("布尔型但无法判定真假")
        return out

    # TEXT：只做清洗
    out.value_text = text
    return out


def _normalize_enum(text: str, pdef: ParameterDef, out: NormalizedValue) -> str:
    """枚举归一化：先查别名表，再回落到 allowed_values 的直接匹配。"""
    key = pdef.key
    table = ENUM_ALIASES.get(key, {})

    # ① 别名表精确匹配（先长后短，避免「一级」被「一」抢先）
    for alias in sorted(table, key=len, reverse=True):
        if alias and alias.lower() in text.lower():
            out.enum_value = table[alias]
            out.warnings.append(f"枚举别名「{alias}」→「{table[alias]}」")
            return table[alias]

    # ② 直接命中 allowed_values
    for allowed in sorted(pdef.allowed_values, key=len, reverse=True):
        if allowed and allowed.lower() in text.lower():
            out.enum_value = allowed
            return allowed

    # ③ 归一化形态对比（去空格/大小写）
    flat = re.sub(r"[^0-9A-Za-z\u4e00-\u9fa5]", "", text).lower()
    for allowed in pdef.allowed_values:
        if re.sub(r"[^0-9A-Za-z\u4e00-\u9fa5]", "", allowed).lower() == flat:
            out.enum_value = allowed
            return allowed

    out.warnings.append(f"枚举值「{text}」不在取值域 {pdef.allowed_values} 内")
    return text
