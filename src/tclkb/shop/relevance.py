"""说明书检索的相关性判定与排障内容过滤。

为什么单独成模块
----------------
同一套判定要同时服务三条路径：

    · 确定性售后（``aftersales._search_sources``）：排障专用，最严格，
      要求原句带故障信号、并对片段做排障内容判断；
    · Agent 的 service 域（``agent/tools.py`` 的 ``search_docs`` 工具）：
      此前直接用裸检索，营销页与功能说明页可能被当成排障依据；
    · Agent 的 fallback 降级路径：经 ``aftersales.troubleshoot_once`` 复用
      确定性售后的检索策略。

这些函数原本长在 ``aftersales`` 里，但 ``aftersales`` 依赖 ``knowledge``，
如果让 ``knowledge`` 反向导入就会循环。抽到本模块后只依赖标准库，三方
（aftersales / agent.tools / 以后的 knowledge 包装）都能安全导入。

职责边界
--------
本模块只做「这段资料能不能用来回答」，不发起检索、不组织答案、不改写原文。
检索本身仍由 ``knowledge.search_docs`` 负责，调用方拿到片段后再过这里的闸门。
"""

from __future__ import annotations

import re

# 常见口语现象 → 说明书写法。只用于检索召回，不参与答案生成；
# 每个词都来自实际检索测试（「异响」说明书写作「噪音/声音」）。
SYMPTOM_SYNONYMS: dict[str, tuple[str, ...]] = {
    "异响": ("噪音", "声音"),
    "噪音": ("声音大", "异响"),
    "声音": ("噪音", "异响"),
    "黑屏": ("无图像", "无画面"),
    "不制冷": ("不冷", "制冷"),
    "不制热": ("不热", "制热"),
    "不排水": ("排水", "排水过慢"),
    "不脱水": ("脱水",),
    "结霜": ("霜", "除霜"),
    "漏水": ("排水",),
    "不开机": ("无法开机", "电源"),
    "开不了机": ("无法开机", "电源"),
    "打不开": ("无法打开", "电源"),
}

# 检索相关度门槛（RRF 融合分）：低于它的片段视为「资料里没有」。
# 现在的混合检索用倒数排名融合（RRF，k=60）：单路命中第 1 名约 0.0164，
# 两路同时命中的第 1 名约 0.0328。门槛取 0.015 表示「至少进过一路的前几名」；
# 更细的相关性由检索层自己的余弦门槛（min_similarity / min_query_similarity）
# 负责，这里只挡住「两路都排在很后面」的弱命中。
# 索引/语料变化后需要重新校准；宁可拒答，也不拿无关段落当排障依据。
MIN_RELEVANCE_SCORE = 0.015

# 排障段落标记：说明书里「故障分析及排除」「代码释义」「请联系维修」这类
# 段落才有排障价值。营销页、功能说明页同样可能高分命中现象词
# （实测「播放音乐」能拿 28.9 分），所以只靠分数门槛不够，还要再做一次
# 词面判断。通过条件二选一：
#   ① 含故障/排除/维修类词（排障段落）；
#   ② 同时含现象词和「出问题」类词（如「不正确的水平调节会导致较高的噪音」）。
# 只有现象词的片段多半是卖点宣传（「洗涤噪音低至56dB」），一律丢弃。
FAULT_MARKERS = (
    "故障", "排除", "处理", "维修", "检查", "异常", "报警", "代码",
    "无法", "不能", "失灵", "不工作", "没反应",
)
# 现象词：说明书写「噪音」「不排水」，用户说「异响」「排水慢」。
SYMPTOM_MARKERS = (
    "噪音", "声音", "异响", "震动", "抖动", "漏水", "排水", "脱水",
    "不制冷", "不冷", "不制热", "不热", "结霜", "黑屏", "无图像", "无画面",
    "无伴音", "不开机", "无彩色", "重影", "干扰",
)
# 「出问题」类词：判断片段是否在描述不良现象，而不是在夸产品。
TROUBLE_MARKERS = (
    "导致", "现象", "问题", "不正确", "错误", "过高", "较大", "过大", "不当",
)


