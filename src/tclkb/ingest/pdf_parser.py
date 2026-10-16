"""
文字版 PDF → UIF 解析器。

设计要点
--------
1. **逐页抽取，保留页码** —— 溯源的最小单位。用户问"这个参数哪来的"，
   必须能答出"第 16 页"，不能只说"某份说明书"。

2. **不做「聪明」的版面重组**。PDF 的文本抽取是线性的，恢复阅读顺序
   本身就是个难题（多栏、页眉页脚、跨页表格）。
   这里只做保守处理：按页切 → 按行切 → 按规则归类。
   宁可给下游多留信息，不在这里猜。

3. **规格区特殊处理**：说明书的规格章节几乎都是「字段：值」的键值对形式，
   抽成 KV 块，Step 3 的参数抽取可以直接用，不用再从散文里捞。

4. **区分三种失败**：
   - 抽不出文本      → 扫描版，应转 OCR
   - 文本极少(<50字/页) → 可能是图片页或矢量文本
   - 解析异常         → 记录但不静默丢弃
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .uif import Block, BlockKind, ParsedDoc

# ---------- 章节标记 ----------

SPEC_TITLES = [
    "整机技术规格", "技术规格", "规格参数", "技术参数", "产品规格",
    "规格", "主要规格", "Specification",
]
FAULT_TITLES = [
    "故障分析及排除", "故障排除", "故障与排除", "常见故障", "故障检修",
    "Troubleshooting", "故障处理",
]
# 页眉页脚常见噪音
NOISE_LINE = re.compile(
    r"^\s*(\d{1,3}|第?\s*\d{1,3}\s*页|[—\-–_=·.\s]{3,}|"
    r"(使用|安装|用户)说明书|目录|注意|警告)\s*$"
)
# A decimal is source data, not a numbered-list marker. A dot-number marker
# needs an explicit following space; ')', '、' and enclosed numbers are
# unambiguous punctuation. Preserve ambiguous no-space "1.Text" unchanged.
# Real specifications include 1.10A / 1.5W / 222.7kW•h/y; the old '\d+[.]'
# alternative silently deleted their integer part before value validation.
BULLET = re.compile(
    r"^\s*(?:[·•▪◦*]\s*|\d+\.(?=\s)\s+|\d+[)、]\s*|[（(]\d+[)）]\s*)"
)
KV_PAIR = re.compile(r"^\s*([\u4e00-\u9fa5A-Za-z0-9（）()\-/ ]{2,20})\s*[:：]\s*(.+)$")
# 目录条目：标题 + 一串点线 + 页码。如「八、规格参数........26」
TOC_LINE = re.compile(r"[.。·…]{3,}\s*\d{1,3}\s*$")
# 说明书里的固定套话开头，不是参数名
BOILERPLATE_KEYS = {
    "警告", "注意", "切记", "温馨提示", "提示", "说明", "注", "注1", "注2", "注3",
    "备注", "重要", "特别提示", "免责声明",
}


def _is_plausible_key(key: str) -> bool:
    """判断「：」左边那段是不是像参数名。

    为什么要这个函数？—— 初版 KV 正则太松，把正常句子也当成了键值对：
        节能 = 节能不仅是保护环境的需要，同时也可为您节省电费。
        您可在网站（http = //www.mee.gov.cn）上浏览到关于…

    判据（全是「反向排除」）：
      · 太长 → 是句子
      · 含 URL / 括号套长文 / 句末标点 → 是句子
      · 含常见动词开头 → 是句子
    """
    k = key.strip()
    if not (2 <= len(k) <= 12):
        return False
    if k in BOILERPLATE_KEYS:
        return False
    # 「1 节能」「2 提示」这类带序号前缀的是脚注/列表项，不是参数名
    if re.match(r'^\d{1,2}\s', k):
        return False
    if any(c in k for c in "http（）()【】《》<>"):
        return False
    if k.endswith(("。", "，", "；", "、", "的", "了", "是")):
        return False
    if any(c in k for c in "，。；！？"):
        return False
    return True


def _clean_line(s: str) -> str:
    s = s.replace("\u00a0", " ").replace("\u200b", "").replace("\ufeff", "")
    return re.sub(r"[ \t]+", " ", s).strip()


@dataclass
class PdfQuality:
    """PDF 的「文字可抽性」判定结果。"""

    pages: int
    total_chars: int
    avg_chars_per_page: float
    verdict: str          # text | scanned | sparse | error
    detail: str = ""


def probe_pdf(path: str | Path, sample_pages: int = 8) -> PdfQuality:
    """快速判断 PDF 是文字版还是扫描版。只抽前几页，不全量解析。

    为什么先探测？因为全量解析 30 页 PDF 很慢，
    而大部分 PDF 只需要知道「能不能抽文本」就够了。
    """
    try:
        import fitz  # PyMuPDF
    except ImportError as e:  # pragma: no cover
        return PdfQuality(0, 0, 0.0, "error", f"PyMuPDF 未安装: {e}")

    try:
        doc = fitz.open(str(path))
    except Exception as e:  # noqa: BLE001
        return PdfQuality(0, 0, 0.0, "error", f"{type(e).__name__}: {e}")

    try:
        n = len(doc)
        chars = 0
        checked = 0
        for i in range(min(n, sample_pages)):
            t = doc[i].get_text() or ""
            chars += len(t)
            checked += 1
        avg = chars / max(1, checked)
        if avg < 20:
            v, d = "scanned", f"平均 {avg:.0f} 字/页，基本无文本层"
        elif avg < 150:
            v, d = "sparse", f"平均 {avg:.0f} 字/页，文本稀疏（可能部分页是图）"
        else:
            v, d = "text", f"平均 {avg:.0f} 字/页，文本层完整"
        return PdfQuality(n, chars, avg, v, d)
    finally:
        doc.close()


SENT_END = ("。", "！", "？", "；", "：", ".", "!", "?", ";", ":")


def _lines_with_layout(page) -> list[tuple[str, float, float, float]]:
    """抽取「行 + 版面信息」：返回 [(文本, x0, y0, 宽度)]。

    ⚠️ 为什么不用 page.get_text()？
       它只给文本流，行与行的段落归属完全丢失。
       实测后果：一段话被切成几行，我按「短行=标题」的规则去猜，
       洗衣机说明书 1537 个块里判出 999 个「标题」——全错。

       page.get_text("blocks") 给出**每个视觉行的文本 + 坐标**，
       有了坐标就能用「行宽是否满」判断段落边界，这才是可靠的信号。
    """
    out: list[tuple[str, float, float, float]] = []
    for b in page.get_text("blocks"):
        if len(b) < 5:
            continue
        x0, y0, x1, _y1, text = b[0], b[1], b[2], b[3], b[4]
        if not isinstance(text, str) or not text.strip():
            continue
        for part in text.splitlines():
            t = _clean_line(part)
            if t:
                out.append((t, x0, y0, x1 - x0))
    return out


def _merge_lines_into_paragraphs(
    lines: list[tuple[str, float, float, float]],
) -> list[tuple[str, float]]:
    """按「行宽是否满 + 是否句末标点」把视觉行合并成段落。

    判据（实测有效）：
      · 上一行宽度 < 满行宽的 62%  → 段落结束（右边留白 = 段末）
      · 上一行以句末标点结尾        → 段落结束
      · 否则                        → 与下一行同属一段

    实测样本（空调说明书 p8）：
        宽  53  「TCL App简介：」            → 不满 + 冒号 → 断
        宽 171  「TCL App是由TCL推出的…」    → 满行 → 续
        宽 170  「场景中互联互通…」          → 满行 → 续
        宽  63  「属福利权益等服务。」        → 不满 + 句号 → 断 ✅
    """
    if not lines:
        return []
    full_w = max(w for _, _, _, w in lines) or 1.0
    out: list[tuple[str, float]] = []
    buf: list[str] = []
    page_no = 0.0
    for text, _x0, y0, w in lines:
        if not buf:
            page_no = y0
        buf.append(text)
        is_full = w >= full_w * 0.62
        ends = text.endswith(SENT_END)
        if not is_full or ends:
            out.append(("".join(buf), page_no))
            buf = []
    if buf:
        out.append(("".join(buf), page_no))
    return out


def parse_pdf(
    path: str | Path,
    source_url: str = "",
    doc_type: str = "manual",
    category_id: str | None = None,
    model: str = "",
    min_avg_chars: float = 20.0,
) -> tuple[ParsedDoc | None, PdfQuality]:
    """文字版 PDF → ParsedDoc。

    返回 (doc, quality)。doc 为 None 表示不该走文字链路（扫描版/解析失败）。
    """
    try:
        import fitz
    except ImportError:
        return None, PdfQuality(0, 0, 0.0, "error", "PyMuPDF 未安装")

    quality = probe_pdf(path)
    if quality.verdict == "error":
        return None, quality
    if quality.avg_chars_per_page < min_avg_chars:
        return None, quality

    try:
        doc = fitz.open(str(path))
    except Exception as e:  # noqa: BLE001
        return None, PdfQuality(0, 0, 0.0, "error", f"{type(e).__name__}: {e}")

    blocks: list[Block] = []
    section = ""            # 当前所在章节（规格/故障/正文）
    spec_page: int | None = None   # 规格标题出现的页码 —— KV 只在该页（±1）有效
    kv_buffer: list[tuple[str, str, int]] = []   # 规格区的键值对
    para_buf: list[str] = []                     # 累积中的段落行
    para_page: int | None = None

    def flush_kv() -> None:
        for k, v, pg in kv_buffer:
            blocks.append(
                Block(kind=BlockKind.KV, key=k, value=v, text=f"{k}：{v}",
                      order=len(blocks), page=pg, meta={"section": section})
            )
        kv_buffer.clear()

    def in_spec_zone(pno: int) -> bool:
        """当前页是否还在规格区内。

        ⚠️ 为什么要这个判断（实测踩的坑）：
           初版一旦进入 spec 章节就永不退出，导致后面所有页的「：」
           都被当成参数。实测后果：
               p7  节能 = 节能不仅是保护环境的需要…      ← 环保说明页
               p7  注1 = 本产品应用环保设计理念…        ← 脚注
               p14 黑色 = SPDIF数字音频输出            ← 这个倒是对的
               p15 首次连接 = 手机碰NFC标签…           ← 操作说明
           规格标题在 p6，但 KV 一路漏到 p15。

        真实规律：**规格表通常就一页**（顶多跨一页）。
        所以给规格区加页码时效，超范围就不再收集 KV。
        """
        if spec_page is None:
            return False
        return abs(pno - spec_page) <= 1

    def flush_para() -> None:
        """把累积的行合并成一个段落块。

        ⚠️ 为什么要合并：PDF 的文本抽取是「按视觉行」输出的，
           一段话会被切成 3~5 行。如果每行都当独立块，
           下游切块时会得到一堆碎片，检索和阅读都受影响。
           实测不合并时：洗衣机说明书 1537 个块里 999 个是「标题」——
           全是短行被误判。合并后标题数从 999 降到个位数。
        """
        nonlocal para_buf, para_page
        if not para_buf:
            return
        text = "".join(para_buf).strip()
        para_buf, para_page = [], None
        if not text:
            return
        blocks.append(
            Block(kind=BlockKind.PARAGRAPH, text=text, order=len(blocks),
                  page=para_page, meta={"section": section})
        )

    try:
        for pno in range(len(doc)):
            raw_lines = _lines_with_layout(doc[pno])
            merged = _merge_lines_into_paragraphs(raw_lines)

            for line, _y in merged:
                if NOISE_LINE.match(line):
                    continue

                # --- 已知章节标题（唯一可信的标题来源）---
                is_toc = bool(TOC_LINE.search(line))
                hit_spec = None if is_toc else next(
                    (t for t in SPEC_TITLES if t in line and len(line) <= 24), None)
                hit_fault = None if is_toc else next(
                    (t for t in FAULT_TITLES if t in line and len(line) <= 24), None)
                if hit_spec or hit_fault:
                    flush_para()
                    flush_kv()
                    blocks.append(
                        Block(kind=BlockKind.HEADING, text=line, level=2,
                              order=len(blocks), page=pno + 1)
                    )
                    section = "spec" if hit_spec else "fault"
                    spec_page = pno + 1 if hit_spec else None
                    continue

                # --- 规格区（有时效）：键值对 ---
                if section == "spec" and in_spec_zone(pno + 1):
                    m = KV_PAIR.match(line)
                    if m and _is_plausible_key(m.group(1)):
                        flush_para()
                        kv_buffer.append((m.group(1).strip(), m.group(2).strip(), pno + 1))
                        continue

                # --- 列表 ---
                if BULLET.match(line):
                    flush_para()
                    flush_kv()
                    blocks.append(
                        Block(kind=BlockKind.LIST, text=BULLET.sub("", line, count=1),
                              order=len(blocks), page=pno + 1, meta={"section": section})
                    )
                    continue

                # --- 普通行：_merge_lines_into_paragraphs 已保证是完整段落 ---
                flush_para()
                blocks.append(
                    Block(kind=BlockKind.PARAGRAPH, text=line,
                          order=len(blocks), page=pno + 1, meta={"section": section})
                )

        flush_para()
        flush_kv()
    finally:
        doc.close()

    # 规格章节结束标志：遇到明显的新章节就复位
    for b in blocks:
        if b.kind is BlockKind.HEADING and b.meta.get("section") in ("spec", "fault"):
            b.meta["section"] = b.meta.get("section")

    parsed = ParsedDoc(
        source_url=source_url,
        source_path=str(path),
        title=model or Path(path).stem,
        doc_type=doc_type,
        category_id=category_id,
        blocks=blocks,
    )
    parsed.meta.update({
        "quality": quality.verdict,
        "pages": quality.pages,
        "avg_chars_per_page": round(quality.avg_chars_per_page, 1),
        "sections": sorted({b.meta.get("section") for b in blocks if b.meta.get("section")}),
    })
    return parsed, quality
