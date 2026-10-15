"""
统一中间格式（UIF, Unified Intermediate Format）。

为什么需要这一层？
-----------------
数据源五花八门：官网 HTML、博客文章、PDF 说明书、Excel 参数表、
以后可能还有 doccano 导出的标注数据。

如果下游（抽取层、切块层）直接吃原始格式，就会变成：
    if 是HTML: ...
    elif 是PDF: ...
    elif 是Excel: ...
每加一种格式，所有下游模块都要改一遍 —— 这是初学者最容易掉进去的坑。

UIF 的做法：所有解析器都把结果转成**同一种结构**，
下游只认这一种。加数据源 = 加一个解析器，下游零改动。

结构设计
--------
    ParsedDoc
      ├─ 元数据（来源、类型、抓取时间、校验和）
      └─ blocks: [Block, Block, ...]   ← 按阅读顺序排列

为什么是「块」而不是「一整篇文本」？因为下游要做三件不同的事：
    ① 切块建索引      → 需要块边界
    ② 表格抽参数      → 需要知道这是表格，且保留行列结构
    ③ 溯源定位        → 需要知道这段话在原文的哪个位置

一整篇纯文本，这三件事一件都做不了。

⚠️ 一个关键取舍：块**尽量保留原始结构**，不做「聪明」的合并。
   宁可给下游多留信息，也不要在这里丢信息 ——
   解析层丢的信息，下游永远找不回来。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any


class BlockKind(str, Enum):
    """块的类型。类型决定了下游怎么处理它。"""

    HEADING = "heading"        # 标题（带 level）
    PARAGRAPH = "paragraph"    # 正文段落
    TABLE = "table"            # 表格（保留行列结构）
    LIST = "list"              # 列表项
    KV = "kv"                  # 键值对（如「型号：C11」）
    CAPTION = "caption"        # 图注
    FAQ = "faq"                # 问答对（问句 + 答句）
    OTHER = "other"


@dataclass(slots=True)
class Block:
    """一个内容块。UIF 的最小单位。"""

    kind: BlockKind
    text: str = ""
    order: int = 0                     # 在文档内的阅读顺序
    level: int = 0                     # HEADING 用：1=一级标题
    page: int | None = None            # 页码（PDF 用；HTML 通常为 None）
    bbox: tuple[float, float, float, float] | None = None   # 坐标（PDF/版面解析用）

    # TABLE 专用：二维数组
    rows: list[list[str]] = field(default_factory=list)
    header: list[str] = field(default_factory=list)

    # KV 专用
    key: str = ""
    value: str = ""

    meta: dict[str, Any] = field(default_factory=dict)

    # ---------- 便利属性 ----------

    @property
    def is_structured(self) -> bool:
        """是否是「有结构」的块（表格/键值对）。

        这个判断很实用：结构化块该走参数抽取，纯文本块该走检索。
        """
        return self.kind in (BlockKind.TABLE, BlockKind.KV)

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "kind": self.kind.value,
            "text": self.text,
            "order": self.order,
        }
        if self.level:
            d["level"] = self.level
        if self.page is not None:
            d["page"] = self.page
        if self.bbox is not None:
            d["bbox"] = list(self.bbox)
        if self.rows:
            d["rows"] = self.rows
            if self.header:
                d["header"] = self.header
        if self.key or self.value:
            d["key"] = self.key
            d["value"] = self.value
        if self.meta:
            d["meta"] = self.meta
        return d


@dataclass(slots=True)
class ParsedDoc:
    """一份解析后的文档。所有数据源的统一出口。"""

    source_url: str = ""
    source_path: str = ""
    title: str = ""
    doc_type: str = "other"
    category_id: str | None = None
    site_section: str = ""              # 来源站点分区（如 blog/guides）
    fetched_at: datetime | None = None

    blocks: list[Block] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)

    # ---------- 校验和：增量更新的开关 ----------

    @property
    def checksum(self) -> str:
        """基于**正文字符**算校验和。

        ⚠️ 注意：不能用「抓取时间」或「整个 HTML」算 ——
           页面里的导航、推荐位、广告每天都在变，
           用整页算校验和会导致「内容没变也算成变了」，
           每次重跑都白跑几小时流水线。

        只对正文块算，才能真实反映「知识有没有更新」。
        """
        h = hashlib.sha256()
        for b in self.blocks:
            h.update(b.kind.value.encode())
            h.update(b.text.encode("utf-8"))
            if b.rows:
                for row in b.rows:
                    h.update("|".join(row).encode("utf-8"))
            h.update(b"\x00")
        return h.hexdigest()[:32]

    # ---------- 便利访问 ----------

    @property
    def plain_text(self) -> str:
        """全文纯文本。用于检索与 LLM 输入。"""
        return "\n".join(b.text for b in self.blocks if b.text)

    @property
    def tables(self) -> list[Block]:
        return [b for b in self.blocks if b.kind is BlockKind.TABLE]

    @property
    def headings(self) -> list[Block]:
        return [b for b in self.blocks if b.kind is BlockKind.HEADING]

    @property
    def char_count(self) -> int:
        return sum(len(b.text) for b in self.blocks)

    def is_usable(self, min_chars: int = 300) -> bool:
        """内容量够不够用？

        这个检查很必要：抓到的页面可能是 404 页、验证页、
        或者「需要 JS 渲染」的空壳 —— 它们都有 HTML，
        但正文是空的。不检查就入库，会污染整个知识库。
        """
        return self.char_count >= min_chars

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ParsedDoc":
        """从 to_dict() 的结果还原。

        ⚠️ 为什么必须对称实现：Step 4 的检索索引要从
           data/parsed/*.jsonl 读回文档。只有 to_dict 没有 from_dict，
           读回来还得手写一遍字段映射 —— 两处各写一套迟早不一致。
        """
        blocks = []
        for b in d.get("blocks", []):
            try:
                kind = BlockKind(b.get("kind", "paragraph"))
            except ValueError:
                kind = BlockKind.PARAGRAPH
            blocks.append(Block(
                kind=kind,
                text=b.get("text", ""),
                order=b.get("order", 0),
                level=b.get("level"),
                page=b.get("page"),
                bbox=tuple(b["bbox"]) if b.get("bbox") else None,
                rows=b.get("rows"),
                header=b.get("header"),
                key=b.get("key"),
                value=b.get("value"),
                meta=b.get("meta") or {},
            ))
        # ⚠️ 不传 checksum：它是 @property（基于正文实时算），不是字段。
        #    初版当字段传，直接 TypeError。
        from datetime import datetime as _dt
        fa = d.get("fetched_at")
        return cls(
            source_url=d.get("source_url", ""),
            source_path=d.get("source_path", ""),
            title=d.get("title", ""),
            doc_type=d.get("doc_type", "other"),
            category_id=d.get("category_id"),
            site_section=d.get("site_section", ""),
            fetched_at=_dt.fromisoformat(fa) if isinstance(fa, str) else None,
            blocks=blocks,
            meta=d.get("meta") or {},
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_url": self.source_url,
            "source_path": self.source_path,
            "title": self.title,
            "doc_type": self.doc_type,
            "category_id": self.category_id,
            "site_section": self.site_section,
            "checksum": self.checksum,
            "char_count": self.char_count,
            "block_count": len(self.blocks),
            "blocks": [b.to_dict() for b in self.blocks],
            "meta": self.meta,
        }
