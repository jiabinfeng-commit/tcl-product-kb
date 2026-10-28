"""Cloud table candidates backed by local, immutable cell ownership proofs.

This module neither calls a model nor writes parameters. A cloud response may
choose coordinates, but cannot invent a cell, inherit a blank merged header,
drop part of a value or decide which product owns another row's value. Callers
must still run the normal configured value/unit validation before persistence.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Iterable, Mapping

from .uif import BlockKind
from ..extract.params import ParamRecord


@dataclass(frozen=True)
class SourceCell:
    row: int
    col: int
    text: str
    row_span: int = 1
    col_span: int = 1
    bbox: tuple[float, float, float, float] | None = None

    @property
    def coordinate(self):
        return self.row, self.col

    @property
    def cx(self):
        return (self.bbox[0] + self.bbox[2]) / 2

    @property
    def cy(self):
        return (self.bbox[1] + self.bbox[3]) / 2


@dataclass(frozen=True)
class TableSection:
    table_id: str
    page: int | None
    block_order: int | None
    cells: tuple[SourceCell, ...]
    source_text: str = ""
    geometry: bool = False
    ambiguous: bool = False

    def to_prompt(self) -> dict:
        cells = []
        for cell in self.cells:
            item = {"row": cell.row, "col": cell.col, "text": cell.text,
                    "row_span": cell.row_span, "col_span": cell.col_span}
            if self.geometry and cell.bbox is not None:
                item["bbox"] = list(cell.bbox)
            cells.append(item)
        return {"kind": "table", "table_id": self.table_id, "page": self.page,
                "block_order": self.block_order, "geometry": self.geometry,
                "ambiguous": self.ambiguous, "cells": cells}


def sections_from_blocks(doc) -> list[TableSection]:
    """Keep original row positions; do not guess that row zero is a header."""
    sections = []
    for index, block in enumerate(doc.blocks):
        if block.kind is not BlockKind.TABLE:
            continue
        rows = ([block.header] if block.header else []) + (block.rows or [])
        cells = tuple(SourceCell(row, col, str(text))
                      for row, line in enumerate(rows) for col, text in enumerate(line))
        sections.append(TableSection(f"block-{block.order}-{index}", block.page,
                        block.order, cells, block.text,
                        ambiguous=bool(block.meta.get("merged_cells"))))
    return sections


def section_from_table(table, table_id: str, *, block_order: int | None = None,
                       source_text: str = "", geometry: bool | None = None) -> TableSection:
    """Accept PDF cells without changing their coordinates or real bounding boxes.

    Native fragments can have different x0 positions even in the same visual
    column. Their row/col numbers identify fragments, while bbox proves layout.
    `source_text` must be the original page/block text, not a synthesized grid.
    """
    if geometry is None:
        source = str(getattr(table, "source", ""))
        geometry = source.startswith("native_") and not source.startswith("native_grid")
    cells = []
    ambiguous = False
    for cell in table.cells:
        bbox = tuple(float(getattr(cell, key)) for key in ("x0", "y0", "x1", "y1"))
        if not all(math.isfinite(n) for n in bbox) or bbox[2] <= bbox[0] or bbox[3] <= bbox[1]:
            ambiguous = True
        cells.append(SourceCell(cell.row, cell.col, cell.text,
                                cell.row_span, cell.col_span, bbox))
    if len({cell.coordinate for cell in cells}) != len(cells):
        ambiguous = True
    return TableSection(str(table_id), table.page or None, block_order, tuple(cells),
                        source_text, bool(geometry), ambiguous)


def _names(models: Iterable) -> set[str]:
    if isinstance(models, Mapping):
        models = models.values()
    return {item if isinstance(item, str) else item.raw for item in models}


def _quantity_token(token: str) -> bool:
    from ..normalize.values import MULTIPLIERS, UNIT_ALIASES
    for part in token.split("/"):
        match = re.fullmatch(r"([+-]?\d+(?:\.\d+)?)([^\s]+)", part)
        if not match or match[2] not in UNIT_ALIASES and match[2] not in MULTIPLIERS:
            return False
    return True


def _model_tokens(text: str, names: set[str], excluded: Iterable[str] = ()) -> set[str]:
    """Recognize only a complete, plain model-token list, never quantities.

    An explicit plain model list may contain an unfamiliar token alongside a
    verified one. This proves only the literal listed verified member. Words,
    sentences, prefixes, concatenations and inferred unknown products fail.
    """
    tokens = [token for token in re.split(r"[\s,，、;；|｜]+", text.strip())
              if token and token not in {"/", "／"}]
    if not tokens:
        return set()
    excludes = {word.casefold() for word in excluded}
    if any(token.casefold() in excludes and token not in names for token in tokens):
        return set()
    if not all(token in names or (re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9./+_-]{2,63}", token)
               and re.search(r"[A-Za-z]", token) and re.search(r"\d", token)
               and not _quantity_token(token)) for token in tokens):
        return set()
    return set(tokens)


def _models_in_cell(text: str, names: set[str]) -> set[str]:
    """Only already verified members can become parameter owners."""
    return _model_tokens(text, names) & names


def _ownership_model_cells(section, names, category):
    # Unknown complete model headers still break inheritance from an older
    # known model. They are barriers, never product/parameter candidates.
    return [cell for cell in section.cells if cell.text.strip()
            and _model_tokens(cell.text, names, category.model_excludes)]


def _parameter_key(text: str, category) -> str:
    from ..extract.params import _norm_name, match_parameter
    normalized = _norm_name(text)
    hits = []
    for parameter in category.parameters:
        for alias in {parameter.name, *parameter.aliases}:
            word = _norm_name(alias)
            if len(word) < 2:
                continue
            hits.extend((match.start(), match.end(), parameter.key)
                        for match in re.finditer(re.escape(word), normalized))
    # A specific alias may contain a generic shorter alias (烘干容量/容量).
    # Disjoint configured field names are different: a cloud cannot choose
    # one of their values from a physically merged label/value region.
    strongest = [hit for hit in hits if not any(other[0] <= hit[0] and other[1] >= hit[1]
                  and other[1]-other[0] > hit[1]-hit[0] for other in hits)]
    if len({hit[2] for hit in strongest}) > 1:
        return ""
    key, score = match_parameter(text, category)
    return key if key and score >= .8 else ""


def _coordinate(value):
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    if any(type(number) is not int or number < 0 for number in value):
        return None
    return tuple(value)


def _plain(cell: SourceCell) -> bool:
    return bool(cell.text.strip()) and cell.row_span == cell.col_span == 1


def _same_visual_row(left: SourceCell, right: SourceCell) -> bool:
    if left.bbox is None or right.bbox is None:
        return False
    overlap = min(left.bbox[3], right.bbox[3]) - max(left.bbox[1], right.bbox[1])
    height = min(left.bbox[3]-left.bbox[1], right.bbox[3]-right.bbox[1])
    return overlap >= height * .45 and abs(left.cy-right.cy) <= max(3., height * .6)


def _column_contains(header: SourceCell, value: SourceCell) -> bool:
    return header.bbox[0]-3 <= value.cx <= header.bbox[2]+3


def _nearest_horizontal(cells, value):
    eligible = [cell for cell in cells if cell.coordinate != value.coordinate
                and _same_visual_row(cell, value)]
    if not eligible:
        return None
    gaps = [(abs(cell.cx-value.cx), cell) for cell in eligible]
    best = min(distance for distance, _cell in gaps)
    nearest = [cell for distance, cell in gaps if abs(distance-best) <= 1]
    return nearest[0] if len(nearest) == 1 else None


def _nearest_vertical(cells, value):
    eligible = [cell for cell in cells if cell.cy < value.cy-3
                and _column_contains(cell, value)]
    if not eligible:
        return None
    nearest_y = max(cell.cy for cell in eligible)
    nearest = [cell for cell in eligible if abs(cell.cy-nearest_y) <= 2]
    return nearest[0] if len(nearest) == 1 else None


def _grid_binding(section, model, label, value, orientation, names, category):
    model_cells = _ownership_model_cells(section, names, category)
    parameter_cells = [cell for cell in section.cells if _plain(cell)
                       and _parameter_key(cell.text, category)]
    if orientation == "model_in_col":
        if not (model.col == value.col and label.row == value.row
                and model.row < value.row and label.col != value.col):
            return False
        # A newer model-header row starts a new group even if this particular
        # column is blank there. Never fill a blank with an older model.
        header_rows = {cell.row for cell in model_cells if cell.row < value.row}
        if not header_rows or model.row != max(header_rows):
            return False
        row_labels = [cell for cell in parameter_cells if cell.row == value.row]
        if not row_labels:
            return False
        nearest = min(abs(cell.col-value.col) for cell in row_labels)
        owners = [cell for cell in row_labels if abs(cell.col-value.col) == nearest]
        return len(owners) == 1 and owners[0].coordinate == label.coordinate
    if orientation == "model_in_row":
        if not (model.row == value.row and label.col == value.col
                and label.row < value.row and model.col != value.col):
            return False
        row_models = [cell for cell in model_cells if cell.row == value.row]
        nearest = min((abs(cell.col-value.col) for cell in row_models), default=-1)
        owners = [cell for cell in row_models if abs(cell.col-value.col) == nearest]
        column_labels = [cell for cell in parameter_cells if cell.col == value.col
                         and cell.row < value.row]
        return (len(owners) == 1 and owners[0].coordinate == model.coordinate
                and bool(column_labels) and label.row == max(cell.row for cell in column_labels))
    return False


def _geometry_binding(section, model, label, value, orientation, names, category):
    model_cells = _ownership_model_cells(section, names, category)
    parameter_cells = [cell for cell in section.cells if _plain(cell)
                       and _parameter_key(cell.text, category)]
    if orientation == "model_in_col":
        vertical = _nearest_vertical(model_cells, value)
        horizontal = _nearest_horizontal(parameter_cells, value)
        if vertical != model or horizontal != label:
            return False
        # Competing model columns covered by a wide value are ambiguous.
        if any(cell != model and _same_visual_row(cell, model)
               and value.bbox[0] < cell.cx < value.bbox[2] for cell in model_cells):
            return False
        return not any(model.cy+3 < cell.cy < value.cy-3 for cell in model_cells)
    if orientation == "model_in_row":
        horizontal = _nearest_horizontal(model_cells, value)
        vertical = _nearest_vertical(parameter_cells, value)
        return horizontal == model and vertical == label
    return False


def _label_units(text):
    """读取括号内的完整单位，包括 kg/12h 和嵌套括号中的 dB(A)。"""
    from ..normalize.values import unit_signature
    text = text.replace('（', '(').replace('）', ')')
    depth, start, units = 0, 0, []
    for index, char in enumerate(text):
        if char == '(':
            if depth == 0:
                start = index + 1
            depth += 1
        elif char == ')' and depth:
            depth -= 1
            if depth == 0:
                content = text[start:index].strip()
                if unit_signature(content) is not None or re.fullmatch(
                        r'[A-Za-z0-9μu%℃°/²㎡•·⋅]+|英寸|吋|寸|瓦|伏|安|赫兹|升|公斤|千克|分贝|匹|平方米', content):
                    units.append(content)
    return units


def _unit_matches_value(unit, raw, pdef):
    from ..normalize.values import unit_signature, complete_measurement, normalize_value, valid_numeric_evidence
    signature = unit_signature(unit)
    if signature is None:
        return False
    measurement = complete_measurement(raw)
    actual = unit_signature(measurement[1]) if measurement else None
    if actual is not None:
        if signature != actual and not (signature == ('db', '') and actual == ('db(A)', '')):
            return False
        return valid_numeric_evidence(normalize_value(raw, pdef))
    if pdef.dimensionless and signature[0] == signature[1]:
        return True
    # 裸数字不能继承不同测试基准或加权方式，却仍按配置默认单位存成标量。
    return (signature == unit_signature(pdef.normalized_unit)
            and valid_numeric_evidence(normalize_value('1 ' + unit, pdef)))


def _explicit_unit_matches(section, model, label, value, orientation, category, key):
    """Do not silently replace a separate source unit with the schema default."""
    from ..config.schemas import ValueType
    pdef = category.get_parameter(key)
    if pdef.value_type not in {ValueType.NUMBER, ValueType.INTEGER}:
        return True
    units = _label_units(label.text)
    anchors = [cell for cell in section.cells if cell.text.strip() in {"单位", "Unit", "unit", "UNIT"}]
    for anchor in anchors:
        if section.geometry:
            if orientation == "model_in_col" and _same_visual_row(anchor, model):
                units.extend(cell.text.strip() for cell in section.cells if _plain(cell)
                             and _same_visual_row(cell, value) and _column_contains(anchor, cell))
        elif ((orientation == "model_in_col" and anchor.row == model.row)
                or (orientation == "model_in_row" and anchor.row == label.row)):
            units.extend(cell.text.strip() for cell in section.cells
                         if cell.row == value.row and cell.col == anchor.col and _plain(cell))
        elif orientation == "model_in_row" and label.row < anchor.row < value.row:
            units.extend(cell.text.strip() for cell in section.cells
                         if cell.row == anchor.row and cell.col == value.col and _plain(cell))
    for unit in units:
        if not _unit_matches_value(unit, value.text.strip(), pdef):
            return False
    return True


def validate_record_units(section: TableSection, record: ParamRecord, category) -> bool:
    """Check explicit source units for existing rule records as well as cloud.

    Coordinates must point to this table's complete original value cell. This
    is a unit/origin check, not a replacement for product ownership validation.
    Partially split multi-value cells are conservatively left text-only.
    """
    from ..config.schemas import ValueType
    from ..extract.params import _dedupe_value
    from ..normalize.values import normalize_value, complete_measurement, valid_numeric_evidence
    if section.ambiguous or record.category_id != category.id:
        return False
    if type(record.row) is not int or type(record.col) is not int:
        return False
    matched = [cell for cell in section.cells if cell.coordinate == (record.row, record.col)]
    if len(matched) != 1:
        return False
    value = matched[0]
    if record.value_raw.strip() not in {value.text.strip(), _dedupe_value(value.text.strip())}:
        return False
    pdef = category.get_parameter(record.param_key)
    if pdef is None:
        return False
    if pdef.value_type not in {ValueType.NUMBER, ValueType.INTEGER}:
        return True
    units = []
    unit_word = r"[A-Za-zμu%℃°/²㎡]+|英寸|吋|寸|瓦|伏|安|赫兹|升|公斤|千克|分贝|匹|平方米"
    measurement = complete_measurement(record.value_raw)
    if measurement:
        if not valid_numeric_evidence(normalize_value(record.value_raw, pdef)):
            return False
    else:
        units.extend(re.findall(r"[+-]?\d+(?:\.\d+)?\s*(" + unit_word + r")", value.text))
    units.extend(_label_units(record.param_raw))
    labels = [cell for cell in section.cells if _parameter_key(cell.text, category) == record.param_key]
    unit_anchors = [cell for cell in section.cells if cell.text.strip() in {"单位", "Unit", "unit", "UNIT"}]
    if section.geometry:
        model_cells = [cell for cell in section.cells if record.model_raw in _models_in_cell(cell.text, {record.model_raw})]
        for anchor in unit_anchors:
            if any(_same_visual_row(anchor, model) for model in model_cells):
                units.extend(cell.text.strip() for cell in section.cells if _plain(cell)
                             and _same_visual_row(cell, value) and _column_contains(anchor, cell))
    else:
        lookup = {cell.coordinate: cell for cell in section.cells}
        header_words = {"型号", "产品型号", "整机型号", "参数", "项目", "参数名称", "规格", "机型"}
        for anchor in unit_anchors:
            if anchor.row >= value.row:
                continue
            row = [cell for cell in section.cells if cell.row == anchor.row and cell != anchor]
            is_header = any(cell.text.strip() in header_words or _parameter_key(cell.text, category)
                            or record.model_raw in _models_in_cell(cell.text, {record.model_raw}) for cell in row)
            if is_header:
                unit = lookup.get((value.row, anchor.col))
                if unit is not None and _plain(unit):
                    units.append(unit.text.strip())
            elif any(label.col == value.col and label.row < anchor.row for label in labels):
                unit = lookup.get((anchor.row, value.col))
                if unit is not None and _plain(unit):
                    units.append(unit.text.strip())
    for unit in units:
        if not _unit_matches_value(unit, record.value_raw, pdef):
            return False
    return True


def verify_table_candidate(section: TableSection, row: dict, category,
                           verified_models: Iterable) -> ParamRecord | None:
    """Return a proven three-cell relation, or abstain without altering text."""
    if not isinstance(row, dict) or section.ambiguous:
        return None
    if not all(isinstance(row.get(key), str) and row[key].strip()
               for key in ("table_id", "model_raw", "parameter_key", "orientation")):
        return None
    if row.get("table_id") != section.table_id or row.get("category_id", category.id) != category.id:
        return None
    if "page" in row and (row["page"] != section.page
            or (section.page is not None and type(row["page"]) is not int)):
        return None
    if "block_order" in row and row["block_order"] != section.block_order:
        return None
    coordinates = [_coordinate(row.get(key)) for key in ("model_cell", "parameter_cell", "value_cell")]
    if None in coordinates or len(set(coordinates)) != 3:
        return None
    lookup = {cell.coordinate: cell for cell in section.cells}
    if len(lookup) != len(section.cells):
        return None
    if any(coordinate not in lookup for coordinate in coordinates):
        return None
    model, label, value = [lookup[coordinate] for coordinate in coordinates]
    if not all(_plain(cell) for cell in (model, label, value)):
        return None
    # Another merged cell covering any selected coordinate invalidates the
    # proof; blank merge continuations are never inherited from nearby cells.
    if not section.geometry:
        for cell in section.cells:
            if cell.row_span > 1 or cell.col_span > 1:
                if any(cell.row <= r < cell.row+cell.row_span and cell.col <= c < cell.col+cell.col_span
                       for r, c in coordinates):
                    return None
    models = list(verified_models.values() if isinstance(verified_models, Mapping) else verified_models)
    names = _names(models)
    model_raw = row.get("model_raw")
    if model_raw not in names or model_raw not in _models_in_cell(model.text, names):
        return None
    key = _parameter_key(label.text, category)
    if not key or key != row.get("parameter_key"):
        return None
    if row.get("parameter_name_raw", label.text.strip()) != label.text.strip() or row.get("value_raw", value.text.strip()) != value.text.strip():
        return None
    orientation = row.get("orientation")
    if section.geometry:
        if any(cell.bbox is None for cell in section.cells):
            return None
        binding = _geometry_binding(section, model, label, value, orientation, names, category)
    else:
        binding = _grid_binding(section, model, label, value, orientation, names, category)
    if not binding:
        return None
    if not _explicit_unit_matches(section, model, label, value, orientation, category, key):
        return None
    # Never call a grid serialization an original quotation. An empty excerpt
    # requires the caller to recover a real contiguous page/block quotation.
    excerpt = section.source_text if all(cell.text.strip() in section.source_text
                for cell in (model, label, value)) else ""
    ref = next((item for item in models if not isinstance(item, str) and item.raw == model_raw), None)
    if ref is None:
        from ..normalize.model import resolve
        ref = next((item for item in resolve(model_raw, default_category=category.id)
                    if item.raw == model_raw and item.category_id == category.id), None)
    if ref is None:
        return None
    return ParamRecord(model_raw=model_raw, model_normalized=ref.normalized,
        category_id=category.id, model_confidence=ref.confidence,
        param_key=key, param_raw=label.text.strip(), param_confidence=.8,
        value_raw=value.text.strip(), page=section.page or 0,
        table_source="upload_cloud_table", row=value.row, col=value.col,
        source_bbox=list(value.bbox) if value.bbox is not None else None,
        source_excerpt=excerpt, confidence=.8)
