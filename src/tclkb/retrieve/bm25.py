"""
BM25 检索索引。

为什么用 BM25 而不是向量检索（先做这个）
--------------------------------------
1. **零依赖**：不需要下载 embedding 模型（你的网络环境下载大模型很折腾）
2. **可解释**：能说出"为什么这篇被检索到"（词频 + 逆文档频率），调试容易
3. **对"强标识符"友好**：型号 `55C655`、故障码 `E5` 这种精确串，
   BM25 能精确匹配；向量检索反而可能把 `55C655` 和 `55C755` 混在一起

向量检索后面再加（Step 4 后半），两者用 RRF 融合。

中文分词：字元二元组（character bigram）
--------------------------------------
为什么不用 jieba：
  · 少一个依赖
  · 说明书面语里，二元组的效果接近词典分词（BM25 只关心词频统计）
  · 对未登录词（新型号 `BCD-205TF1`）反而更稳

做法：`"总容积205L"` → `["总容", "容积", "积2", "20", "05", "5L"]`（相邻 2 字）
      英文/数字整词保留：`"HDMI 2.1"` → `["hdmi", "2.1"]`
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from .chunker import Chunk

# 英文/数字串（含小数点、连字符）
TOKEN_RE = re.compile(r"[A-Za-z0-9]+(?:[.\-][A-Za-z0-9]+)*")
CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def tokenize(text: str) -> list[str]:
    """中英混合分词：英文/数字整词 + 中文字元二元组。"""
    if not text:
        return []
    text = text.lower()
    tokens: list[str] = []

    # 先把英文/数字片段抠出来
    ascii_spans: list[tuple[int, int]] = []
    for m in TOKEN_RE.finditer(text):
        ascii_spans.append((m.start(), m.end()))
        tokens.append(m.group(0))

    # 剩下的部分按中文字元二元组切
    pos = 0
    for s, e in ascii_spans:
        _cjk_bigrams(text, pos, s, tokens)
        pos = e
    _cjk_bigrams(text, pos, len(text), tokens)
    return [t for t in tokens if t]


def _cjk_bigrams(text: str, start: int, end: int, out: list[str]) -> None:
    seg = text[start:end]
    chars = list(seg)
    for i in range(len(chars) - 1):
        if CJK_RE.match(chars[i]) and CJK_RE.match(chars[i + 1]):
            out.append(chars[i] + chars[i + 1])
        elif CJK_RE.match(chars[i]) or CJK_RE.match(chars[i + 1]):
            # 单字也保留（有些参数名就一两个字，如「匹数」）
            if CJK_RE.match(chars[i]):
                out.append(chars[i])


@dataclass
class BM25Index:
    """一个可持久化的 BM25 索引。"""

    k1: float = 1.5          # 词频饱和参数
    b: float = 0.75          # 长度归一化参数
    chunks: list[Chunk] = field(default_factory=list)
    _tf: list[Counter] = field(default_factory=list)      # 每块的词频
    _df: Counter = field(default_factory=Counter)         # 每个词的文档频率
    _len: list[int] = field(default_factory=list)         # 每块长度
    _avgdl: float = 0.0

    # ---------- 构建 ----------
    def build(self, chunks: list[Chunk]) -> None:
        self.chunks = chunks
        self._tf = [Counter(tokenize(c.text)) for c in chunks]
        self._len = [sum(tf.values()) for tf in self._tf]
        self._df = Counter()
        for tf in self._tf:
            for tok in tf:
                self._df[tok] += 1
        self._avgdl = sum(self._len) / max(1, len(self._len))

    # ---------- 检索 ----------
    def search(self, query: str, top_k: int = 5,
               where: dict | None = None) -> list[tuple[Chunk, float]]:
        """检索。where 支持按 category_id / doc_type 过滤。"""
        if not self.chunks:
            return []
        q_tokens = tokenize(query)
        if not q_tokens:
            return []

        n_docs = len(self.chunks)
        scores: list[tuple[int, float]] = []

        for i, tf in enumerate(self._tf):
            c = self.chunks[i]
            if where:
                if "category_id" in where and c.category_id != where["category_id"]:
                    continue
                if "doc_type" in where and c.doc_type != where["doc_type"]:
                    continue
            score = 0.0
            dl = self._len[i] or 1
            for tok in set(q_tokens):
                f = tf.get(tok, 0)
                if f == 0:
                    continue
                df = self._df.get(tok, 0)
                idf = math.log(1 + (n_docs - df + 0.5) / (df + 0.5))
                score += idf * (f * (self.k1 + 1)) / (
                    f + self.k1 * (1 - self.b + self.b * dl / max(1e-9, self._avgdl))
                )
            if score > 0:
                scores.append((i, score))

        scores.sort(key=lambda x: -x[1])
        return [(self.chunks[i], s) for i, s in scores[:top_k]]

    # ---------- 持久化 ----------
    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "k1": self.k1, "b": self.b, "avgdl": self._avgdl,
            "chunks": [c.to_dict() for c in self.chunks],
            "df": dict(self._df),
        }, ensure_ascii=False), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> "BM25Index":
        d = json.loads(path.read_text(encoding="utf-8"))
        idx = cls(k1=d["k1"], b=d["b"])
        idx.chunks = [Chunk(text=c["text"], doc_title=c.get("doc_title", ""),
                            source_url=c.get("source_url", ""),
                            source_path=c.get("source_path", ""),
                            doc_type=c.get("doc_type", ""),
                            category_id=c.get("category_id", ""),
                            page=c.get("page"), heading=c.get("heading", ""),
                            kinds=c.get("kinds", []), order=c.get("order", 0))
                      for c in d["chunks"]]
        idx._tf = [Counter(tokenize(c.text)) for c in idx.chunks]
        idx._len = [sum(tf.values()) for tf in idx._tf]
        idx._df = Counter(d["df"])
        idx._avgdl = d["avgdl"]
        return idx

    def stats(self) -> dict:
        from collections import Counter as C
        return {
            "chunks": len(self.chunks),
            "avg_len": round(self._avgdl, 1),
            "vocab": len(self._df),
            "by_doc_type": dict(C(c.doc_type for c in self.chunks)),
            "by_category": dict(C(c.category_id or "(none)" for c in self.chunks)),
        }
