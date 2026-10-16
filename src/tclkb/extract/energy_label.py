"""空调技术参数/能效页专用解析。

原生文字按 y 归行、x 排序；标签为矢量路径时，从真实框线/横带
恢复格子再逐格识别。只接受明确的整机型号和参数标签，不按页号、
行号或型号中的数字推值。缺字段不补齐；多个整机或冲突值拒抽。
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from ..config.loader import get_registry
from ..normalize.model import resolve
from ..normalize.values import normalize_value
from .params import ParamRecord


@dataclass
class _Pair:
    key: str
    label: str
    value: str
    bbox: list[float]
    row: int = 0
    col: int = 0
    confidence: float = 1.0
    ocr: bool = False


def _flat(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text)).strip()


def _label_key(text: str) -> str:
    # 单字 line、中文全角标点与括号单位不改变参数语义。
    text = _flat(text)
    name = re.split(r"[\[(]", text, maxsplit=1)[0]
    if name == "整机型号":
        return "model"
    if name == "能效等级":
        return "energy_level"
    if name in {"全年能源消耗效率APF", "全年能源消耗效率", "APF"}:
        return "apf"
    if name == "额定制冷量":
        return "cooling_capacity_w"
    return ""


def _native_lines(page):
    lines = []
    for block in page.get_text("dict")["blocks"]:
        for line in block.get("lines", []):
            if abs(line.get("dir", (1, 0))[1]) > 0.1:
                continue  # 当前真实样本都是横排；未知方向不猜。
            text = "".join(span["text"] for span in line["spans"]).strip()
            if text:
                lines.append((list(line["bbox"]), text))
    return lines


def _group_rows(items):
    """items=(bbox, payload)，几何中心归行；不用 PDF 绘制顺序。"""
    rows = []
    for box, payload in sorted(items, key=lambda t: ((t[0][1] + t[0][3]) / 2, t[0][0])):
        cy = (box[1] + box[3]) / 2
        if rows and abs(cy - rows[-1][0]) <= 2.0:
            rows[-1][1].append((box, payload))
        else:
            rows.append((cy, [(box, payload)]))
    return [sorted(row, key=lambda t: t[0][0]) for _, row in rows]


def _native_pairs(lines):
    pairs = []
    for row_no, row in enumerate(_group_rows(lines)):
        # 只在真实 line 的边界拆标签和值，不能按固定 x/行号推断。
        for split in range(1, len(row)):
            label = "".join(text for _, text in row[:split])
            key = _label_key(label)
            if not key:
                continue
            value = "".join(text for _, text in row[split:])
            bbox = [min(b[0] for b, _ in row), min(b[1] for b, _ in row),
                    max(b[2] for b, _ in row), max(b[3] for b, _ in row)]
            pairs.append(_Pair(key, label, value, bbox, row_no, split))
    return pairs


def _grid_lines(page):
    """只保留宽框线/横带与长纵线，排除成百上千个字体轮廓。

    填充横带也是行边界。近似竖直的线允许不到 1.5pt 的倾斜，
    YP2Tc 的真实中线在整页高度上偏了 0.77pt。
    """
    lines, ys, band_sides = [], set(), {}
    for path in page.get_drawings():
        rect = path["rect"]
        if rect.width >= page.rect.width * 0.4 and 3 <= rect.height <= page.rect.height * 0.08:
            x0, y0, x1, y1 = rect
            lines.extend([((x0, y0), (x1, y0)), ((x0, y1), (x1, y1)),
                          ((x0, y0), (x0, y1)), ((x1, y0), (x1, y1))])
            ys.update((round(y0, 1), round(y1, 1)))
            for x in (x0, x1):
                band_sides.setdefault(round(x, 1), []).append((y0, y1))
        for item in path["items"]:
            if item[0] == "re" and item[1].width >= page.rect.width * 0.4:
                x0, y0, x1, y1 = item[1]
                lines.extend([((x0, y0), (x1, y0)), ((x0, y1), (x1, y1)),
                              ((x0, y0), (x0, y1)), ((x1, y0), (x1, y1))])
                ys.update((round(y0, 1), round(y1, 1)))
            elif item[0] == "l":
                a, b = item[1:3]
                if abs(a.x - b.x) <= 1.5 and abs(a.y - b.y) >= page.rect.height * 0.3:
                    x = (a.x + b.x) / 2
                    lines.append(((x, a.y), (x, b.y)))
    # 灰白交替表的白色行没有左右框线。由反复对齐的横带边缘
    # 补齐这一连续纵边界，而不是凭固定列宽补一个想象中的表。
    for x, spans in band_sides.items():
        if len(spans) >= 4:
            lines.append(((x, min(a for a, _ in spans)), (x, max(b for _, b in spans))))
    return lines if len(ys) >= 12 else []


def _recognize_cell(page, bbox):
    """格子几何已有，只跑 recognition，避免整页检测丢失版面。"""
    import numpy as np
    import pymupdf
    from ..ingest.ocr import OcrEngine

    rect = pymupdf.Rect(bbox) + (0.7, 0.7, -0.7, -0.7)
    if rect.is_empty:
        return "", 0.0
    pix = page.get_pixmap(matrix=pymupdf.Matrix(200 / 72, 200 / 72), clip=rect, alpha=False)
    arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
    # RapidOCR 1.2.3 的 __call__(**kwargs) 实际忽略 use_det/use_cls。
    # 直接调用现有 recognizer，才真的不运行检测/方向分类。
    results, _ = OcrEngine.get()._ocr.text_recognizer([arr])
    if not results or len(results) != 1:
        return "", 0.0
    return str(results[0][0]).strip(), float(results[0][1])


def _cell_text(page, bbox, native):
    selected = [(b, t) for b, t in native
                if bbox[0] <= (b[0] + b[2]) / 2 <= bbox[2]
                and bbox[1] <= (b[1] + b[3]) / 2 <= bbox[3]]
    if selected:
        text = "".join(t for row in _group_rows(selected) for _, t in row)
        return text, 1.0, False
    text, confidence = _recognize_cell(page, bbox)
    return text, confidence, True


def _geometry_pairs(page, lines, native):
    # PyMuPDF 会把无文本的表格从 finder.tables 删掉，但 finder.cells
    # 仍保留真实相交格子。全路径文字页必须读 cells，不能读图片数量。
    finder = page.find_tables(paths=[], add_lines=lines, use_layout=False)
    cells = [list(b) for b in finder.cells
             if b[2] - b[0] >= page.rect.width * 0.08 and b[3] - b[1] >= 4]
    if not 12 <= len(cells) <= 256:
        return []
    pairs = []
    for row_no, row in enumerate(_group_rows([(b, None) for b in cells])):
        for col, (box, _) in enumerate(row[:-1]):
            label, score, ocr = _cell_text(page, box, native)
            key = _label_key(label)
            right = row[col + 1][0]
            # 必须共享一条实际边界；并排独立表之间不跨空白关联。
            if abs(box[2] - right[0]) > 2.0:
                continue
            pair_box = [box[0], min(box[1], right[1]), right[2], max(box[3], right[3])]
            value, vscore, vocr = _cell_text(page, right, native) if key else ("", 0.0, False)
            if not key or score < 0.65 or vscore < 0.8:
                # 单个细字体“1”无上下文时不稳定；识别同一几何行的
                # 完整标签+值，要求两者都实际出现在 OCR 文本中。
                joined, combined_score = _recognize_cell(page, pair_box)
                found = None
                for split in range(1, len(joined)):
                    left, tail = joined[:split], joined[split:]
                    candidate = _label_key(left)
                    if candidate and (candidate == "model" or _validated_value(candidate, tail)):
                        found = (candidate, left, tail)
                        break
                if not found or combined_score < 0.7:
                    continue
                key, label, combined_value = found
                # 原生文本的数值/型号优先，OCR 仅补缺失的证据。
                value, vscore, vocr = _cell_text(page, right, native)
                if not value or vocr:
                    value = combined_value
                score, ocr = combined_score, True
                vscore = combined_score
            pairs.append(_Pair(key, label, value,
                               pair_box,
                               row_no, col + 1, min(score, vscore), ocr or vocr))
    return pairs


def _validated_value(key, raw):
    value = _flat(raw)
    if key == "energy_level":
        m = re.fullmatch(r"([1-5一二三四五])级?", value)
        if m:
            return dict(zip("12345一二三四五", ["一级", "二级", "三级", "四级", "五级"] * 2))[m[1]]
    elif key == "apf" and re.fullmatch(r"\d+(?:\.\d+)?", value):
        return value if 0 < float(value) < 20 else ""
    elif key == "cooling_capacity_w" and re.fullmatch(r"\d+(?:\.\d+)?(?:[wW])?", value):
        number = value.rstrip("wW")
        return number if 100 < float(number) < 100000 else ""
    return ""


def _records(pairs, page_index, reg):
    models = {}
    values = {}
    for pair in pairs:
        if pair.key == "model":
            compact = re.sub(r"[^A-Za-z0-9]", "", _flat(pair.value)).upper()
            refs = resolve(_flat(pair.value), reg=reg, source_section="air_conditioners",
                           default_category="air_conditioner")
            exact = [r for r in refs if r.category_id == "air_conditioner" and r.normalized == compact]
            if exact:
                models[compact] = exact[0]
            else:
                return []  # 明确型号标签后多个/残缺型号不能靠文件名补全。
        else:
            value = _validated_value(pair.key, pair.value)
            if value:
                values.setdefault(pair.key, {})[value] = pair
            else:
                return []  # 明确标签下出现非法值时，不用部分结果掩盖异常。
    # Each labelled value has its own evidence. An unreadable grade must not
    # erase a confidently read APF or rated capacity; never infer the missing
    # field from a model suffix, neighbouring row or another parameter.
    if len(models) != 1 or set(values) not in (
            {"energy_level", "apf", "cooling_capacity_w"},
            {"apf", "cooling_capacity_w"}):
        return []
    if any(len(v) != 1 for v in values.values()):
        return []  # 同页冲突参数，绝不挑首个或多数值。
    model = next(iter(models.values()))
    cat = reg.get("air_conditioner")
    records = []
    for key, choices in values.items():
        cleaned, pair = next(iter(choices.items()))
        pdef = cat.get_parameter(key)
        if pdef is None:
            continue
        normalized = normalize_value(cleaned, pdef)
        records.append(ParamRecord(
            model_raw=model.raw, model_normalized=model.normalized,
            category_id=cat.id, model_confidence=model.confidence,
            param_key=key, param_raw=pair.label, param_confidence=pair.confidence,
            value_raw=pair.value, value_num=normalized.value_num,
            value_text=normalized.value_text, unit=normalized.unit,
            page=page_index + 1, row=pair.row, col=pair.col,
            table_source="energy_label", confidence=model.confidence * pair.confidence,
            source_bbox=pair.bbox,
            source_excerpt=f"整机型号 {model.raw}；{pair.label}：{pair.value}",
            warnings=(["标签或值由格子OCR识别，保留原始页与坐标"] if pair.ocr else []),
        ))
    return records


def extract_energy_params(doc, page_index: int, reg=None, doc_model: str = "", cache_dir=None) -> list[ParamRecord]:
    """从一个0-based页独立抽取有证据的能效字段；不推测缺失字段。

    doc_model 保留给调用方兼容，不用于替代本页的整机标签。
    cache_dir 当前未使用，避免文件名/页号缓存错误复用 PDF 内容。
    该函数只适用于调用方已判定为空调的文档，不负责品类判定。
    """
    if not 0 <= page_index < len(doc):
        return []
    reg = reg or get_registry()
    page = doc[page_index]
    native = _native_lines(page)
    text = "".join(t for _, t in native)
    pairs = _native_pairs(native)
    records = _records(pairs, page_index, reg)
    if len(records) == 3:
        return records
    # 普通正文有充分文本且没有能效页标签时，连框线检测都不用做。
    chinese_chars = len(re.findall(r"[\u4e00-\u9fff]", text))
    if (len(text) > 160 and chinese_chars > len(text) * 0.5
            and not any(k in _flat(text) for k in ("APF", "能效等级", "技术参数"))):
        return records
    lines = _grid_lines(page)
    if not lines:
        return records
    return _records(pairs + _geometry_pairs(page, lines, native), page_index, reg)
