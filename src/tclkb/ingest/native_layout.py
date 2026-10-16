"""Lossless native PDF fragments for page-anchored cloud candidates.

This is an evidence adapter, not a table/parameter ownership extractor. Each
fragment keeps its real character union bbox. Row/column numbers are only unique
addresses: columns are the left-to-right ordinal *within that visual row*, not
inferred global columns. In particular, a title or footer cannot move a body
column boundary. Consumers must prove ownership from bboxes, never these IDs.

No OCR, network, filesystem access, configured aliases, model names or page-number
rules are used. Native vertical text retains its original direction/order and is
not rotated or silently assigned to a horizontal table.
"""
from __future__ import annotations

import math
from statistics import median

from ..extract.table import Cell, Table


def _bbox(chars):
    boxes = [char.get("bbox") for char in chars if str(char.get("c", "")).strip()]
    boxes = [box for box in boxes if box and len(box) == 4
             and all(math.isfinite(float(value)) for value in box)
             and box[2] > box[0] and box[3] > box[1]]
    if not boxes:
        return None
    return (min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes))


def _fragments(page):
    fragments = []
    raw = page.get_text("rawdict")
    for block in raw.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            direction = line.get("dir", (1., 0.))
            horizontal = abs(direction[1]) < .1 and direction[0] > 0
            segment, spaces = [], []

            def emit():
                box = _bbox(segment)
                text = "".join(str(char.get("c", "")) for char in segment).strip()
                if text and box:
                    fragments.append((text, box))
                segment.clear()

            for span in line.get("spans", []):
                chars = span.get("chars", [])
                # rawdict always has chars in supported PyMuPDF versions. Keep
                # evidence rather than invent character positions if unavailable.
                if not chars and span.get("text") and span.get("bbox"):
                    emit()
                    spaces.clear()
                    chars = [{"c": span["text"], "bbox": span["bbox"]}]
                for char in chars:
                    text = str(char.get("c", ""))
                    if text.isspace():
                        spaces.append(char)
                        continue
                    box = char.get("bbox")
                    if not box or len(box) != 4:
                        emit()
                        spaces.clear()
                        continue
                    gap = box[0] - segment[-1]["bbox"][2] if segment else 0.
                    height = max(1., box[3] - box[1])
                    separated = horizontal and (len(spaces) >= 2
                        or any("\t" in str(s.get("c", "")) for s in spaces)
                        or gap > max(5., height * .8))
                    if separated:
                        emit()
                    elif spaces and segment:
                        segment.extend(spaces)
                    spaces.clear()
                    segment.append(char)
            emit()
    return fragments


def native_page_table(page, page_no: int) -> Table:
    """Return the complete page as uniquely addressed native fragments.

    ``page_no`` is the caller's 1-based source page. Decimal values and original
    model spelling are preserved; this never consumes list-cleaned UIF blocks.
    No text is filtered for looking like a title/footer or missing an alias.
    Empty/image-only pages produce an empty Table and need a separate OCR path.
    """
    fragments = _fragments(page)
    if not fragments:
        return Table(page=page_no, n_rows=0, n_cols=0, col_bounds=[],
                     row_bounds=[], source="native_fragments")
    heights = [box[3]-box[1] for _, box in fragments]
    tolerance = max(.5, min(3., median(heights) * .25))
    rows = []
    # Non-chaining grouping: a dense paragraph cannot bridge unrelated rows.
    for text, box in sorted(fragments, key=lambda item: ((item[1][1]+item[1][3])/2,
                                                      item[1][0], item[1][2])):
        cy = (box[1] + box[3]) / 2
        if not rows or abs(cy - rows[-1][0]) > tolerance:
            rows.append((cy, [(text, box)]))
        else:
            rows[-1][1].append((text, box))
    cells = []
    for row, (_cy, items) in enumerate(rows):
        for col, (text, box) in enumerate(sorted(items, key=lambda item: item[1][0])):
            cells.append(Cell(row, col, *map(float, box), text=text))
    centers = [row[0] for row in rows]
    row_bounds = [min(box[1] for _, box in fragments)]
    row_bounds += [(left+right)/2 for left, right in zip(centers, centers[1:])]
    row_bounds += [max(box[3] for _, box in fragments)]
    return Table(page=page_no, n_rows=len(rows),
                 n_cols=max(len(row[1]) for row in rows),
                 col_bounds=[], row_bounds=row_bounds, cells=cells,
                 source="native_fragments")