def expand_symptom(symptom: str) -> str:
    """把口语现象补上说明书写法；命中才追加，且每个同义词只加一次。

    例：「洗衣机有异响」→「洗衣机有异响 噪音 声音」。
    这不是改写用户问题，只是扩充检索词，回复里仍然引用原文。
    """
    extra: list[str] = []
    for word, synonyms in SYMPTOM_SYNONYMS.items():
        if word and word in symptom:
            for synonym in synonyms:
                if synonym not in extra:
                    extra.append(synonym)
    return " ".join([symptom, *extra]).strip()


def looks_like_troubleshooting(text: str) -> bool:
    """判断片段是不是排障内容（见 FAULT_MARKERS 注释里的两条规则）。

    只做词面判断，不理解语义；宁可漏掉一段真排障，也不把卖点页当步骤源。
    """
    if any(word in text for word in FAULT_MARKERS):
        return True
    return (any(word in text for word in SYMPTOM_MARKERS)
            and any(word in text for word in TROUBLE_MARKERS))


def source_text(source: dict) -> str:
    """取出片段正文；知识检索返回的字段名在不同版本里叫 text 或 content。"""
    return str(source.get("text") or source.get("content") or "")


def source_key(source: dict) -> str:
    """去重键：文档 id + 正文前 80 字，避免同一段被不同查询重复收进候选池。"""
    return f"{source.get('doc_id') or source.get('document_id') or ''}|" \
           f"{source_text(source)[:80]}"


def has_fault_signal(symptom: str) -> bool:
    """判断用户这句话里有没有「故障/异常」信号。

    售后排障只处理机器出问题的描述。像「播放音乐」这种功能请求本身不是故障，
    但说明书里恰好有大量音乐播放章节，检索引擎会照常给出高分片段；
    如果只靠词面过滤，就会把功能说明当成排障步骤。因此先要求原句含有
    至少一个故障信号（具体现象词、故障词，或「不/没」类否定），
    没有信号就直接返回空结果，由上层拒答。

    注意：这个判断只在**排障场景**使用。Agent 的 service 域还会回答
    「怎么清洗滤网」这类操作问题，那些问题没有故障信号，不能直接套这一层。
    """
    text = (symptom or "").strip()
    if not text:
        return False
    # 带字母数字的代码（E3、F21）本身就是可查的故障现象。
    if re.search(r"[A-Za-z]\d", text):
        return True
    if any(word in text for word in SYMPTOM_SYNONYMS):
        return True
    if any(word in text for word in SYMPTOM_MARKERS):
        return True
    if any(word in text for word in FAULT_MARKERS):
        return True
    # 中文故障描述常以「不…」「没…」开头（不制冷/没反应）；单字只作兜底，
    # 放在最后，避免把「播放音乐」这类功能请求误判成故障。
    return any(word in text for word in ("不", "没"))


def filter_sources(sources: list[dict], query: str = "") -> list[dict]:
    """按排障标准筛选检索片段，保持原顺序返回保留下来的片段。

    两道闸门，门槛都来自确定性售后的实测校准：

        ① 分数门槛（始终生效）：RRF 融合分低于 ``MIN_RELEVANCE_SCORE`` 的
           片段丢弃，挡住「两路检索都排在很后面」的弱命中。这一层对操作类
           问题和排障类问题都适用——资料不相关就是不相关，与问题类型无关。
        ② 排障内容过滤（仅当 query 带故障信号时生效）：带故障信号的问题
           （「不制冷」「E3 报错」）只认排障段落，避免营销页、功能说明页
           被当成步骤来源；「怎么清洗滤网」这类操作问题没有故障信号，
           跳过这一层，否则正常的操作说明也会被筛掉。

    为什么按 query 而不是按片段做整体判断：片段级只能看「写得像不像排障」，
    看不出用户问的是什么。同一个片段对排障问题可能是噪声、对操作问题可能是
    答案，只有结合问题意图才能决定要不要它。

    参数：
        sources  知识检索返回的片段列表；每项至少含 ``score`` 与 ``text``，
                 缺失时按「弱命中」处理（score 视为 0）。
        query    用户问题或模型生成的检索词，用于判断是否启用排障过滤。

    返回：保留的片段列表；全部被筛掉时返回空列表，由调用方拒答。
    """
    strict = has_fault_signal(query)
    kept: list[dict] = []
    for source in sources or []:
        if float(source.get("score") or 0) < MIN_RELEVANCE_SCORE:
            continue
        if strict and not looks_like_troubleshooting(source_text(source)):
            continue
        kept.append(source)
    return kept
