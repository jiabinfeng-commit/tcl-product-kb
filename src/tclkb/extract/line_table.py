"""
行级表格重建（Line-level Table Reconstruction）—— 无线框转置规格表的解法。

解决什么问题
------------
`table.py` 的 L2（空白投影）按**文本块**分配格子，在洗衣机规格页上实测失败：

    洗衣机规格参数表（XQG100-P600HB 说明书 p24）：
      · 标签和值被 PyMuPDF 合并进同一文本块 → 块级分配把值丢进空行
      · L2 实测产出：42 行 × 2 列的垃圾网格，参数全部丢失

这一类页面的共同特征（实测于 8 份文字版洗衣机说明书）：
  · **无线框**：get_drawings() 什么都没有，L1 直接不可用
  · **转置**：型号在列头（`参数/型号 | XQG100-P600HB | XQG100-P300BD`），参数名在行头
  · **多行标签**：`洗涤/脱水` + `容量` 是两行，值 `10.0/10.0kg` 垂直居中跨这两行
  · **块不可信**：同列多个值被并成一块、标签与值左右相邻也被并成一块

算法（行级 + y 距离归属）
------------------------
    ① 取每个**行**（get_text("dict") 的 line，自带 bbox）—— 行是最细的可靠单位
    ② 列边界：行的 x0 按异常间隔切（相邻 x0 差 > min_gap → 新列）
    ③ 行边界：行的 y 中心聚类（差 > y_tol → 新行）
    ④ 落格：每个行按 (row, col) 进网格
    ⑤ **纯标签行按 y 距离归属到最近的值行**（多行标签的关键：
       `容量` 离 `10.0/10.0kg` 比离下一个值 `6kg` 更近 → 归到洗涤/脱水）
    ⑥ 表头行 = 前 5 行里含型号格的行（供 params.py 的 model_in_col 路径用）

为什么不动 table.py 的 L2
------------------------
L2 服务的是「列对齐无线表格」（冰箱 7 列规格表等，实测覆盖 14% 文档），
它的块级分配在那些页面上是 work 的。本模块是**新增路径**，只在 L1/L2 之后
追加尝试，不影响已交付的判定（回归用例 step3_check_table.py 不动）。

⚠️ 已知边界（实测记录，不硬凑）：
  · 扫描版必然失败（行 bbox 来自 OCR 噪声）—— 见 docs/03 §6.3
  · 行内子标签值（`电源：220V~/50Hz`）会成为无标签的孤立行 → 被 params.py
    的「恰好 2 个非空格」判据跳过，不产生错记录（宁可漏，不猜）
"""

from __future__ import annotations

from .table import Cell, Table

# 列分界：行的 x0 相差超过这个值 → 新列
MIN_COL_GAP = 14.0
# 行分界：行的 y 中心相差超过这个值 → 新行
Y_TOL = 5.0


def _page_lines(page) -> list[tuple[str, float, float]]:
    """取页内全部文本行：[(文本, x0, y中心)]。

    为什么用 dict 的 line 而不是 blocks：blocks 会把「左右相邻的标签+值」
    合并成一块（洗衣机规格页实测），line 是 PDF 绘制的最小文本单位，
    每个 line 自带 bbox —— 几何归属的最小可靠单位。
    """
    out: list[tuple[str, float, float]] = []
    try:
        d = page.get_text("rawdict")
    except Exception:  # noqa: BLE001
        return out
    for b in d.get("blocks", []):
        if b.get("type") != 0:          # 0 = 文本块；1 = 图片块
            continue
        for ln in b.get("lines", []):
            # One PDF line/span may contain several physically separate table
            # columns. Preserve the actual character positions and split only
            # at explicit repeated spacing/tabs or a visible geometric gap.
            # Ordinary one-space prose and labels remain a single segment.
            chars = [ch for span in ln.get("spans", []) for ch in span.get("chars", [])]
            segment, spaces = [], []

            def emit():
                if not segment:
                    return
                txt = "".join(ch["c"] for ch in segment).strip()
                visible = [ch for ch in segment if not ch["c"].isspace()]
                if txt and visible:
                    x0 = min(ch["bbox"][0] for ch in visible)
                    y0 = min(ch["bbox"][1] for ch in visible)
                    y1 = max(ch["bbox"][3] for ch in visible)
                    out.append((txt, x0, (y0 + y1) / 2))
                segment.clear()

            for ch in chars:
                if ch["c"].isspace():
                    spaces.append(ch)
                    continue
                gap = 0
                if segment:
                    previous = segment[-1]["bbox"]
                    gap = ch["bbox"][0] - previous[2]
                height = max(1, ch["bbox"][3] - ch["bbox"][1])
                separated = (len(spaces) >= 2 or any("\t" in s["c"] for s in spaces)
                             or gap > max(5.0, height * .8))
                if separated:
                    emit()
                elif spaces and segment:
                    segment.extend(spaces)
                spaces.clear()
                segment.append(ch)
            emit()
    return out


def _bounds_from_gaps(values: list[float], min_gap: float) -> list[float]:
    """按「异常间隔」切边界：相邻值差距 > min_gap → 这里是边界。"""
    if not values:
        return []
    xs = sorted(set(values))
    bounds = [xs[0]]
    for a, b in zip(xs, xs[1:]):
        if b - a > min_gap:
            bounds.append(b)
    return bounds