def native_grid_tables(page, page_no: int) -> list[Table]:
    """Keep the PDF's detected physical grid cells, without semantic inference.

    A shared physical cell may literally contain multiple model names. Retaining
    that cell's full original text and actual bbox is evidence of the shared
    location; no blank header/model is forward-filled. This evidence must remain
    a different table/section from ``native_page_table``'s individual fragments.
    Fragment evidence remains necessary when a physical cell contains several
    independent parameter labels: a grid alone cannot decide which label owns a
    value. Cell row/col spans reflect the detected physical boundaries only.
    """
    if not callable(getattr(page, "find_tables", None)):
        return []
    # Detection operates on arbitrary third-party drawing paths. A malformed
    # page must not fail an upload: callers can still use native_page_table().
    try:
        detected_tables = list(page.find_tables().tables)
    except Exception:  # noqa: BLE001 -- optional evidence path, not ingestion
        return []
    result = []
    for detected in detected_tables:
        try:
            boxes = []
            seen = set()
            for value in detected.cells:
                if value is None:
                    continue
                box = tuple(map(float, value))
                if (len(box) != 4 or not all(math.isfinite(n) for n in box)
                        or box[2] <= box[0] or box[3] <= box[1]):
                    raise ValueError("Invalid native grid rectangle")
                rect = page.rect
                if (box[0] < rect.x0-1 or box[1] < rect.y0-1
                        or box[2] > rect.x1+1 or box[3] > rect.y1+1):
                    raise ValueError("Native grid rectangle outside page")
                if box not in seen:
                    boxes.append(box)
                    seen.add(box)
            if not boxes:
                continue

            # Finder's row/col ordinals use cell *starts*, whereas a cell's
            # right/bottom edge can have no matching start (gaps/ragged tables).
            # Never mix those ordinals with spans counted from all edges. Build
            # one canonical physical grid, including gaps, and derive every
            # address, span and dimension from that SAME coordinate system.
            x_edges = sorted({edge for box in boxes for edge in (box[0], box[2])})
            y_edges = sorted({edge for box in boxes for edge in (box[1], box[3])})
            x_ids = {edge: i for i, edge in enumerate(x_edges)}
            y_ids = {edge: i for i, edge in enumerate(y_edges)}
            cells, addresses = [], set()
            for box in sorted(boxes, key=lambda b: (b[1], b[0], b[3], b[2])):
                row, col = y_ids[box[1]], x_ids[box[0]]
                if (row, col) in addresses:
                    # Two different real rectangles claiming one top-left are
                    # ambiguous, not independently addressable source cells.
                    raise ValueError("Overlapping native grid cell addresses")
                addresses.add((row, col))
                text = page.get_textbox(box).strip()
                cells.append(Cell(row, col, *box, text=text,
                                  row_span=y_ids[box[3]]-row,
                                  col_span=x_ids[box[2]]-col))
            result.append(Table(page=page_no, n_rows=len(y_edges)-1,
                                n_cols=len(x_edges)-1, col_bounds=x_edges,
                                row_bounds=y_edges, cells=cells, source="native_grid"))
        except Exception:  # noqa: BLE001 -- reject this grid, keep other evidence
            # Inconsistent detector geometry / text clipping errors invalidate
            # this grid only. Native fragments and other valid grids survive.
            continue
    return result
