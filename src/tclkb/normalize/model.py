"""
型号归一化（Model Normalization）。

为什么这是 Step 3 的第一步？
---------------------------
参数表的"主键"是型号。**型号不统一，后面所有查询全部失效**：
    「TCL 55C655」/「55C655」/「（55C655）」 必须是同一个产品。

而且实测（docs/02 A2）发现一个更麻烦的事实：
    电视 C11  /  门锁 C10  /  冰箱 C10SS
**字符形态完全相同，纯正则无法区分品类。**

所以本模块的核心不是"写更好的正则"，而是**上下文消歧**——
正则只负责召回候选，品类判定靠证据链。

证据优先级（实测验证过）
------------------------
    ① 来源分区   ★★★  最可靠。sitemap 的 /tvs/ 是站点自己标的分类
    ② 品类词     ★★    文本里的"电视""空调"
    ③ 参数名线索 ★     命中了"刷新率""分区"等该品类独有参数名
    ④ 无证据     ☆     保留多候选，标记待消歧（不猜）
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..config.loader import CategoryRegistry, get_registry
from ..ingest.sitemap import SECTION_TO_CATEGORY

# 全角 → 半角
_FULLWIDTH = str.maketrans(
    "０１２３４５６７８９ＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺ"
    "ａｂｃｄｅｆｇｈｉｊｋｌｍｎｏｐｑｒｓｔｕｖｗｘｙｚ（）／－",
    "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "abcdefghijklmnopqrstuvwxyz()/-",
)

# 尺寸前缀："85-inch-" / "55寸-"
SIZE_PREFIX = re.compile(r"^(\d{2,3})\s*(?:-?\s*inch|寸)\s*-?", re.I)
# 品牌前缀
BRAND_PREFIX = re.compile(r"^(?:TCL|tcl|ＴＣＬ)\s*[-：:]?\s*", re.I)
# 营销后缀（不影响型号身份）
MARKETING_SUFFIX = re.compile(r"[-_](set|kit|bundle|套装)$", re.I)


def clean_raw(s: str) -> str:
    """清洗原始型号字符串。"""
    s = s.translate(_FULLWIDTH)
    s = s.replace("\u00a0", " ").replace("\u200b", "")
    s = re.sub(r"\s+", " ", s).strip()
    # 去掉包裹括号
    s = s.strip("（）()【】[]")
    return s


def normalize_form(s: str) -> str:
    """归一化成「唯一形态」：只保留字母数字。

    为什么要这么狠？——因为文档里的写法差异极大：
        「KFR-72LW/YP7Ca+B1」「KFR72LWYP7CAB1」「kfr_72lw_yp7ca+b1」
    去除非字母数字字符并统一大写后，它们才会相等。
    """
    return re.sub(r"[^0-9A-Za-z]", "", s).upper()


# ============================================================
# 结果类型
# ============================================================

@dataclass(slots=True)
class ModelCandidate:
    """一个型号候选（可能多个品类都命中）。"""

    raw: str                    # 原始写法（保真，用于输出与溯源）
    normalized: str             # 归一化后的**完整型号**（= 尺寸 + 系列）
    category_id: str            # 候选所属品类
    pattern_name: str = ""      # 命中的规则名
    size_hint: str = ""         # 尺寸（如 85）
    series: str = ""            # 系列（如 C11）—— normalized 扣掉尺寸
    span: tuple[int, int] = (0, 0)   # 在原文中的位置


@dataclass(slots=True)
class ModelRef:
    """消歧后的型号引用 —— 这是给下游用的最终结果。"""

    raw: str
    # normalized = 完整型号（尺寸+系列），这是**参数查询的唯一键**
    normalized: str
    category_id: str
    size_hint: str = ""
    # series = 系列（扣掉尺寸）。用于「C11 系列有哪些型号」这类聚合查询。
    # 为什么两级都要：只留 series 会让不同尺寸塌缩成一个产品（参数会串）；
    #                 只留 normalized 则无法回答"这个系列有哪些型号"。
    series: str = ""
    confidence: float = 1.0
    evidence: list[str] = field(default_factory=list)   # 判定依据（可解释）
    ambiguous: bool = False                             # 是否仍有歧义
    # 歧义时给出的其它候选品类 —— 用于向用户反问「你问的是电视还是门锁？」
    # 为什么不直接猜一个：凭形态猜出来的品类是任意的（取决于迭代顺序），
    # 拿它去查参数会查到**另一个产品**的值，而且看起来完全正常、无从发现。
    # 所以宁可显式暴露歧义，也不猜。
    alternatives: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "raw": self.raw,
            "normalized": self.normalized,
            "category_id": self.category_id,
            "size_hint": self.size_hint,
            "series": self.series,
            "confidence": round(self.confidence, 2),
            "evidence": self.evidence,
            "ambiguous": self.ambiguous,
            "alternatives": self.alternatives,
        }


# ============================================================
# 召回
# ============================================================

def extract_candidates(
    text: str,
    reg: CategoryRegistry | None = None,
    category_hint: str | None = None,
) -> list[ModelCandidate]:
    """从文本里召回所有型号候选（不做品类消歧）。

    category_hint：如果已知来源分区（如 URL 是 /tvs/），只在该品类里召。
    这能大幅降低误报——因为形态同形的型号会被直接排掉。
    """
    reg = reg or get_registry()
    cats = [reg.get(category_hint)] if category_hint else reg.all()

    candidates: list[ModelCandidate] = []
    for cat in cats:
        for pat in cat.model_patterns:
            try:
                rx = re.compile(pat.regex, re.I)
            except re.error:
                continue
            for m in rx.finditer(text):
                groups = [g for g in m.groups() if g]
                if not groups:
                    continue
                # 按 normalize_order 拼接捕获组
                if pat.normalize_order:
                    parts = [groups[i - 1] for i in pat.normalize_order if i - 1 < len(groups)]
                    joined = "".join(parts)
                else:
                    joined = groups[0]
                # ★ 关键：normalized 与 series 从同一批捕获组算出来
                #   normalized = 全部组（尺寸 + 系列）→ 产品身份
                #   series     = 排除尺寸组 → 系列身份
                # 这样两者天然一致，不会出现"两个字段各算一套"的不一致。
                size = ""
                if pat.size_group and pat.size_group <= len(groups):
                    size = groups[pat.size_group - 1] or ""
                series_groups = [
                    groups[i - 1] for i in (pat.normalize_order or [1])
                    if i != pat.size_group and i - 1 < len(groups)
                ]
                series = normalize_form("".join(series_groups)) if series_groups else norm
                norm = normalize_form(joined)
                if len(norm) < 2:
                    continue
                # ★ 品类级排除词（制冷剂型号等）：看起来像型号但不是产品型号。
                #   纯正则区分不了 R32 和 C11（字符形态相同），只能在配置层排除。
                if norm in {normalize_form(x) for x in (cat.model_excludes or [])}:
                    continue
                # 去重（同品类同归一化值只留一个）
                if any(c.normalized == norm and c.category_id == cat.id for c in candidates):
                    continue
                candidates.append(ModelCandidate(
                    raw=m.group(0).strip(),
                    normalized=norm,
                    category_id=cat.id,
                    pattern_name=pat.name,
                    size_hint=size,
                    series=series,
                    span=(m.start(), m.end()),
                ))
    return candidates


# ============================================================
# 消歧
# ============================================================

def _score_evidence(
    cand: ModelCandidate,
    text: str = "",
    source_section: str = "",
    reg: CategoryRegistry | None = None,
) -> tuple[float, list[str]]:
    """给一个候选算证据分。

    分数不是"概率"，是**证据强弱的加权和**。这样做的原因：
    我们无法标定真实概率，但可以明确排序证据的可信度。
    """
    reg = reg or get_registry()
    score = 0.0
    why: list[str] = []

    # ① 来源分区（最强）
    #    ⚠️ 踩过的坑：初版写的是 `source_section in cand.category_id`，
    #       而分区名是 "tvs"、category_id 是 "tv" —— 子串判断永远为 False，
    #       结果来源证据完全失效，C11 被误判成冰箱、55C655 被误判成显示器。
    #       必须先经 SECTION_TO_CATEGORY 映射再做比较。
    if source_section:
        want = SECTION_TO_CATEGORY.get(source_section, source_section)
        if want == cand.category_id:
            score += 1.0
            why.append(f"来源分区={source_section}")
        else:
            score -= 1.0
            why.append(f"来源分区不匹配({source_section}≠{cand.category_id})")

    # ② 品类词
    if text:
        try:
            cat = reg.get(cand.category_id)
        except KeyError:
            cat = None
        if cat:
            for hint in (cat.context_hints or []):
                if hint and hint in text:
                    score += 0.5
                    why.append(f"品类词「{hint}」")
                    break

    # ③ 参数名线索（该品类独有参数名出现在文本里）
    #    累计命中数，不是只看第一个 —— "HDMI" 加上 "刷新率" 两个都中，
    #    证据强度显然高于只中一个。
    if text:
        try:
            cat = reg.get(cand.category_id)
        except KeyError:
            cat = None
        if cat:
            hits: list[str] = []
            for p in cat.parameters:
                for a in p.aliases:
                    if a and len(a) >= 2 and a in text:
                        hits.append(a)
                        break
            if hits:
                score += min(0.6, 0.3 * len(hits))
                why.append(f"参数名{len(hits)}个「{'/'.join(hits[:3])}」")

    return score, why


def resolve(
    text: str,
    reg: CategoryRegistry | None = None,
    source_section: str = "",
    default_category: str | None = None,
) -> list[ModelRef]:
    """主入口：从文本里抽出**消歧后**的型号引用。

    Args:
        text:            待处理的文本（用户提问 / 文档片段）
        source_section:  来源分区线索（如 "tvs"），来自 URL
        default_category: 兜底品类（如整份文档已判定为 tv）

    Returns:
        型号引用列表。**可能为空**（表示没找到型号，不是错误）。

    设计要点：**候选为空时返回空列表，不要硬编一个出来。**
    因为"没型号"在下游是一个有意义的状态（该走文档问答而不是参数查询）。
    """
    reg = reg or get_registry()
    cands = extract_candidates(text, reg)
    if not cands:
        return []

    # ★ 关键：来源分区是"权威信息"，已知时直接淘汰其它品类的候选。
    #   理由：sitemap 的 /tvs/ 是站点自己标的分类，可信度高于任何形态匹配。
    #   只降分不过滤的话，同形型号（C11 在 tv 和 smart_lock 都命中）仍会互相干扰。
    if source_section:
        want = SECTION_TO_CATEGORY.get(source_section, source_section)
        filtered = [c for c in cands if c.category_id == want]
        if filtered:
            cands = filtered

    # 先按归一化值分组（同一个型号可能被多条规则命中）
    grouped: dict[str, list[ModelCandidate]] = {}
    for c in cands:
        grouped.setdefault(c.normalized, []).append(c)

    out: list[ModelRef] = []
    for norm, group in grouped.items():
        scored = []
        for c in group:
            s, why = _score_evidence(c, text, source_section, reg)
            if default_category and c.category_id == default_category:
                s += 0.3
                why.append(f"文档默认品类={default_category}")
            scored.append((s, c, why))
        scored.sort(key=lambda x: -x[0])

        best_s, best_c, best_why = scored[0]
        # 有并列最高分 → 仍歧义，不猜
        tied = [c for s, c, _ in scored if abs(s - best_s) < 1e-9]
        ambiguous = len(tied) > 1

        confidence = 1.0 if best_s >= 1.0 else (0.7 if best_s >= 0.5 else 0.4)
        if ambiguous:
            confidence = min(confidence, 0.4)

        alts = [c.category_id for c in tied if c.category_id != best_c.category_id]
        out.append(ModelRef(
            raw=best_c.raw,
            normalized=norm,
            # ⚠️ 无任何上下文证据时，不声称品类。宁可留空让调用方处理，
            #    也不要给一个"看起来对"的任意值。
            category_id=("" if (ambiguous and best_s <= 0) else best_c.category_id),
            size_hint=best_c.size_hint,
            series=best_c.series,
            confidence=confidence,
            evidence=best_why or ["无上下文证据，仅型号形态匹配"],
            ambiguous=ambiguous,
            alternatives=alts,
        ))

    # 置信度高的排前面
    out.sort(key=lambda r: -r.confidence)
    return out


def extract_size_hint(text: str) -> str:
    """从带尺寸前缀的写法里抽尺寸（85-inch-c11 → 85）。"""
    m = SIZE_PREFIX.match(clean_raw(text))
    return m.group(1) if m else ""


def strip_noise(s: str) -> str:
    """去掉品牌前缀与营销后缀，得到型号本体。"""
    t = BRAND_PREFIX.sub("", clean_raw(s))
    t = MARKETING_SUFFIX.sub("", t)
    m = SIZE_PREFIX.match(t)
    if m:
        t = t[m.end():]
    return t.strip()
