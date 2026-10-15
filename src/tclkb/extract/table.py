"""
表格网格重建（Table Grid Reconstruction）。

这一步解决什么问题
----------------
说明书里的规格表，抽文本出来是一团糊：

    "16≤I＜25 ⏎ 10≤I＜16 ⏎ I＜10"      ← 同一列的多个值被合并进一个文本块
    "空调器最 ⏎ 大运行电流I(A)"        ← 一个格里的文字被换行切开

**文本顺序 ≠ 表格结构。** 要知道"哪个值属于哪一行哪一列"，
只能回到**版面几何**上算。

为什么靠框线，不靠文本块位置
--------------------------
实测（空调说明书 p14）：

    表头三个文本块：x=85-134  x=149-225  x=189-231
                                        ↑ 和第 2 块重叠了！

**块的位置是不可靠的**（PyMuPDF 的 blocks 是按"连续文本区域"合并的，
不按逻辑单元格）。但框线是准的：

    x=142  x=186   ← 两条垂直线 = 列边界
    y=170  y=180  y=189  y=199   ← 四条水平线 = 行边界

所以：**先用框线建网格，再把文本按坐标塞进格子。**

三层判据（由强到弱）
------------------
  L1 有线框      两条以上垂直线 + 两条以上水平线 → 直接建网格
  L2 无线框      靠文本行的 x 分布投影出列边界（空白投影法）
  L3 都失败      返回空，不硬凑

⚠️ 扫描版 PDF 在这一层必然失败 —— 框线是图片像素不是矢量。
   那类文档需要在 OCR 阶段就保留版面（见 docs/03 §6.3）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# 聚类容差：框线常有 0.5~2pt 的舍入误差
TOL = 3.0
# 少于这个长度的线不算表格框线（可能是下划线、页眉线）
MIN_LINE_LEN = 25.0
# 一条有效的表格至少要有这么多行/列
MIN_ROWS = 2
MIN_COLS = 2


@dataclass(slots=True)
class Cell:
    row: int
    col: int
    x0: float
    y0: float
    x1: float
    y1: float
    text: str = ""
    # 跨行/跨列数（合并单元格）。1 表示普通格子。
    row_span: int = 1
    col_span: int = 1

    @property
    def cx(self) -> float:
        return (self.x0 + self.x1) / 2

    @property
    def cy(self) -> float:
        return (self.y0 + self.y1) / 2


@dataclass(slots=True)
class Table:
    """一张重建出来的表格。"""

    page: int
    n_rows: int
    n_cols: int
    col_bounds: list[float]
    row_bounds: list[float]
    cells: list[Cell] = field(default_factory=list)
    header_rows: list[int] = field(default_factory=list)
    header_cols: list[int] = field(default_factory=list)
    orientation: str = "unknown"     # model_in_row | model_in_col | unknown
    source: str = "grid"             # grid（有线框）| projection（空白投影）

    def grid(self) -> list[list[str]]:
        """转成二维文本数组，便于人看 / 调试。"""
        g = [["" for _ in range(self.n_cols)] for _ in range(self.n_rows)]
        for c in self.cells:
            if 0 <= c.row < self.n_rows and 0 <= c.col < self.n_cols:
                g[c.row][c.col] = c.text
        return g

    def to_dict(self) -> dict:
        return {
            "page": self.page,
            "n_rows": self.n_rows,
            "n_cols": self.n_cols,
            "source": self.source,
            "orientation": self.orientation,
            "header_rows": self.header_rows,
            "header_cols": self.header_cols,
            "grid": self.grid(),
        }

    def render(self, max_col_w: int = 18) -> str:
        """打印成人看的表格（调试用）。"""
        g = self.grid()
        if not g:
            return "(空表)"
        widths = [min(max_col_w, max(len(r[i]) for r in g)) for i in range(self.n_cols)]
        out = []
        for ri, row in enumerate(g):
            mark = "H" if ri in self.header_rows else " "
            cells = " | ".join((row[i][: widths[i]]).ljust(widths[i])
                               for i in range(self.n_cols))
            out.append(f" {mark} {cells}")
        return "\n".join(out)


# ============================================================
# 工具
# ============================================================

def _cluster(values: list[float], tol: float = TOL) -> list[float]:
    """把接近的坐标合成一个（聚类）。

    为什么要聚类：PDF 里同一条表格线可能被拆成多段绘制，
    x 坐标会有 0~2pt 的偏差。不聚类的话会把一条线当成好几条。
    """
    if not values:
        return []
    vs = sorted(values)
    groups: list[list[float]] = [[vs[0]]]
    for v in vs[1:]:
        if v - groups[-1][-1] <= tol:
            groups[-1].append(v)
        else:
            groups.append([v])
    return [sum(g) / len(g) for g in groups]


def _lines_from_drawings(page) -> tuple[list[float], list[float]]:
    """从矢量图形里提取表格框线。

    返回 (垂直线 x 坐标列表, 水平线 y 坐标列表)。

    ⚠️ 必须过滤页面外的图形：实测某页出现 **1505pt 的空档**（超过页宽本身），
       说明 get_drawings() 返回了裁切到页面外的图形对象。
       不滤掉的话，会凭空造出巨大的假列。
    """
    vx: list[float] = []
    hy: list[float] = []
    try:
        drawings = page.get_drawings()
    except Exception:  # noqa: BLE001
        return [], []

    pw, ph = page.rect.width, page.rect.height
    for d in drawings:
        r = d.get("rect")
        if r is None:
            continue
        # 页面外 / 明显越界的丢弃（留 1pt 容差）
        if r.x1 < -1 or r.y1 < -1 or r.x0 > pw + 1 or r.y0 > ph + 1:
            continue
        if r.width > pw * 1.05 or r.height > ph * 1.05:
            continue
        w, h = r.width, r.height
        # 很窄很高 → 垂直线
        if w <= 2.0 and h >= MIN_LINE_LEN:
            vx.append((r.x0 + r.x1) / 2)
        # 很扁很宽 → 水平线
        elif h <= 2.0 and w >= MIN_LINE_LEN:
            hy.append((r.y0 + r.y1) / 2)
        # 矩形本身也可能是单元格框：把四条边都算进去
        elif w >= MIN_LINE_LEN and h >= MIN_LINE_LEN and w * h < 200000:
            # 只在不大的情况下当单元格（大矩形是版面装饰）
            hy.extend([r.y0, r.y1])
            vx.extend([r.x0, r.x1])
    return vx, hy


def _projection_bounds(page, min_gap: float = 12.0) -> list[float]:
    """无线框表格：靠文本块的 x 分布「投影」出列边界。

    原理：表格的列虽然没画线，但每列的文本都从相同的位置开始。
    把所有文本块的 x0 收集起来，间隔大的地方就是列分界。
    """
    xs: list[float] = []
    try:
        for b in page.get_text("blocks"):
            if len(b) >= 5 and str(b[4]).strip():
                xs.append(round(b[0]))
    except Exception:  # noqa: BLE001
        return []
    if not xs:
        return []
    xs = sorted(set(xs))
    bounds = [xs[0]]
    for a, b in zip(xs, xs[1:]):
        if b - a > min_gap:
            bounds.append(b)
    return bounds


# ============================================================
# 主流程
# ============================================================

def _fill_cells(page, col_bounds: list[float], row_bounds: list[float],
                page_no: int) -> list[Cell]:
    """把文本塞进网格。

    ⚠️ 关键点：**一个文本块可能横跨多个单元格**。
       实测案例：`"16≤I＜25 ⏎ 10≤I＜16 ⏎ I＜10"` —— 三个值在同一列的不同行，
       被 PyMuPDF 合并成一个块（因为它按"连续文本区域"合并）。

       处理方式：用**行边界**把它切开，每段落到对应的行。
       这是"块不可靠、必须回到几何"的第二个证据。
    """
    cells: list[Cell] = []
    n_cols = len(col_bounds) - 1
    n_rows = len(row_bounds) - 1

    for ri in range(n_rows):
        for ci in range(n_cols):
            cells.append(Cell(
                row=ri, col=ci,
                x0=col_bounds[ci], y0=row_bounds[ri],
                x1=col_bounds[ci + 1], y1=row_bounds[ri + 1],
            ))

    def cell_at(x: float, y: float) -> Cell | None:
        for c in cells:
            if c.x0 - TOL <= x <= c.x1 + TOL and c.y0 - TOL <= y <= c.y1 + TOL:
                return c
        return None

    # ⚠️ 用 get_text("dict") 拿**行级**坐标，不用 get_text("blocks")。
    #
    # 为什么必须换（实测踩的坑）：
    #   某格内容是 `R32制冷剂 ⏎ 房间面积应大于15平方米`，它的块级 bbox 是
    #   x=47-326（跨了全部 3 列），但这两行**实际分属不同列**：
    #       R32制冷剂          → 第 1 列（x≈45-90）
    #       房间面积应大于15平方米 → 第 3 列（x≈225-326）
    #   用块级中心点 (x=186) 归属的话，两行都会被塞进第 2 列，
    #   和第 2 列真正的内容 `2匹空调器` 挤在一起 → 数据错位。
    #
    #   行级 bbox 才能正确判定归属。
    try:
        raw = page.get_text("dict")
    except Exception:  # noqa: BLE001
        return cells

    for blk in raw.get("blocks", []):
        if blk.get("type") != 0:          # 0 = 文本块；1 = 图片块
            continue
        for line in blk.get("lines", []):
            lx0, ly0, lx1, ly1 = line.get("bbox", (0, 0, 0, 0))
            text = "".join(sp.get("text", "") for sp in line.get("spans", []))
            text = text.strip()
            if not text:
                continue
            c = cell_at((lx0 + lx1) / 2, (ly0 + ly1) / 2)
            if c is not None:
                c.text = (c.text + " " + text).strip() if c.text else text

    return cells


def _find_table_regions(page) -> list[tuple[list[float], list[float]]]:
    """圈定页面上的**表格区域**，返回 [(列边界, 行边界), ...]。

    ⚠️ 为什么必须做这一步（实测踩的最大的坑）：
       初版把**整个页面**的框线聚成一张表，结果：
         · 页眉分隔线（y=50/y=139）被当表格行线
         · 警告框（323×201 的大矩形）的边被当表格框线
         · 正文段落、图标全被塞进格子
       → 建出 7×7 的网格，抽出的"制冷剂种类 = 空调器制冷量 房间面积要求"
         这种**把表头文字当值**的错误记录。

    判据：**同一张表的竖线，纵向跨度必然一致**。
        实测那页：真正的表格竖线是 x=23/115/199/346，**全部从 y=156 到 y=205**（高 49）。
        而页眉线旁边没有竖线伴随，警告框的边跨度是 201pt（不是 49）。
        所以按 (y0, y1) 聚类，一组就是一���表格。
    """
    pw, ph = page.rect.width, page.rect.height
    vlines: list[tuple[float, float, float]] = []   # (x, y0, y1)
    try:
        drawings = page.get_drawings()
    except Exception:  # noqa: BLE001
        return []

    for d in drawings:
        r = d.get("rect")
        if r is None:
            continue
        if r.x1 < -1 or r.y1 < -1 or r.x0 > pw + 1 or r.y0 > ph + 1:
            continue
        if r.width <= 2.0 and r.height >= MIN_LINE_LEN:
            vlines.append(((r.x0 + r.x1) / 2, r.y0, r.y1))

    if len(vlines) < 2:
        return []

    # 按「y 范围重叠度」分组，不是按精确 (y0, y1) 匹配。
    #
    # ⚠️ 为什么不能用精确匹配（实测踩的坑）：
    #   线径表那页的竖线有两种 y 范围：
    #       x=142 / 186   y=140-209
    #       x=81  / 234   y=129-209      ← y0 差 11pt
    #   按精确 (y0,y1) 分到两组，每组只有 2 条线 → 凑不出 3 条列边界
    #   → **整张表被丢掉**（抽出 0 张）。
    #
    #   但它们是**同一张表**的框线，y 范围重叠 69/80 = 86%。
    #   所以判据是**重叠度**，不是相等。
    groups: list[list[tuple[float, float, float]]] = []
    for v in sorted(vlines, key=lambda t: -(t[2] - t[1])):   # 长的先入组
        x, y0, y1 = v
        span = max(1e-6, y1 - y0)
        for g in groups:
            gy0 = min(a for _, a, _ in g)
            gy1 = max(b for _, _, b in g)
            gspan = max(1e-6, gy1 - gy0)
            overlap = min(gy1, y1) - max(gy0, y0)
            if overlap > 0.5 * min(gspan, span):
                g.append(v)
                break
        else:
            groups.append([v])

    # 收集所有横线（后面按 y 范围过滤）
    all_h: list[tuple[float, float, float]] = []
    for d in drawings:
        r = d.get("rect")
        if r is None:
            continue
        if r.height <= 2.0 and r.width >= MIN_LINE_LEN:
            all_h.append(((r.y0 + r.y1) / 2, r.x0, r.x1))

    regions: list[tuple[list[float], list[float]]] = []
    for g in groups:
        if len(g) < 2:
            continue
        xs = sorted({round(x, 1) for x, _, _ in g})
        y0 = min(a for _, a, _ in g) - TOL
        y1 = max(b for _, _, b in g) + TOL
        # 只取**落在该 y 范围内**的横线 —— 这一句就挡掉了页眉线
        hys = [y for y, _, _ in all_h if y0 <= y <= y1]
        if not hys:
            continue
        col_b = _cluster(xs)
        row_b = _cluster(hys)
        if len(col_b) >= 3 and len(row_b) >= 3:
            regions.append((col_b, row_b))
    return regions


def _split_col_groups(bounds: list[float], gap_factor: float = 1.8,
                      min_gap: float = 110.0) -> list[list[float]]:
    """按「异常宽的空白带」把列边界切成多组 —— 每组是一张独立的表。

    ⚠️ 为什么需要（实测量化）：
       扫了 2,245 个含表格的页，**29% 存在"并排双表"** —— 不是边缘情况。

       实测案例（除湿机规格表）：
           型号 |  | DEC14 DEC18 DEC21E |  | 型号 |  | DE25/DF | DE35/DF
       左边是 DEC 系列表，右边是 DE 系列表，并排放在一页上。
       不切分的话，算法会把它当成一张 8 列的表，
       结果**左表的行和右表的行被错误地拼在同一行里**。

    判据：列宽中位数的 1.8 倍（且至少 110pt）以上的空档 = 表与表之间的间隔。
        用"相对中位数"而不是绝对值，是为了适应不同版面密度。
    """
    if len(bounds) < 3:
        return [bounds]
    widths = [b - a for a, b in zip(bounds, bounds[1:])]
    med = sorted(widths)[len(widths) // 2]
    thr = max(min_gap, med * gap_factor)

    groups: list[list[float]] = []
    cur = [bounds[0]]
    for i, w in enumerate(widths):
        if w > thr and len(cur) >= 2:
            # 在这里断开：cur 到此为止，下一组从右边那条线开始
            groups.append(cur)
            cur = [bounds[i + 1]]
        else:
            cur.append(bounds[i + 1])
    if len(cur) >= 2:
        groups.append(cur)
    return [g for g in groups if len(g) >= 2] or [bounds]


# 常见单位后缀（用于判断"字母是单位还是标识符"）
_UNIT_SUFFIX = {
    "V", "A", "W", "Hz", "HZ", "dB", "DB", "kg", "KG", "g", "mm", "cm", "m",
    "L", "Pa", "ms", "rpm", "nit", "px", "Hz", "kWh", "W·h", "mAh", "MPa",
}


def _looks_like_value(s: str) -> bool:
    """这个格子的内容像不像一个「量值」（数值 + 可选单位）？

    为什么要单独判这个：表头行由"描述性文本"组成（参数名 / 型号），
    数据行由量值组成。区分两者是表头检测的关键。

    返回 True 的例子：1.0 / 220V / 16≤I＜25 / 35-43dB(A) / R134a/100g / 10
    返回 False 的例子：空调器最大运行电流I(A) / DEC14 DEC18 DEC21E / 型号
    """
    t = s.strip()
    if not t or len(t) > 30:
        return False
    # 含中文 → 描述性文本，不是量值
    if any("\u4e00" <= ch <= "\u9fff" for ch in t):
        return False
    # 数字占比过低 → 不是量值
    digits = sum(ch.isdigit() for ch in t)
    if digits == 0 or digits / len(t) < 0.25:
        return False
    # 检查字母：连续 2 个以上字母**且不在单位表里** → 是标识符（如 DEC）
    for m in re.finditer(r"[A-Za-z]{2,}", t):
        if m.group(0) not in _UNIT_SUFFIX:
            return False
    return True


def _merge_empty_tracks(cells: list[Cell], col_bounds: list[float],
                        row_bounds: list[float]) -> tuple[list[Cell], list[float], list[float]]:
    """合并「整条都空」的列 / 行。

    ⚠️ 为什么需要（实测踩的坑）：
       除湿机规格表那页，框线聚类出 **13 个列边界 → 12 列**，
       中间一大半是空列，真实结构只有 4~5 列。
       原因是页面上混着装饰竖线、窄间距线（实测有 3.9pt 宽的"列"）。

       **与其去调"宽度阈值"（换一页就失效），不如用数据本身判定：**
       如果一整列在所有行里都没有文本，那这个列边界就是多余的。
       这个判据不依赖任何阈值，跨文档稳定。

    注意：只在**列全空**时合并。列里哪怕只有一个格子有字也不动 ——
         宁可留一个窄列，也不要误合掉有内容的列。
    """
    n_cols = len(col_bounds) - 1
    n_rows = len(row_bounds) - 1
    if n_cols < 2:
        return cells, col_bounds, row_bounds

    # 网格化
    grid: list[list[Cell | None]] = [[None] * n_cols for _ in range(n_rows)]
    for c in cells:
        if 0 <= c.row < n_rows and 0 <= c.col < n_cols:
            grid[c.row][c.col] = c

    def col_empty(ci: int) -> bool:
        return all((grid[r][ci] is None or not grid[r][ci].text.strip())
                   for r in range(n_rows))

    def row_empty(ri: int) -> bool:
        return all((grid[ri][c] is None or not grid[ri][c].text.strip())
                   for c in range(n_cols))

    # 交替合并，直到稳定（合并一次可能让相邻的也变得可合并）
    changed = True
    while changed and n_cols > 2:
        changed = False
        for ci in range(n_cols - 1, -1, -1):
            if col_empty(ci) and n_cols > 2:
                # 删掉这个列边界（ci 与其右侧合并）
                del col_bounds[ci + 1]
                n_cols -= 1
                grid = [[cell for j, cell in enumerate(row) if j != ci] for row in grid]
                for r in range(n_rows):
                    for j, c in enumerate(grid[r]):
                        if c is not None:
                            c.col = j
                changed = True
                break

    changed = True
    while changed and n_rows > 2:
        changed = False
        for ri in range(n_rows - 1, -1, -1):
            if row_empty(ri) and n_rows > 2:
                del row_bounds[ri + 1]
                n_rows -= 1
                grid.pop(ri)
                for r, row in enumerate(grid):
                    for c in row:
                        if c is not None:
                            c.row = r
                changed = True
                break

    out = [c for row in grid for c in row if c is not None]
    for c in out:
        c.x0, c.x1 = col_bounds[c.col], col_bounds[c.col + 1]
        c.y0, c.y1 = row_bounds[c.row], row_bounds[c.row + 1]
    return out, col_bounds, row_bounds


def _detect_title_rows(g: list[list[str]], n_cols: int) -> list[int]:
    """识别「表格标题行」—— 跨列合并的那种。

    ⚠️ 为什么必须单独处理（实测踩的坑）：
       那张线径对照表的第一行是 `空调器专用配电装置及电线`，
       **它跨了全部 3 列**（只有 1 个格子有文字，另外 2 格是空的）。
       初版把它当成普通行送进表头判据，判据要求"非空格子过半" → 判失败，
       结果整张表的表头行返回空。

       正确做法：先把标题行摘出来（非空格子 ≤ 1 且不止一列），
       再从它**之后**找真正的表头行。
    """
    titles: list[int] = []
    for ri, row in enumerate(g):
        nonempty = [v for v in row if v.strip()]
        if n_cols > 1 and len(nonempty) == 1:
            titles.append(ri)
    return titles


def _detect_header(cells: list[Cell], n_rows: int, n_cols: int) -> tuple[list[int], list[int]]:
    """判定表头行 / 表头列。

    判据（朴素但实测够用）：
      · 先摘掉跨列的标题行（见 _detect_title_rows）
      · 表头行：候选行里「非空格子数 > 一半」且「文本短、数字占比低」
      · 表头列：第一列同理

    为什么不用更复杂的启发式：真实数据里表头形态太多，复杂规则容易在某个品类翻车。
    宁可简单 + 可调。
    """
    g = [["" for _ in range(n_cols)] for _ in range(n_rows)]
    for c in cells:
        g[c.row][c.col] = c.text
    if not g:
        return [], []

    def looks_like_header(vals: list[str]) -> bool:
        """这一行（或一列）像不像表头？

        **判据：该行里「像量值」的格子不到一半 → 表头。**

        为什么用这个判据（两次踩坑后定下来的）：

        坑① 用"数字占比低"判 → 除湿机表头 `型号 | DEC14 DEC18 DEC21E` 失败。
            `DEC14` 含数字，占比 33% > 25%，但它明显是表头（列的是型号）。

        坑② 改用"不含单位符号"判 → 线径表表头
            `空调器最大运行电流I(A) | 电线横截面积(mm) | 插座或开关(A)` 失败。
            参数名**本身就带单位说明**，所以"含单位"不等于"是数据"。

        正确判据：**看这个格子是不是一个量值**（数值 + 可选的单位后缀）。
        量值   ：1.0 / 220V / 16≤I＜25 / 35-43dB(A) / R134a/100g
        非量值 ：空调器最大运行电流I(A) / DEC14 DEC18 DEC21E / 型号

        表头行由"描述性文本"组成（参数名 / 型号），数据行由量值组成。
        """
        nonempty = [v for v in vals if v.strip()]
        if len(nonempty) < max(2, len(vals) // 2):
            return False
        value_like = sum(1 for v in nonempty if _looks_like_value(v))
        return value_like / len(nonempty) < 0.5

    # 表头行：跳过标题行，在剩余行里找**第一个**像表头的（表头通常紧接标题）
    # ⚠️ 只从第 0 行找表头是不够的：实测有的表是
    #    「标题行（跨列）→ 表头行 → 数据行」，表头在 index 1；
    #    还有的中间还插了一行型号说明，表头到 index 2。
    #    所以扫描前几行，取第一个像表头的。
    title_rows = set(_detect_title_rows(g, n_cols))
    header_rows: list[int] = []
    for ri in range(min(n_rows, 4)):
        if ri in title_rows:
            continue
        if looks_like_header(g[ri]):
            header_rows.append(ri)
            break

    # 表头列：只在数据行里看（跳过标题/表头行，它们的内容不是列头）
    data_rows = [ri for ri in range(n_rows) if ri not in title_rows and ri not in header_rows]
    header_cols: list[int] = []
    if data_rows and n_cols:
        first_col = [g[ri][0] for ri in data_rows]
        # 第一列常是"参数名/型号"列：它本来就不该像表头（含数字），
        # 所以这里反过来——只有当第一列**整体**像文本标签时才认它是表头列
        if looks_like_header(first_col):
            header_cols.append(0)

    return header_rows, header_cols


def _detect_orientation(cells: list[Cell], n_rows: int, n_cols: int,
                        model_matcher=None) -> str:
    """判断型号在哪一维。

    表格有两种朝向：
        model_in_row  每行一个型号，列是参数名        ← 最常见
        model_in_col  每列一个型号，行是参数名

    判据：哪一维的文本能被型号正则命中更多。
    """
    if model_matcher is None:
        return "unknown"

    def hit_count(vals: list[str]) -> int:
        return sum(1 for v in vals if v and model_matcher(v))

    g = [["" for _ in range(n_cols)] for _ in range(n_rows)]
    for c in cells:
        g[c.row][c.col] = c.text

    first_col = [r[0] for r in g]
    first_row = g[0] if g else []
    col_hits = hit_count(first_col)
    row_hits = hit_count(first_row)

    if col_hits > row_hits:
        return "model_in_row"
    if row_hits > col_hits:
        return "model_in_col"
    return "unknown"


def extract_tables(page, page_no: int, model_matcher=None,
                   min_rows: int = MIN_ROWS, min_cols: int = MIN_COLS) -> list[Table]:
    """从一页里抽出所有表格。

    Args:
        page:          PyMuPDF page 对象
        page_no:       页码（1-based，用于溯源）
        model_matcher: `(str) -> bool`，判断一段文本像不像型号。
                       用于判定表格朝向。
    """
    tables: list[Table] = []

    # ---------- L1：有线框（按区域圈定，不是整页） ----------
    for col_bounds, row_bounds in _find_table_regions(page):
        # ★ 一页可能有并排的多张表（实测 29% 的页面如此）→ 再按空白带切分
        for group in _split_col_groups(col_bounds):
            if len(group) < min_cols + 1:
                continue
            cells = _fill_cells(page, group, row_bounds, page_no)
            # 合并整条都空的列/行（去除装饰线造成的假列）
            cells, g2, rb2 = _merge_empty_tracks(cells, list(group), list(row_bounds))
            if len(g2) < min_cols + 1 or len(rb2) < min_rows + 1:
                continue
            hr, hc = _detect_header(cells, len(rb2) - 1, len(g2) - 1)
            tables.append(Table(
                page=page_no, n_rows=len(rb2) - 1, n_cols=len(g2) - 1,
                col_bounds=g2, row_bounds=rb2, cells=cells,
                header_rows=hr, header_cols=hc,
                orientation=_detect_orientation(cells, len(rb2) - 1,
                                                len(g2) - 1, model_matcher),
                source="grid",
            ))

    # ---------- L2：无线框（空白投影） ----------
    if not tables:
        cb = _projection_bounds(page)
        if len(cb) >= min_cols + 1:
            # 行边界用文本块的 y 分布推
            ys: list[float] = []
            try:
                for b in page.get_text("blocks"):
                    if len(b) >= 5 and str(b[4]).strip():
                        ys.append(b[1])
                        ys.append(b[3])
            except Exception:  # noqa: BLE001
                pass
            rb = _cluster(sorted(set(ys)), tol=4.0)
            if len(rb) >= min_rows + 1:
                cells = _fill_cells(page, cb, rb, page_no)
                hr, hc = _detect_header(cells, len(rb) - 1, len(cb) - 1)
                tables.append(Table(
                    page=page_no, n_rows=len(rb) - 1, n_cols=len(cb) - 1,
                    col_bounds=cb, row_bounds=rb, cells=cells,
                    header_rows=hr, header_cols=hc,
                    orientation=_detect_orientation(cells, len(rb) - 1,
                                                    len(cb) - 1, model_matcher),
                    source="projection",
                ))

    return tables