def _row_centers(ys: list[float], tol: float) -> list[float]:
    """y 中心聚类：tol 内的算同一行。"""
    if not ys:
        return []
    vs = sorted(ys)
    groups = [[vs[0]]]
    for v in vs[1:]:
        if v - groups[-1][-1] <= tol:
            groups[-1].append(v)
        else:
            groups.append([v])
    return [sum(g) / len(g) for g in groups]


def _detect_model_header_rows(grid: list[dict[int, str]], n_cols: int,
                              category_id: str, source_section: str = "",
                              scan_rows: int = 5) -> list[int]:
    """前 scan_rows 行里，哪些行含型号格（供 params.py 的 model_in_col 用）。

    延迟 import params：params → table，本模块 → params（函数内），无环。
    """
    from .params import _looks_like_model_cell, split_models

    header_rows: list[int] = []
    for ri in range(min(scan_rows, len(grid))):
        for c in range(1, n_cols):
            cell = grid[ri].get(c, "")
            if not cell:
                continue
            refs = split_models(cell, category_id, source_section)
            if _looks_like_model_cell(cell, refs):
                header_rows.append(ri)
                break
    return header_rows


def extract_line_tables(page, page_no: int, category_id: str = "",
                        source_section: str = "",
                        min_col_gap: float = MIN_COL_GAP,
                        y_tol: float = Y_TOL) -> list[Table]:
    """从一页里用行级投影重建表格。返回 Table 列表（可能为空）。

    Args:
        page:           PyMuPDF page 对象
        page_no:        页码（1-based，溯源）
        category_id:    品类 id（用于表头行检测；空则跳过表头检测）
        source_section: 来源分区（型号消歧用）
    """
    lines = _page_lines(page)
    if len(lines) < 4:
        return []

    # ---------- ② 列边界（x0 的异常间隔） ----------
    col_bounds = _bounds_from_gaps([x0 for _, x0, _ in lines], min_col_gap)
    if len(col_bounds) < 2:
        return []

    def col_of(x0: float) -> int:
        c = 0
        for i, bd in enumerate(col_bounds):
            if x0 >= bd - 6:          # 6pt 容差：行首可能有缩进/符号
                c = i
        return c

    # ---------- ③ 行边界（y 中心的聚类） ----------
    centers = _row_centers([yc for _, _, yc in lines], y_tol)
    if len(centers) < 2:
        return []

    def row_of(yc: float) -> int:
        r = 0
        for i, ry in enumerate(centers):
            if yc >= ry - y_tol:
                r = i
        return r

    # ---------- ④ 落格 ----------
    grid: list[dict[int, str]] = [{} for _ in centers]
    row_y: list[float] = [0.0] * len(centers)
    seen_y = [False] * len(centers)
    for txt, x0, yc in lines:
        r, c = row_of(yc), col_of(x0)
        grid[r][c] = (grid[r].get(c, "") + " " + txt).strip()
        if not seen_y[r]:
            row_y[r] = yc
            seen_y[r] = True

    # ---------- ⑤ 纯标签行按 y 距离归属到最近的值行 ----------
    # 「值行」= 有任意 col>0 内容；「纯标签行」= 只有 col 0 有内容。
    # 原地改 grid[nearest]（merged 持有同一 dict 引用，前后到访都能看到）。
    value_rows = [r for r in range(len(grid)) if any(c > 0 for c in grid[r])]
    if not value_rows:
        return []

    merged: list[dict[int, str]] = []
    for r in range(len(grid)):
        cells = grid[r]
        if not any(cells.values()):
            continue
        if any(c > 0 for c in cells):
            merged.append(cells)                      # 值行：原样保留
            continue
        label = cells.get(0, "")
        if not label:
            continue
        nearest = min(value_rows, key=lambda v: abs(row_y[v] - row_y[r]))
        grid[nearest][0] = (grid[nearest].get(0, "") + " " + label).strip()

    if len(merged) < 2:
        return []

    # ---------- ⑥ 列压缩 + 组装 Table ----------
    used_cols = sorted({c for m in merged for c in m})
    if len(used_cols) < 2:
        return []                      # 只有一列 = 不是表格
    col_remap = {old: new for new, old in enumerate(used_cols)}
    n_cols = len(used_cols)

    cells: list[Cell] = []
    for ri, m in enumerate(merged):
        for old_c, txt in m.items():
            if not txt:
                continue
            x0 = col_bounds[old_c] if old_c < len(col_bounds) else 0.0
            x1 = (col_bounds[old_c + 1] if old_c + 1 < len(col_bounds)
                  else x0 + 1.0)
            cells.append(Cell(
                row=ri, col=col_remap[old_c],
                x0=x0, y0=row_y[ri] - 1, x1=x1, y1=row_y[ri] + 1,
                text=txt,
            ))

    remapped = [{col_remap[c]: t for c, t in m.items()} for m in merged]
    header_rows = (_detect_model_header_rows(
        remapped, n_cols, category_id, source_section) if category_id else [])

    return [Table(
        page=page_no, n_rows=len(merged), n_cols=n_cols,
        col_bounds=[col_bounds[c] for c in used_cols],
        row_bounds=centers,
        cells=cells, header_rows=header_rows, header_cols=[],
        orientation="unknown", source="line_projection",
    )]
