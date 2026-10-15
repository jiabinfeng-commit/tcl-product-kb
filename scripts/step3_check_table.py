#!/usr/bin/env python3
"""
Step 3 自检（其二）· 表格网格重建。

跑法：
    /Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3 scripts/step3_check_table.py

为什么用真实 PDF 当用例
----------------------
表格抽取的坑全在真实版面里，**造不出好的合成数据**：
  · 跨行合并的文本块（一行里的多个值被 PyMuPDF 并成一块）
  · 并排双表（实测 29% 的页面如此）
  · 页面外的图形对象（会造出 1505pt 的假列）
  · 参数名表头带单位说明（`I(A)`），干扰"含单位=数据"的判据

所以用例直接指向 `data/raw/manuals/` 里的真实文件。
"""

from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

MANUALS = PROJECT_ROOT / "data" / "raw" / "manuals"

LINE = "=" * 74


def section(t: str) -> None:
    print(f"\n{LINE}\n{t}\n{LINE}")


def main() -> int:
    try:
        import pymupdf
    except ImportError:
        print("❌ 需要 PyMuPDF")
        return 1

    from tclkb.extract.table import _looks_like_value, extract_tables

    fails = 0

    # ---------------------------------------------------------------
    section("① 量值判定（表头检测的基础）")
    # 这个判据是两次踩坑后定的：
    #   坑① "数字占比低" → 型号表头 DEC14 失败
    #   坑② "不含单位"   → 参数名表头 I(A) 失败
    value_cases = [
        ("1.0", True), ("220V", True), ("16≤I＜25", True), ("10", True),
        ("35-43dB(A)", True), ("220V 220V 220V", True), ("R134a/100g", True),
        ("DEC14 DEC18 DEC21E", False), ("空调器最大运行电流I(A)", False),
        ("型号", False),
    ]
    for text, want in value_cases:
        got = _looks_like_value(text)
        ok = got == want
        fails += 0 if ok else 1
        print(f"  {'✅' if ok else '❌'} {'量值' if got else '描述'}"
              f"  {text}")

    # ---------------------------------------------------------------
    section("② 线径对照表（3 列 × 7 行，含跨行合并块）")
    # 关键用例：`"16≤I＜25 ⏎ 10≤I＜16 ⏎ I＜10"` 是**一个文本块**（PyMuPDF 把
    # 同列的多个值并成一块）。必须用行边界把它切开，各段落到对应的行。
    #
    # ⚠️ 行序必须按**视觉 y 坐标**排，不能按文本流顺序。
    #    实测：PDF 的文本流顺序是 16≤I＜25 / 10≤I＜16 / I＜10，
    #    但视觉上 I＜10 在最上面（y 最小）。
    #    物理常识也印证视觉顺序是对的：电流越小 → 线径越细 → 开关规格越小。
    #       I＜10    → 1.0mm → 10A   ✅
    #       32≤I＜40 → 6.0mm → 40A   ✅
    #    按文本流顺序排会把整张表倒过来。
    f = MANUALS / "air_conditioner_KFR-72LW_KP61_B1.pdf"
    if not f.exists():
        print("  ⚠️ 样本缺失，跳过")
    else:
        doc = pymupdf.open(f)
        tabs = extract_tables(doc[13], 14)
        doc.close()
        t = tabs[0] if tabs else None
        if t is None:
            print("  ❌ 未抽出表格")
            fails += 1
        else:
            g = t.grid()
            checks = [
                ("行列数", (t.n_rows, t.n_cols), (7, 3)),
                ("表头行", t.header_rows, [1]),
                ("跨行块已切开·第2行", g[2][0], "I＜10"),
                ("跨行块已切开·第3行", g[3][0], "10≤I＜16"),
                ("跨行块已切开·第4行", g[4][0], "16≤I＜25"),
                ("数据落位", g[2][1], "1.0"),
                ("末行落位", g[6][0], "32≤I＜40"),
            ]
            for label, got, want in checks:
                ok = got == want
                fails += 0 if ok else 1
                print(f"  {'✅' if ok else '❌'} {label:<20} {got!r}"
                      + ("" if ok else f"   want={want!r}"))

    # ---------------------------------------------------------------
    section("③ 并排双表（除湿机，一页两张表）")
    # 关键用例：实测 29% 的表格页有"并排双表"。不切分的话，
    # 左表（DEC 系列）和右表（DE 系列）的行会被错拼在一起。
    f2 = MANUALS / "None_DE25DF.pdf"
    if not f2.exists():
        print("  ⚠️ 样本缺失，跳过")
    else:
        doc = pymupdf.open(f2)
        tabs = extract_tables(doc[12], 13)
        doc.close()
        ok_n = len(tabs) == 2
        fails += 0 if ok_n else 1
        print(f"  {'✅' if ok_n else '❌'} 切成 2 张表            实际 {len(tabs)} 张")
        if len(tabs) >= 2:
            h0 = " ".join(x for x in tabs[0].grid()[0] if x)
            h1 = " ".join(x for x in tabs[1].grid()[0] if x)
            for label, got, want in [
                ("表1 表头含 DEC", "DEC14" in h0, True),
                ("表2 表头含 DE2", "DE25" in h1, True),
                ("表1 表头行", tabs[0].header_rows, [0]),
                ("表2 表头行", tabs[1].header_rows, [0]),
            ]:
                ok = got == want
                fails += 0 if ok else 1
                print(f"  {'✅' if ok else '❌'} {label:<20} {got!r}")

    # ---------------------------------------------------------------
    section("④ 页外图形过滤")
    # 实测某页出现过 1505pt 的"列"（超过页宽），说明 get_drawings()
    # 会返回裁到页面外的对象。不过滤就会造出巨大假列。
    from tclkb.extract.table import _cluster, _lines_from_drawings
    f3 = MANUALS / "None_CXW-268-3506TQ.pdf"
    if not f3.exists():
        print("  ⚠️ 样本缺失，跳过")
    else:
        doc = pymupdf.open(f3)
        page = doc[0]
        vx, _ = _lines_from_drawings(page)
        pw = page.rect.width
        doc.close()
        inside = all(0 <= x <= pw + 1 for x in vx)
        fails += 0 if inside else 1
        over = [round(x) for x in vx if x > pw + 1]
        print(f"  {'✅' if inside else '❌'} 所有竖线都在页内（页宽 {pw:.0f}pt）"
              f"{'' if inside else f'  越界: {over[:5]}'}")

    # ---------------------------------------------------------------
    section("结论")
    if fails == 0:
        print("✅ 全部通过。表格网格重建可用作参数抽取的前置。")
        print("\n下一步：extract/params.py —— 表头关联 + 单元格多值切分 + 归一化")
    else:
        print(f"❌ {fails} 项失败。")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
