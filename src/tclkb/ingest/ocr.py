"""
扫描版 PDF → UIF（OCR 链路）。

为什么单独一条链路？
-------------------
抽样实测：**34% 的说明书是扫描版**，且集中在冰箱（4/5）和智能门锁（3/5）。
这些 PDF 整页是图片，`get_text()` 抽出来是 0 字。
文字链路对它们完全无效，必须 OCR。

技术选型：RapidOCR（onnxruntime 版）
------------------------------------
对比过三个方案：
  · PaddleOCR      —— 要装 paddlepaddle（~500MB），16GB 机器上太重
  · tesseract      —— 要 brew install，系统级依赖
  · **RapidOCR**   —— onnxruntime 推理，模型 ~15MB，中文识别稳 ✅

另外 macOS 自带 Vision 框架也能 OCR 且零安装，但需要 PyObjC，
且中文识别质量不如 RapidOCR 稳定。所以用 RapidOCR。

关键参数
--------
  · DPI = 200：实测 150 会丢小字，300 内存翻倍且提升有限
  · 逐页处理：一页渲染完就 OCR 完就释放，不把 20 页图片堆在内存里
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .uif import Block, BlockKind, ParsedDoc

DEFAULT_DPI = 200
MIN_CONFIDENCE = 0.5          # 低于此置信度的识别结果丢弃


@dataclass
class OcrResult:
    ok: bool = False
    pages: int = 0
    total_lines: int = 0
    total_chars: int = 0
    error: str = ""
    per_page: list[dict] = field(default_factory=list)


class OcrEngine:
    """RapidOCR 单例。模型加载很慢，进程内只加载一次。"""

    _instance = None

    def __init__(self) -> None:
        from rapidocr_onnxruntime import RapidOCR

        self._ocr = RapidOCR()

    @classmethod
    def get(cls) -> "OcrEngine":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def run(self, image) -> list[tuple[str, float]]:
        """对一张图跑 OCR，返回 [(文本, 置信度)]。

        RapidOCR 的输出格式随版本变过：
            老版: [ [box, text, score], ... ] 或 [None]
            新版: (result, elapse) 元组
        这里做兼容处理 —— 这是接第三方库必须付的「学费」。
        """
        out = self._ocr(image)
        if out is None:
            return []
        # 新版返回 (result, elapse)
        if isinstance(out, tuple) and len(out) == 2 and isinstance(out[0], (list, type(None))):
            out = out[0]
        if not out:
            return []
        rows: list[tuple[str, float]] = []
        for item in out:
            if not item or len(item) < 3:
                continue
            _box, text, score = item[0], item[1], item[2]
            if text is None:
                continue
            rows.append((str(text).strip(), float(score)))
        return rows


def _clean(s: str) -> str:
    s = s.replace("\u00a0", " ")
    return re.sub(r"\s+", " ", s).strip()


def ocr_pdf(
    path: str | Path,
    source_url: str = "",
    doc_type: str = "manual",
    category_id: str | None = None,
    model: str = "",
    dpi: int = DEFAULT_DPI,
    max_pages: int = 60,
) -> tuple[ParsedDoc | None, OcrResult]:
    """扫描版 PDF → ParsedDoc。"""

    try:
        import pymupdf
    except ImportError:
        return None, OcrResult(ok=False, error="PyMuPDF 未安装")

    try:
        doc = pymupdf.open(str(path))
    except Exception as e:  # noqa: BLE001
        return None, OcrResult(ok=False, error=f"打开失败: {type(e).__name__}: {e}")

    res = OcrResult()
    blocks: list[Block] = []
    # ⚠️ OCR 的分块策略（实测踩坑后定）：
    #   初版把「整页 OCR 结果合并成一个块」——12~19 块/份，粒度太粗，
    #   下游切块时要么切不动要么切得很碎，检索质量差。
    #   现在按行处理，用启发式合并：
    #     · 连续短行（<24 字）→ 合并成一段（PDF 视觉行的碎片）
    #     · 长行（≥24 字）→ 独立成块（通常是完整的句子/条目）
    #   并且每块都带 page —— 溯源不能断。
    para_buf: list[str] = []
    para_page: int | None = None

    def flush_para() -> None:
        nonlocal para_buf, para_page
        if not para_buf:
            para_page = None
            return
        text = "".join(para_buf).strip()
        pg = para_page
        para_buf, para_page = [], None
        if text:
            blocks.append(Block(kind=BlockKind.PARAGRAPH, text=text,
                                order=len(blocks), page=pg,
                                meta={"source": "ocr"}))

    try:
        engine = OcrEngine.get()
    except Exception as e:  # noqa: BLE001
        doc.close()
        return None, OcrResult(ok=False, error=f"OCR 引擎加载失败: {type(e).__name__}: {e}")

    n_pages = min(len(doc), max_pages)
    try:
        for pno in range(n_pages):
            try:
                page = doc[pno]
                pix = page.get_pixmap(dpi=dpi)
                # RapidOCR 需要 numpy 数组（RGB）
                import numpy as np

                arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(
                    pix.height, pix.width, pix.n
                )
                if pix.n == 4:            # RGBA → RGB
                    arr = arr[:, :, :3]
                elif pix.n == 1:          # 灰度 → RGB
                    arr = np.stack([arr] * 3, axis=-1)
                lines = engine.run(arr)
                del arr, pix
            except Exception as e:  # noqa: BLE001
                res.per_page.append({"page": pno + 1, "error": f"{type(e).__name__}: {e}"})
                continue

            kept = [(t, s) for t, s in lines if t and s >= MIN_CONFIDENCE]
            chars = sum(len(t) for t, _ in kept)
            res.per_page.append({"page": pno + 1, "lines": len(kept), "chars": chars})
            res.total_lines += len(kept)
            res.total_chars += chars

            for text, score in kept:
                t = _clean(text)
                if not t:
                    continue
                if len(t) >= 24:
                    # 长行：先结算掉累积的短行，再独立成块
                    flush_para()
                    blocks.append(Block(kind=BlockKind.PARAGRAPH, text=t,
                                        order=len(blocks), page=pno + 1,
                                        meta={"source": "ocr"}))
                else:
                    if para_page is None:
                        para_page = pno + 1
                    para_buf.append(t)
            flush_para()   # 换页断段

        flush_para()
    finally:
        doc.close()

    res.pages = n_pages
    res.ok = res.total_chars > 0
    if not res.ok:
        res.error = "OCR 未得到任何文本"

    if not blocks:
        return None, res

    parsed = ParsedDoc(
        source_url=source_url,
        source_path=str(path),
        title=model or Path(path).stem,
        doc_type=doc_type,
        category_id=category_id,
        blocks=blocks,
    )
    parsed.meta.update({
        "source": "ocr",
        "dpi": dpi,
        "pages": res.pages,
        "ocr_lines": res.total_lines,
        "min_confidence": MIN_CONFIDENCE,
    })
    return parsed, res
