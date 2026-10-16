"""
文档切块（Chunking）。

为什么需要切块
------------
检索/问答的最小单位不能是"整篇文档"：
  · 一篇说明书 15,000 字，塞进检索会让向量语义被稀释
  · 回答时只需要相关的那几百字，返回全文等于没返回

**核心设计：结构感知切块，不是定长切。**

定长切（每 400 字一刀）的问题：
  · 会把一个规格表从中间劈开 → "总容积 205" 和 "L 冷藏室容积 111" 分家
  · 会把一段话切成两半 → 语义不完整
  · 会把「故障现象」和「解决办法」劈开 → 检索到现象却看不到解法

结构感知切块的做法：
  · 优先按 UIF 的 Block 边界切（heading / paragraph / table / kv 各是一类）
  · 一个 heading + 它下面的内容合成一块
  · 表格整体不拆
  · 超长的块再按句子边界二次切

三条硬规则
----------
1. **每块必须带溯源**：source_url / source_path / page / 原文摘要
2. **块与块之间可重叠**（overlap）：避免一句话正好被切断
3. **空块 / 过短块丢弃**：少于 min_chars 的块没有检索价值
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field, replace

from ..ingest.uif import Block, BlockKind, ParsedDoc

# 默认参数
DEFAULT_TARGET = 380          # 目标块长（字符）
DEFAULT_MAX = 700             # 单块硬上限
DEFAULT_MIN = 40              # 短于此长度的块丢弃
DEFAULT_OVERLAP = 60          # 块间重叠字符数

# 句子边界（中文优先）
SENT_END = re.compile(r"[。！？；!?;]")


@dataclass(slots=True)
class Chunk:
    """一个检索单元。"""

    text: str
    doc_title: str = ""
    source_url: str = ""
    source_path: str = ""
    doc_type: str = ""
    category_id: str = ""
    page: int | None = None
    # 结构信息：这一块属于哪个章节
    heading: str = ""
    kinds: list[str] = field(default_factory=list)
    order: int = 0

    @property
    def meta(self) -> dict:
        return {
            "doc_title": self.doc_title,
            "source_url": self.source_url,
            "source_path": self.source_path,
            "doc_type": self.doc_type,
            "category_id": self.category_id,
            "page": self.page,
            "heading": self.heading,
            "kinds": self.kinds,
            "order": self.order,
        }

    def to_dict(self) -> dict:
        return {"text": self.text, **self.meta}


def _split_long(text: str, max_len: int) -> list[str]:
    """超长文本按句子边界二次切分。

    为什么按句子边界而不是定长：定长切会把一句话劈成两半，
    两半都不再有完整语义，检索时两边都匹配不上。
    """
    if len(text) <= max_len:
        return [text]
    out: list[str] = []
    buf = ""
    # 先按句子切，再贪心拼到 max_len
    sentences = SENT_END.split(text)
    for i, sent in enumerate(sentences):
        # SENT_END.split 会丢掉标点，补回来（最后一段不加）
        piece = sent + ("。" if i < len(sentences) - 1 else "")
        if len(buf) + len(piece) > max_len and buf:
            out.append(buf)
            buf = piece
        else:
            buf += piece
    if buf:
        out.append(buf)
    # 极端情况：单句就超过 max_len，只能硬切
    final: list[str] = []
    for seg in out:
        while len(seg) > max_len:
            final.append(seg[:max_len])
            seg = seg[max_len:]
        if seg:
            final.append(seg)
    return final or [text[:max_len]]


def strip_boilerplate_corpus(chunks: list["Chunk"],
                              window: int = 40,
                              min_hits: int = 30,
                              min_len: int = 40) -> list["Chunk"]:
    """去掉跨文档重复的模板文字（导航栏 / 页脚）。

    ⚠️ 为什么最终用「高频子串」而不是「分组算前缀」（实测连错三次）：
       错① 全局算前缀比例 → 导航只占 1.8%，够不到 60% 阈值
       错② 按 source_path 分组 → 51 篇 FAQ 各有路径，每组 1 块全跳过
       错③ 按域名分组 → 带导航的 158 块 source_path **全是空**，
             全被归到 "unknown" 组，和 4260 个说明书块混在一起 → 3.7%

       三次失败的共同点：**都在依赖"分组"这个前提，而来源信息本身不可靠。**

    ✅ 正确做法：**不分组，直接找高频子串。**
       如果一段 40 字的文本在 30+ 个块里都出现，它必然是模板
       （正常内容不会在几十个文档里一字不差地重复）。

    做法：
      ① 取每个块的开头 window*2 字
      ② 用滑动窗口统计所有 40 字子串的出现次数（按块去重）
      ③ 出现次数 >= min_hits 的子串 = 模板
      ④ 从所有块里删掉它（不止开头，中间出现也删）
    """
    if not chunks:
        return chunks

    # ⚠️ 必须**迭代**删（实测踩的坑）：
    #    单轮只删一段 40 字窗口，而站点导航是 80+ 字的长模板，
    #    删完还剩「选择其他国家获得服务 个人及家庭产品 企L」这种残渣。
    #    所以要循环删，直到没有高频模板为止。
    # 窗口逐轮缩小：长模板删完后会剩下短于 window 的残渣
    # （实测 `选择其他国家获得服务 个人及` 只剩 14 字，40 字窗口永远跨不到它）。
    # 但窗口太小会误删正常内容，所以逐轮缩、并同步提高命中数要求。
    empty = 0
    for rnd in range(8):
        w = max(12, window - rnd * 4)
        need = min_hits + rnd * 8      # 窗口越小，越要更高频才敢删
        chunks, stripped = _strip_once(chunks, w, need)
        # ⚠️ 连续两轮空才退，不是一轮就退（实测踩的坑）：
        #    大窗口轮次可能什么都匹配不到（残渣比窗口短），
        #    但**更小的窗口轮次还能删掉它**。一轮空就退会漏掉残渣。
        # 跑满 8 轮，不提前退：小窗口轮次要靠前面的轮次"铺垫"
        # （大窗口删掉长模板后，小窗口才能抓到剩下的短残渣）。
        _ = empty

    # ⚠️ 去模板后必须再过一次长度过滤（实测踩的坑）：
    #    小窗口轮次（12 字）会误删正文片段，实测产生过只剩 2 字的块
    #    （「最短块长 2」就是这么来的）。这种块没有检索价值，
    #    留着只会让索引里多一堆垃圾。
    return [c for c in chunks if len(c.text) >= min_len]


def _strip_once(chunks: list["Chunk"], window: int, min_hits: int) -> list["Chunk"]:
    """单轮高频子串删除。"""
    # ⚠️ 检测必须在「去掉换行」的文本上做（实测踩的坑）：
    #    站点导航是 `选择其他国家获得服务\n个人及家庭产品\n企业及商用产品\n…`
    #    —— 用换行分隔的。40 字窗口**跨不过换行**，
    #    导致只能匹配到中间一段，删完剩「选择其他国家获得服务 个人及家庭产品 企L」残渣。
    #    所以先把换行去掉再检测；删除时用「允许任意空白」的正则匹配回去。
    import re as _re
    seen: dict[str, set[int]] = {}
    for i, ch in enumerate(chunks):
        head = ch.text.replace("\n", "")[: window * 2]
        for j in range(0, max(0, len(head) - window + 1)):
            sub = head[j:j + window]
            if sub not in seen:
                seen[sub] = set()
            seen[sub].add(i)

    # 找最高频的子串
    best_sub, best_hits = "", 0
    for sub, ids in seen.items():
        if len(ids) > best_hits:
            best_sub, best_hits = sub, len(ids)

    if best_hits < min_hits:
        return chunks, 0

    # 模板里每两个字符之间允许任意空白（兼容原文的换行/空格分隔）
    pattern = _re.compile(r"\s*".join(_re.escape(c) for c in best_sub))
    stripped = 0
    out: list[Chunk] = []
    for ch in chunks:
        new_text, n = pattern.subn("", ch.text)
        if n:
            ch.text = new_text.lstrip()
            stripped += 1
        if ch.text:
            out.append(ch)
    if stripped:
        print(f"    去模板：删掉出现在 {best_hits} 个块里的 {window} 字模板"
              f"（清理 {stripped} 块）")
    return out, stripped


def chunk_document(
    doc: ParsedDoc,
    target: int = DEFAULT_TARGET,
    max_len: int = DEFAULT_MAX,
    min_chars: int = DEFAULT_MIN,
    overlap: int = DEFAULT_OVERLAP,
) -> list[Chunk]:
    """把一份解析后的文档切成检索单元。

    策略：
      ① 顺序遍历 Block，维护"当前 heading"
      ② heading 出现 → 结算上一块
      ③ heading / table / kv 块 → 独立成块（不与其它的合并，保结构完整）
      ④ paragraph / list → 累积，到 target 就结算
      ⑤ 超过 max_len → 按句子边界二次切
      ⑥ 块间加 overlap（取上一块尾部拼到下一块头部）
    """
    chunks: list[Chunk] = []
    buf: list[str] = []
    buf_page: int | None = None
    buf_kinds: list[str] = []
    heading = ""

    def flush() -> None:
        nonlocal buf, buf_page, buf_kinds
        if not buf:
            return
        text = "\n".join(t for t in buf if t).strip()
        pg, kinds = buf_page, list(buf_kinds)
        buf, buf_page, buf_kinds = [], None, []
        if len(text) < min_chars:
            return
        for piece in _split_long(text, max_len):
            chunks.append(Chunk(
                text=piece,
                doc_title=doc.title, source_url=doc.source_url,
                source_path=doc.source_path, doc_type=doc.doc_type,
                category_id=doc.category_id, page=pg, heading=heading,
                kinds=kinds, order=len(chunks),
            ))

    for b in doc.blocks:
        if b.kind is BlockKind.HEADING:
            flush()
            heading = b.text
            # heading 本身也成块（有些问题就是问"有哪些规格"）
            if len(b.text) >= min_chars:
                chunks.append(Chunk(
                    text=b.text, doc_title=doc.title,
                    source_url=doc.source_url, source_path=doc.source_path,
                    doc_type=doc.doc_type, category_id=doc.category_id,
                    page=b.page, heading="", kinds=["heading"], order=len(chunks),
                ))
            continue

        if buf_page is None:
            buf_page = b.page
        buf_kinds.append(b.kind.value)

        if b.kind in (BlockKind.TABLE, BlockKind.KV):
            # 表格 / 键值对：独立成块，绝不与其它内容合并
            flush()
            text = b.render() if hasattr(b, "render") else b.text
            if len(text) >= min_chars:
                chunks.append(Chunk(
                    text=text, doc_title=doc.title,
                    source_url=doc.source_url, source_path=doc.source_path,
                    doc_type=doc.doc_type, category_id=doc.category_id,
                    page=b.page, heading=heading, kinds=[b.kind.value],
                    order=len(chunks),
                ))
            continue

        buf.append(b.text)
        if sum(len(t) for t in buf) >= target:
            flush()

    flush()

    # 块间重叠：把上一块尾部接到下一块头部。
    # 为什么：一句话正好落在块边界时，无重叠会让它的两半分家，
    # 有重叠则至少有一块含完整语义。
    if overlap > 0 and len(chunks) > 1:
        with_ol: list[Chunk] = []
        for i, c in enumerate(chunks):
            if i == 0:
                with_ol.append(c)
                continue
            prev_tail = with_ol[-1].text[-overlap:]
            c.text = (prev_tail + c.text) if prev_tail not in c.text else c.text
            with_ol.append(c)
        chunks = with_ol

    return chunks


def chunk_document_by_page(doc: ParsedDoc, **kwargs) -> list[Chunk]:
    """Keep physical page boundaries, including overlap, for new uploads.

    The evaluated legacy corpus is unchanged. A chunk with one page field must
    never contain evidence from another page, even when either page is short.
    Unpaged formats retain the normal structure-aware splitting behavior.
    """
    chunks: list[Chunk] = []
    group: list[Block] = []
    for block in doc.blocks:
        if group and block.page != group[-1].page:
            chunks.extend(chunk_document(replace(doc, blocks=group), **kwargs))
            group = []
        group.append(block)
    if group:
        chunks.extend(chunk_document(replace(doc, blocks=group), **kwargs))
    for order, chunk in enumerate(chunks):
        chunk.order = order
    return chunks
