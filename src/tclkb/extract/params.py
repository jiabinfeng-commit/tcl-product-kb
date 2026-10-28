"""
表头关联（Table Header Association）—— 从表格里抽出参数四元组。

这一步解决什么问题
----------------
网格重建（table.py）给出了"每个格子里有什么字"，
但**还回答不了最核心的问题**：

    这个值，属于哪个型号的哪个参数？

    型号    | DEC14        | DEC18
    日除湿量 | 14升/天      | 18升/天      ← `14升/天` 是 DEC14 的日除湿量
    额定电压 | 220V         | 220V         ← `220V` 同时属于两个型号

**这就是"表头关联"。** 它是整个 Step 3 的价值所在 ——
网格重建只是中间产物，**能回答归属关系的数据才有用**。

两种朝向
-------
表格有两种摆法，必须都支持：

    A. model_in_col（列头是型号）        B. model_in_row（行头是型号）
       ┌──────┬───────┬───────┐          ┌───────┬────────┬────────┐
       │ 型号  │ DEC14 │ DEC18 │          │ 型号   │ 日除湿量 │ 额定电压 │
       ├──────┼───────┼───────┤          ├───────┼────────┼────────┤
       │ 日除湿量│14升/天│18升/天│          │ DEC14 │ 14升/天 │ 220V   │
       └──────┴───────┴───────┘          └───────┴────────┴────────┘

    判据：型号出现在**表头行**还是**第一列**。

三个必须处理的现实问题
--------------------
1. **一格多型号**：表头格里写着 `DEC14 DEC18 DEC21E`（三个型号挤一格）
2. **一格多值**：数据格里写着 `14升/天 18升/天 21升/天`（三个值挤一格）
3. **对齐不确定**：多值格与多型号格数量不等时怎么办

第 3 条的处理原则（跟前面一脉相承）：
**数量对不上就不猜，记录 warning 并跳过。**
猜错的参数值会静默地污染数据库，比缺一条更糟。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..config.schemas import CategoryDef, ParameterDef
from ..normalize.model import ModelRef, resolve as resolve_model
from ..normalize.values import normalize_value
from .table import Table

# 切分多值用的分隔符
SPLIT_RE = re.compile(r"[\s,，、;；|]+")
# 参数名清洗：去掉括号内的单位说明（"电流I(A)" → "电流I"）
PAREN_RE = re.compile(r"[（(][^）)]{0,12}[）)]")
# 参数名里无意义的字符
NOISE_RE = re.compile(r"[\s·．.、,，:：/／|｜\-—_]+")


@dataclass(slots=True)
class ParamRecord:
    """一条抽出来的参数值 —— 这是 Step 3 的最终产物。"""

    # 归属
    model_raw: str = ""
    model_normalized: str = ""
    series: str = ""
    size_hint: str = ""
    category_id: str = ""
    model_confidence: float = 0.0

    # 参数
    param_key: str = ""          # 匹配到 config 的 key；空 = 没匹配上
    param_raw: str = ""          # 表格里的原始参数名
    param_confidence: float = 0.0

    # 值
    value_raw: str = ""
    value_num: float | None = None
    value_text: str = ""
    unit: str = ""

    # 溯源
    page: int = 0
    table_source: str = ""       # grid | projection
    row: int = 0
    col: int = 0
    source_bbox: list[float] | None = None
    source_excerpt: str = ""

    confidence: float = 0.0
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        d = {
            "model_raw": self.model_raw,
            "model_normalized": self.model_normalized,
            "series": self.series,
            "category_id": self.category_id,
            "param_key": self.param_key,
            "param_raw": self.param_raw,
            "value_raw": self.value_raw,
            "page": self.page,
            "table_source": self.table_source,
            "cell": [self.row, self.col],
            "confidence": round(self.confidence, 3),
        }
        if self.value_num is not None:
            d["value_num"] = self.value_num
        if self.value_text:
            d["value_text"] = self.value_text
        if self.unit:
            d["unit"] = self.unit
        if self.warnings:
            d["warnings"] = self.warnings
        if self.source_bbox is not None:
            d["source_bbox"] = self.source_bbox
        if self.source_excerpt:
            d["source_excerpt"] = self.source_excerpt
        return d


# ============================================================
# 参数名匹配
# ============================================================

def _norm_name(s: str) -> str:
    """参数名归一化：去单位括号、去标点空白、统一小写。

    为什么必须做："空调器最大运行电流I(A)" 和 config 里的 "电流"
    字面上差很远，但归一化后能靠近。
    """
    t = PAREN_RE.sub("", s or "")
    t = NOISE_RE.sub("", t)
    return t.lower()


def match_parameter(param_raw: str, cat: Category) -> tuple[str, float]:
    """把表格里的参数名匹配到 config 里的 parameter_key。

    返回 (parameter_key, 置信度)；匹配不上返回 ("", 0.0)。

    分级（从强到弱）：
      1.0  归一化后完全相等
      0.85 表格名包含配置名，且配置名 ≥ 3 字
      0.7  配置名包含表格名，且表格名 ≥ 3 字

    ⚠️ 为什么**没有**"共同子串"这一档（实测踩的坑）：
       初版加了一档「共同子串 ≥ 2 字 → 0.5 分」，结果：
           额定电压 → cooling_capacity_w（共同"额定"）
           防水等级 → energy_level      （共同"等级"）
           额定频率 → inverter          （"定频" 恰好是 "额定频率" 的子串！）

       中文里 2 字子串**几乎没区分度** ——「额定」「等级」「温度」「尺寸」
       这类词在任何参数名里都可能出现。

    ⚠️ 为什么包含匹配要求 ≥ 3 字：
       同样是上面那条坑。"定频"(2字) 是 "额定频率" 的子串，纯属巧合。
       3 字以上基本有区分度（"屏幕尺寸" / "物理分辨率" / "HDR"）。
       **代价**：像 "类型"(2字) 配 "产品类型" 这种会漏掉。
               但漏掉只是少一条数据，误匹配是**污染整个数据库**。宁可漏。
    """
    raw = (param_raw or "").strip()
    if not raw or len(raw) > 30:
        return "", 0.0

    # ⚠️ 多行标签变体（修补，来自洗衣机规格表实测）：
    #    行级重建会把多行标签拼成 `洗涤/脱水 容量` / `烘干 容量`，
    #    整串匹配不上任何配置名，但**单行**（洗涤/脱水）或**相邻拼接**
    #    （烘干容量）能精确命中。取所有变体里的最高分。
    #    对无空格的单行标签，variants == [raw]，行为与初版完全一致（无回归）。
    parts = [p for p in re.split(r"\s+", raw) if p]
    variants = [raw, *parts]
    variants += [a + b for a, b in zip(parts, parts[1:])]

    best_key, best_score, best_len = "", 0.0, 0
    for n in {_norm_name(v) for v in variants}:
        if not n:
            continue
        for p in cat.parameters:
            candidates = [p.name, *p.aliases]
            for cand in candidates:
                c = _norm_name(cand)
                if not c:
                    continue
                if n == c:
                    score = 1.0
                elif len(c) >= 3 and c in n:
                    score = 0.85
                elif len(n) >= 3 and n in c:
                    score = 0.7
                else:
                    score = 0.0
                # ⚠️ 同分时更具体的别名（更长）获胜（修补，实测踩坑）：
                #    标签 `烘干 容量` 的变体里，`容量`（capacity 的别名）和
                #    `烘干容量`（drying_capacity 的别名）都是 1.0 分。
                #    没有这条规则时谁赢取决于配置定义顺序 + set 迭代序 ——
                #    实测烘干容量被错配成 capacity（语义全错）。
                if score > best_score or (score == best_score
                                          and score > 0 and len(c) > best_len):
                    best_key, best_score, best_len = p.key, score, len(c)
    return (best_key, best_score) if best_score >= 0.5 else ("", 0.0)


# ============================================================
# 多型号 / 多值切分
# ============================================================

def split_models(cell_text: str, category_id: str,
                 source_section: str = "") -> list[ModelRef]:
    """把一个格子里可能存在的**多个型号**切出来。

    实测案例：表头格里写着 `DEC14 DEC18 DEC21E`（三个型号挤一格）。

    策略：先整格试一次（最常见：一格一个型号）；
         不行再按分隔符切开逐个试。
    """
    t = (cell_text or "").strip()
    if not t:
        return []

    whole = resolve_model(t, source_section=source_section)
    # 整格就是一个型号：命中且文本不长 → 直接用**最长的那个**。
    #
    # ⚠️ 为什么取最长（实测踩的坑）：
    #   对 `KFR-51LW/JV2Ea+B2`，resolve 会返回 3 个候选：
    #       KFR51LWJV2EAB2（完整）/ JV2EA（片段）/ B2（片段）
    #   因为品类配置里有多条正则，有的会命中子串。
    #   取第一个的话，一条记录会被拆成 3 条，型号归属全错。
    #   **完整型号必然比它的片段长** —— 用长度做判据简单且可靠。
    if whole and any(r.raw.strip().casefold() == t.casefold() for r in whole):
        return [max(whole, key=lambda r: len(r.normalized))]

    out: list[ModelRef] = []
    seen: set[str] = set()
    for part in SPLIT_RE.split(t):
        part = part.strip()
        if not part or len(part) < 2:
            continue
        for r in resolve_model(part, source_section=source_section):
            if r.normalized not in seen:
                seen.add(r.normalized)
                out.append(r)
    return out


def split_values(cell_text: str, n: int) -> tuple[list[str], str]:
    """把一个格子里的多个值切分出来。

    返回 (值列表, 状态)：
        "one"    只有一个值（可共用给 n 个型号）
        "match"  值数量 == 型号数量（可一一对应）
        "mismatch" 数量对不上（**不猜，跳过**）
    """
    t = (cell_text or "").strip()
    if not t:
        return [], "empty"
    # A single owner has one complete cell value. Spaces, commas and units
    # are content (Mini LED, 65 W, SN,N,ST,T), not model alignment.
    if n <= 1:
        return [t], "one"
    parts = [p for p in SPLIT_RE.split(t) if p]
    if len(parts) <= 1:
        return ([t] if t else []), "one"
    if len(parts) == n:
        return parts, "match"
    return parts, "mismatch"


# ============================================================
# 主流程
# ============================================================

def _is_value_cell(cell: str) -> bool:
    """这一格像不像「量值」？—— 复用 table.py 的表头判据。

    为什么单独包一层：`table.py` 的 `_looks_like_value` 是私有函数，
    这里 import 过来用，避免判据分叉（两处各写一套迟早不一致）。
    """
    from .table import _looks_like_value
    return _looks_like_value(cell)


def _looks_like_param_name(name: str, cat: CategoryDef) -> bool:
    """这一格像不像「参数名」？

    ⚠️ 为什么需要（实测踩的坑）：
       初版给"表内无型号"的表套用文档级型号，结果把 R32 制冷剂参照表
       当成了型号规格表：
           制冷剂种类 | 空调器制冷量 | 房间面积要求
           R32制冷剂  | 2匹空调器    | 房间面积应大于15平方米
       产出 `KFR-51LW/JV2Ea+B2 | R32制冷剂 = 2匹空调器`
       —— 型号对，参数语义全错。

    判据：**参数名里不该含型号**。
        `R32制冷剂` 里含 `R32`（制冷剂型号）→ 不是参数名
        `总容积` / `额定电压` / `脱水转速` 里不含型号 → 是参数名

    这是本质区别：规格表的第 0 列是"这个参数叫什么"，
    而参照表的第 0 列是"这个实体是什么"（含型号/种类标识）。
    """
    t = (name or "").strip()
    if not t or len(t) > 20:
        return False
    # 用全品类 resolve 试一遍：命中型号 → 含型号片段 → 不是参数名
    return not resolve_model(t, source_section=None)


def _dedupe_value(v: str) -> str:
    """去掉值里重复拼接的内容。

    ⚠️ 实测踩的坑：抽出的值是 `3级 3级` / `38dB(A) 38dB(A)`。
       根因：`_fill_cells` 按坐标把多个文本片段塞进同一个格子，
       而同一格的内容可能被 PDF 绘制了两遍（响应式/图层）。
       表现就是值成对出现。

       处理：如果整段可以拆成前后两个完全相同的部分，只留一份。
    """
    t = (v or "").strip()
    if not t:
        return t
    # "X X" 形式（中间空白，前后相同）
    parts = t.split()
    if len(parts) == 2 and parts[0] == parts[1]:
        return parts[0]
    # 偶数长度且前后半段完全相同
    n = len(t)
    # Repeated digits are legitimate values: 55 inches, 2200 rpm. Only
    # collapse joined copies when a unit/text marker proves a full token.
    if (n % 2 == 0 and t[: n // 2] == t[n // 2:]
            and re.search(r"[^\d.()+\-]", t[: n // 2])):
        return t[: n // 2]
    return t


def _looks_like_model_cell(cell: str, refs: list[ModelRef]) -> bool:
    """这一格是"型号格"还是"恰好被正则误命中的普通格"？

    判据：命中的型号文本要占该格内容的**大部分**。
    防止「额定电压 220V」里的某个子串被误判成型号。
    """
    if not refs or not cell:
        return False
    covered = sum(len(r.raw) for r in refs)
    return covered / len(cell) >= 0.5


def extract_table_params(
    table: Table,
    cat: CategoryDef,
    page: int,
    source_section: str = "",
    doc_models: list[ModelRef] | None = None,
    min_param_conf: float = 0.5,
) -> list[ParamRecord]:
    """从一张重建好的表格里抽出参数记录。

    Args:
        table:           table.extract_tables() 的产出
        cat:             品类定义（用于匹配参数名 + 型号正则）
        page:            页码（溯源）
        source_section:  来源分区（如 "tvs"，用于型号消歧）
        doc_models:      **文档级型号**（关键参数，见下）

    ⚠️ 为什么需要 doc_models（实测踩的坑）：
       初版假设"型号必定在表格里"，结果在真实语料上**抽出 0 条**。

       真相：说明书的规格表分两种形态，**后者更常见**——
         形态 A（多型号对比表）：型号在表头或第一列 → 初版覆盖了
             型号   | DEC14 | DEC18
             日除湿量 | 14升/天 | 18升/天
         形态 B（单型号规格表）：**型号在表格外面**（页面标题/文件名）
             85C11 规格参数          ← 型号在这
             ─────────────────
             屏幕尺寸 | 85英寸
             分辨率   | 4K

       所以：表内找不到型号时，用文档级型号作为整张表的归属。
    """
    if table.n_rows < 2 or table.n_cols < 2:
        return []

    g = table.grid()

    def match_label(raw: str) -> tuple[str, float]:
        # 行投影会把纯标签行并入最近的值行。若原行只有图形值，
        # 这种启发式可能把两个独立字段拼成一个标签。此时不能再
        # 从拼接文本中挑某个词命中配置；完整标签必须能被配置证明。
        # 真正的多行标签（如「洗涤/脱水 容量」）完整归一化后仍命中。
        if table.source == "line_projection" and len(raw.split()) > 1:
            complete = _norm_name(raw)
            if not any(complete == _norm_name(alias) for parameter in cat.parameters
                       for alias in (parameter.name, *parameter.aliases)):
                return "", 0.0
        return match_parameter(raw, cat)

    # ★ 规格表密度过滤（实测覆盖率的最大杀手）。
    #
    # 现象：332 张表里只有 15% 能关联出参数。看未匹配的参数名，
    # 大量是 `火灾或漏电。` / `爆炸。` / `开关键` / `使用要点` 这种 ——
    # **它们来自故障排除表、按键说明表、章节标题表，根本不是规格表。**
    #
    # 判据：规格表的内容是「参数名 + 量值」，量值格子占比高；
    #       故障表/说明表的内容是描述性文本，量值格子占比低。
    #       实测线径表：`16≤I＜25`/`1.0`/`10` 全是量值 → 占比 80%+；
    #       洗衣机故障表：`火灾或漏电。`/`不脱水` → 占比接近 0。
    cells = [c for row in g for c in row if c.strip()]
    if cells:
        value_density = sum(1 for c in cells if _is_value_cell(c)) / len(cells)
        # 阈值 0.12：25% 太严（会把「气候类型 = SN」这种文本值表也挡掉，
        # 实测文档数从 11 掉到 5）。0.12 仍能挡掉纯文本的故障表（密度接近 0）。
        if value_density < 0.12:
            return []
    n_r, n_c = table.n_rows, table.n_cols
    hdr_rows = table.header_rows or [0]

    # ---------- 找型号在哪 ----------
    # ① 表头行里的型号 → 每列一个型号（model_in_col）
    # ⚠️ 修补：初版是 `col_models[c] = refs` 覆盖写 —— 双型号规格表
    #    （XQG100-P600HB / P300BD 上下两行共用一列）只有最后一个型号幸存。
    #    改为按 normalized 去重**累积**：共用规格的两个型号各自都拿到值。
    col_models: dict[int, list[ModelRef]] = {}
    for hr in hdr_rows:
        for c in range(n_c):
            refs = split_models(g[hr][c], cat.id, source_section)
            if _looks_like_model_cell(g[hr][c], refs):
                got = col_models.setdefault(c, [])
                seen = {r.normalized for r in got}
                got.extend(r for r in refs if r.normalized not in seen)

    # ② 第一列里的型号 → 每行一个型号（model_in_row）
    row_models: dict[int, list[ModelRef]] = {}
    for r in range(n_r):
        if r in hdr_rows:
            continue
        refs = split_models(g[r][0], cat.id, source_section)
        if _looks_like_model_cell(g[r][0], refs):
            row_models[r] = refs

    records: list[ParamRecord] = []

    # ---------- A. model_in_col：列头是型号 ----------
    if col_models and not row_models:
        for c, models in col_models.items():
            for r in range(n_r):
                if r in hdr_rows:
                    continue
                param_raw = g[r][0]
                if c == 0 or not param_raw.strip():
                    continue
                key, pconf = match_label(param_raw)
                if pconf < min_param_conf:
                    continue
                values, mode = split_values(g[r][c], len(models))
                if mode == "mismatch":
                    # 数量对不上 —— 不猜，记一条 warning 就跳过
                    if values:
                        rec = ParamRecord(
                            model_raw="", model_normalized="", category_id=cat.id,
                            param_key=key, param_raw=param_raw,
                            value_raw=g[r][c], page=page,
                            table_source=table.source, row=r, col=c,
                        )
                        rec.warnings.append(
                            f"值数({len(values)}) ≠ 型号数({len(models)})，未建立对应")
                        records.append(rec)
                    continue
                for i, m in enumerate(models):
                    if mode == "match":
                        v = values[i]
                    else:                       # "one" → 共用
                        v = values[0] if values else ""
                    rec = _make_record(m, cat, key, param_raw, v,
                                         page, table, r, c, pconf)
                    if rec is not None:
                        records.append(rec)

    # ---------- B. model_in_row：行头是型号 ----------
    elif row_models and not col_models:
        for r, models in row_models.items():
            for c in range(1, n_c):
                param_raw = ""
                for hr in hdr_rows:
                    if g[hr][c].strip():
                        param_raw = g[hr][c]
                        break
                if not param_raw:
                    continue
                # 列头不经过第0列「纯标签并最近值行」步骤，可能合法地
                # 包含多行上下文（如「视觉图像 对角线尺寸」）。
                key, pconf = match_parameter(param_raw, cat)
                if pconf < min_param_conf:
                    continue
                values, mode = split_values(g[r][c], len(models))
                if mode == "mismatch":
                    continue
                for i, m in enumerate(models):
                    v = values[i] if mode == "match" and i < len(values) else (
                        values[0] if values else "")
                    records.append(_make_record(m, cat, key, param_raw, v,
                                                page, table, r, c, pconf))

    # ---------- C. 表内无型号 → 用文档级型号（单型号规格表，最常见） ----------
    # ⚠️ 曾经的错误做法：限定"只有 2 列表才启用"。
    #    理由是想排除 R32 制冷剂参照表，但**列数不是可靠判据** ——
    #    实测冰箱规格表就是 7 列 / 4 列（投影表格），限定 2 列把它们全漏了。
    #
    #    正确判据见下面的 `_looks_like_param_name`。
    if not col_models and not row_models and doc_models:
        # ⚠️ 只取最可信的一个：一份文档通常就是一个型号。
        #    全部遍历的话，resolve 的片段候选会让每条记录重复多份。
        doc_models = [max(doc_models, key=lambda m: len(m.normalized))]
        for r in range(n_r):
            if r in hdr_rows:
                continue
            param_raw = g[r][0]
            if not param_raw.strip():
                continue
            # ★ 该行必须**恰好 2 个非空格子**（严格的「参数名 | 值」）。
            #
            # ⚠️ 为什么用这个判据（实测踩了三次坑）：
            #   坑① 不限列数 → R32 制冷剂参照表被当规格表
            #        （R32制冷剂 | 2匹空调器 | 房间面积应大于15平方米）
            #   坑② 限定"整表 2 列" → 把冰箱规格表全漏了（实测是 7 列/4 列）
            #   坑③ 用"参数名不含型号"判 → 和制冷剂排除词打架，
            #        R32 被排除后 resolve 不再命中，判据失效
            #
            #   ✅ 正确判据：**按行**看，规格表的参数行就是
            #      「第 0 列 = 参数名，第 1 列 = 值」，整行只有这 2 格有内容。
            #      3 格及以上说明这张表是**多维度参照表**，不是型号规格表。
            nonempty = [c for c in g[r] if c.strip()]
            if len(nonempty) != 2 or not g[r][0].strip() or not g[r][1].strip():
                continue
            key, pconf = match_label(param_raw)
            if pconf < min_param_conf:
                continue
            val = g[r][1]
            val_col = 1
            if not val or len(val) > 40:
                # 超过 40 字的多半是相邻格串进来的噪声
                continue
            # ★ 形态 C 也要做多值切分（实测踩的坑）：
            #   冰箱规格表某行是 `总容积 | 185L 190L 188L`（一格 3 个值，
            #   对应 3 个型号），初版把整串当成一个值 → 记录变成
            #       `BCD188WF2 | 总容积 = 185L 190L 188L`
            #   一个型号挂 3 个值，纯属错位。
            #
            #   处理：数量对不上就跳过（不猜哪个值属于哪个型号）。
            vals, vmode = split_values(val, len(doc_models))
            if vmode == "mismatch":
                continue
            if vmode != "one":
                val = vals[0]
            for m in doc_models:
                records.append(_make_record(m, cat, key, param_raw, val,
                                            page, table, r, val_col, pconf))

    return records


def _make_record(m: ModelRef, cat: CategoryDef, key: str, param_raw: str,
                 value_raw: str, page: int, table: Table,
                 row: int, col: int, pconf: float) -> ParamRecord | None:
    """组装一条参数记录（含值归一化）。"""
    pdef: ParameterDef | None = cat.get_parameter(key) if key else None
    value_raw = _dedupe_value(value_raw)          # 去掉重复拼接（"3级 3级" → "3级"）
    # 空值直接不产记录 —— 空值入库只会污染统计，还会让下游误以为"查过但没有"。
    # ⚠️ 初版这里 return 了一条"空壳 ParamRecord"，结果统计里多出一堆
    #    型号/参数名/值全空的垃圾记录（型号归属率被拉到 73% 就是它干的）。
    #    **跳过就应该是跳过，不是"产出一条空记录"。**
    if not value_raw:
        return None
    # ⚠️ series 只在「型号含尺寸」的品类上有意义（实测踩的坑）：
    #    冰箱 BCD-205TF1 / 洗衣机 XQG90U5 / 门锁 K7G 的型号本身就是完整的，
    #    没有"尺寸+系列"结构。初版把 series 填成完整型号，
    #    结果 series == model_normalized，这个字段完全没信息量。
    #    判据：**有 size_hint 才给 series**（说明这条规则真的拆出了尺寸）。
    rec = ParamRecord(
        model_raw=m.raw, model_normalized=m.normalized,
        series=(m.series if m.size_hint else ""),
        size_hint=m.size_hint,
        category_id=cat.id, model_confidence=m.confidence,
        param_key=key, param_raw=param_raw, param_confidence=pconf,
        value_raw=value_raw, page=page, table_source=table.source,
        row=row, col=col,
        source_excerpt=f"{m.raw} · {param_raw}：{value_raw}",
    )
    cell = next((c for c in table.cells if c.row == row and c.col == col), None)
    # 行级投影的 Cell 是用于对齐的锚点，并不是原文字符的完整边界。
    if cell is not None and table.source != "line_projection":
        rec.source_bbox = [cell.x0, cell.y0, cell.x1, cell.y1]
    if pdef is not None:
        nv = normalize_value(value_raw, pdef)
        rec.value_num = nv.value_num
        rec.value_text = nv.value_text
        rec.unit = nv.unit
        rec.warnings.extend(nv.warnings)
    else:
        rec.value_text = value_raw

    # 综合置信度：型号置信 × 参数匹配置信 × 值归一化成功与否
    conf = m.confidence * pconf
    if rec.value_num is None and not rec.value_text:
        conf *= 0.5
        rec.warnings.append("值归一化未产出内容")
    rec.confidence = conf
    return rec
