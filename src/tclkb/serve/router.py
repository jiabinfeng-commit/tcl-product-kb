"""
意图路由（Intent Routing）—— 决定一个问题走哪条链路。

为什么必须路由（这是本项目最核心的架构判断）
----------------------------------------
用户会问两类问题，**解法完全相反**：

  A. 参数查询：「55C11 支持 HDMI 2.1 吗」
     → 要**精确值**，走数据库 SQL。向量检索在这里是灾难：
       `55C655` 和 `55C755` 在向量空间里几乎一样近，会查错产品。

  B. 文档问答：「冰箱结霜怎么办」
     → 要**相关段落**，走检索 + LLM 生成。数据库里没有"怎么办"这种答案。

用一个 RAG 硬扛两类问题，是这类项目最常见的死法。

路由判据（三级，从强到弱）
----------------------
  ① 型号命中       问题里能识别出产品型号 → 强信号
  ② 参数词命中     问题里含该品类的参数名（或其别名）→ 强信号
  ③ 句式           「支持/有没有/是多少/怎么样」→ 弱信号，只在前两级都没命中时用

为什么不用 LLM 分类：规则能做到 95%+ 且**零延迟零成本可解释**。
LLM 分类留作兜底（规则不确定时），但默认不走。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..config.schemas import CategoryDef
from ..normalize.model import resolve

# 参数查询的典型句式（弱信号）
PARAM_PATTERNS = [
    r"支持.{0,6}吗", r"有没有", r"是多少", r"多大", r"几[寸个匹]",
    r"什么型号", r"参数", r"规格", r"能不能", r"可以.{0,4}吗",
]
# 文档问答的典型句式（弱信号，反向证据）
QA_PATTERNS = [
    r"怎么办", r"怎么", r"如何", r"是什么原因", r"为什么", r"解决",
    r"清洁", r"保养", r"故障", r"报错", r"显示", r"无法", r"不能",
]

# 对比是独立的 SQL 能力。比较句式进入对比/澄清，多个不同完整型号也进入
# compare；单型号的“怎么样”仍保留原来的文档问答路径。
COMPARE_PATTERNS = [
    r"对比", r"比较", r"区别", r"差异", r"哪个好", r"哪款",
    r"哪一个", r"哪个更", r"差在哪", r"相比", r"(?<![A-Za-z0-9])vs\.?(?![A-Za-z0-9])",
    r"(?<![A-Za-z0-9])versus(?![A-Za-z0-9])",
]


@dataclass(slots=True)
class RouteResult:
    intent: str                  # param_query | compare | doc_qa | unclear
    confidence: float
    models: list = field(default_factory=list)      # list[ModelRef]
    category_id: str = ""
    param_keys: list[str] = field(default_factory=list)
    param_raws: list[str] = field(default_factory=list)
    reason: str = ""

    def to_dict(self) -> dict:
        return {
            "intent": self.intent,
            "confidence": round(self.confidence, 3),
            "category_id": self.category_id,
            "models": [m.to_dict() for m in self.models],
            "param_keys": self.param_keys,
            "param_raws": self.param_raws,
            "reason": self.reason,
        }


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", (s or "")).lower()


def match_params(question: str, cats: list[CategoryDef]) -> tuple[list[str], list[str], str]:
    """从问题里匹配参数名 → 返回 (param_keys, 原始命中的参数名, 品类)。

    复用 extract/params.py 的 match_parameter，避免判据分叉。
    """
    from ..extract.params import match_parameter

    keys: list[str] = []
    raws: list[str] = []
    cat_id = ""
    q = _norm(question)
    # 长别名优先（"额定制冷量" 优先于 "制冷量"）
    for cat in cats:
        cands: list[tuple[int, str, str]] = []
        for p in cat.parameters:
            for a in [p.name, *p.aliases]:
                na = _norm(a)
                if na and na in q:
                    cands.append((len(na), p.key, a))
        cands.sort(key=lambda x: -x[0])
        # ⚠️ 长别名要"挤掉"短别名（实测踩的坑）：
        #    问「BCD-206TF1 的**冷冻室容积**是多少」，
        #    初版把 `冷冻室容积`(5字)、`容积`(2字)、`总容积`(3字) 全匹配上，
        #    返回 3 个参数（total_volume/freezer_volume/freezing_capacity）
        #    —— 用户只问了一个，多余的都是噪音。
        #
        #    判据：如果短别名是已接受的长别名的**子串**，就丢掉它。
        #    （`容积` ⊂ `冷冻室容积`，`总容积` ⊄ `冷冻室容积` 但 `总容积` 更短且
        #     不在问题里完整出现，靠"在问题里出现过"这一条已经挡住了。）
        accepted: list[str] = []
        for _ln, key, raw in cands:
            if key in keys:
                continue
            nraw = _norm(raw)
            # 短别名是某个已接受别名的子串 → 跳过
            if any(nraw in a for a in accepted):
                continue
            accepted.append(nraw)
            keys.append(key)
            raws.append(raw)
            cat_id = cat_id or cat.id
    return keys, raws, cat_id


def route(question: str, registry=None,
          source_section: str = "") -> RouteResult:
    """主入口：判定一个问题该走哪条链路。"""
    from ..config.loader import get_registry
    reg = registry or get_registry()
    cats = reg.all()

    # ① 型号
    models = resolve(question, source_section=source_section)
    from ..retrieve.hybrid import fault_codes, is_fault_model
    codes = fault_codes(question)
    models = [m for m in models if m.normalized not in codes and not is_fault_model(m.raw,codes)]
    # Only remove a nested match at the same textual occurrence. C11 that
    # appears separately in “C11 和 55C11” is a requested entity, not noise.
    def independently_mentioned(model):
        spans = [m.span() for m in re.finditer(re.escape(model.raw), question, re.I)]
        larger_spans = [match.span() for other in models
                        if model.normalized != other.normalized
                        and model.normalized in other.normalized
                        for match in re.finditer(re.escape(other.raw), question, re.I)]
        return any(not any(start <= a and b <= end for start, end in larger_spans)
                   for a, b in spans)
    models = [m for m in models if independently_mentioned(m)]
    # resolve() orders by confidence; comparison columns follow the user's
    # mention order instead, without changing the normalizer's identity rules.
    models.sort(key=lambda m: (question.lower().find(m.raw.lower()), m.normalized))
    if codes:
        # E5/E6 are fault codes in this context, not short TV model names.
        # Explicit category words outrank the weak shape of a fault code.
        category = reg.match_text(question) or (models[0].category_id if models else "")
        return RouteResult("doc_qa", 0.9, models, category, [], [],
                           "故障码精确检索，按明确品类过滤")
    # ② 参数词
    # ⚠️ 必须**限定到型号对应品类**再匹配参数（实测踩的坑）：
    #    问「55T7E 的音频**功率**是多少」，
    #    遍历所有品类时，"功率"命中了显示器/洗衣机的 `power` 参数，
    #    而电视的参数 key 是 `speaker_power` → SQL 查不到 → 误报"没有这个字段"。
    #
    #    正确做法：识别到型号就只用该品类的参数匹配（型号消歧已经定了品类）。
    # ⚠️ 只在型号品类**确实解析出来**时才限定（实测踩的坑）：
    #    `55T7E` 是 tv/monitor 同形歧义，按"无证据不猜"设计
    #    `category_id` 返回**空字符串**。此时若拿它去过滤品类，
    #    过滤结果是空 → 回退到全部品类 → 又匹配到 monitor 的 power。
    #    正确做法：空品类就**先不限品类匹配**，用匹配结果的品类回填。
    cat_from_model = models[0].category_id if models else ""
    # ⚠️ 型号**跨品类同形**（ambiguous=True）时不要限定品类（实测踩的坑）：
    #    `55T7E` 同时属于 tv 和 monitor，消歧给了 monitor。
    #    若限定 monitor，"输出功率" 只会匹配到 monitor 的 `功率`，
    #    而 tv 的参数 key 是 `speaker_power`（别名含"输出功率"）→ 查不到。
    #    歧义时让所有品类竞争长别名，再由 SQL 的跨品类回退定归属。
    if cat_from_model and not (models and models[0].ambiguous):
        cats_for_match = [c for c in cats if c.id == cat_from_model] or cats
    else:
        cats_for_match = cats
    keys, raws, cat_from_param = match_params(question, cats_for_match)

    has_model = bool(models)
    has_param = bool(keys)
    # 品类优先级：型号解析结果 > 参数匹配结果。
    cat_id = cat_from_model or cat_from_param or ""

    distinct_models = list(dict.fromkeys(m.normalized for m in models))
    compare_phrase = any(re.search(p, question or "", re.I)
                         for p in COMPARE_PATTERNS)
    # “A 和 B 的刷新率”没有显式“对比”二字，也应该返回逐项对照表。
    # 只有不同的完整型号才触发，避免同一型号被多条规则识别后误进比较。
    if compare_phrase or len(distinct_models) >= 2:
        return RouteResult("compare", 0.95, models, cat_id, keys, raws,
                           "命中多个完整型号，进入数据库参数对比")

    # ⚠️ 不能用 `elif`：型号歧义时 category_id 是空串，
    #    此时要靠参数匹配的品类顶上（否则 SQL 的 category_id='' 查不到任何东西）。
    if has_model and not cat_id:
        # 型号歧义且参数也没匹配上品类 —— 保持空，让下游按"未定品类"处理
        pass

    # ---- 判定 ----
    if has_model and has_param:
        return RouteResult("param_query", 0.95, models, cat_id, keys, raws,
                           "同时命中型号与参数名")
    if has_param and not has_model:
        # 有参数词但没型号 → 可能是问"这个参数是什么意思"（文档问答），
        # 也可能是漏了型号。保守起见给中置信度，走参数查询但允许反问。
        return RouteResult("param_query", 0.6, [], cat_id, keys, raws,
                           "命中参数名但未识别到型号")
    if has_model and not has_param:
        # 有型号没参数词 → 问的是"这个型号怎么样/有哪些参数" → 文档问答
        return RouteResult("doc_qa", 0.7, models, cat_id, [], [],
                           "识别到型号但无参数词，倾向文档问答")

    # ③ 句式（弱信号）
    q = question or ""
    param_hit = sum(1 for p in PARAM_PATTERNS if re.search(p, q))
    qa_hit = sum(1 for p in QA_PATTERNS if re.search(p, q))
    if param_hit > qa_hit:
        return RouteResult("param_query", 0.45, [], "", [], [],
                           f"句式命中参数类 {param_hit} 处")
    if qa_hit > param_hit:
        return RouteResult("doc_qa", 0.6, [], "", [], [],
                           f"句式命中问答类 {qa_hit} 处")
    return RouteResult("unclear", 0.3, [], "", [], [], "无明确信号")
