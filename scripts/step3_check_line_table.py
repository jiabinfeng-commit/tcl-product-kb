#!/usr/bin/env python3
"""
Step 3 自检（其三）· 行级表格重建 + 无线框转置规格表。

跑法：
    /Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3 scripts/step3_check_line_table.py

为什么单独做自检
----------------
行级投影是新增的第三条表格路径（L1 框线 / L2 块级投影 / L3 行级投影），
它服务的是「洗衣机规格参数表」这一类页面 —— 无线框 + 转置 + 多行标签，
L1/L2 在它们上面实测全败（L2 产出 42 行 × 2 列垃圾网格）。

这条路径的回归用例必须钉住三件事：
  ① 多行标签按 y 距离归属到正确的值行（`容量` 归 `10.0/10.0kg` 不归 `6kg`）
  ② 双型号共用规格表 → 两个型号都拿到值（col_models 累积修补）
  ③ 同分时更具体的别名获胜（`烘干 容量` → drying_capacity 不是 capacity）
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


def check(label: str, got, want) -> bool:
    ok = got == want
    print(f"  {'✅' if ok else '❌'} {label:<40} got={got!r}"
          + ("" if ok else f"  want={want!r}"))
    return ok


def main() -> int:
    try:
        import pymupdf
    except ImportError:
        print("❌ 需要 PyMuPDF")
        return 1

    from tclkb.config.loader import get_registry
    from tclkb.extract.line_table import extract_line_tables
    from tclkb.extract.params import extract_table_params, match_parameter
    from tclkb.normalize.model import resolve

    reg = get_registry()
    cat = reg.get("washer")
    fails = 0

    # ---------------------------------------------------------------
    section("① 行级重建：双型号转置规格表（XQG100-P600HB p24）")
    f = MANUALS / "washer_XQG100-P600HB.pdf"
    if not f.exists():
        print("  ⚠️ 样本缺失，跳过（data/ 未同步）")
        return 1
    doc = pymupdf.open(f)
    tabs = extract_line_tables(doc[23], 24, category_id="washer")
    page_tables_backup = tabs
    doc.close()
    if not page_tables_backup:
        print("  ❌ 未重建出表格")
        return 1
    t = page_tables_backup[0]
    g = t.grid()
    fails += 0 if check("表格规模", (t.n_rows, t.n_cols), (14, 3)) else 1
    fails += 0 if check("表头行（两个型号行）", t.header_rows, [0, 1]) else 1

    def row_of(label: str) -> list[str] | None:
        for r in g:
            if r[0] == label:
                return r
        return None

    r = row_of("洗涤/脱水 容量")
    fails += 0 if check("多行标签归属·洗涤/脱水 容量", r[2] if r else None,
                        "10.0/10.0kg") else 1
    r = row_of("脱水转速")
    fails += 0 if check("脱水转速", r[2] if r else None, "1200r/min") else 1
    r = row_of("能效等级")
    fails += 0 if check("能效等级", r[2] if r else None, "1级") else 1
    r = row_of("烘干 容量")
    fails += 0 if check("多行标签归属·烘干 容量", r[2] if r else None, "6kg") else 1

    # ---------------------------------------------------------------
    section("② 端到端：表头关联 + 参数匹配")
    dm = resolve("XQG100-P600HB", reg)
    recs = extract_table_params(t, cat, 24, doc_models=dm)
    by_key: dict[str, list[str]] = {}
    for rec in recs:
        by_key.setdefault(rec.param_key, []).append(rec.value_raw)
    fails += 0 if check("双型号都拿到 drying_capacity",
                        sorted(set(by_key.get("drying_capacity", []))),
                        ["6kg"]) else 1
    models = {r.model_normalized for r in recs if r.param_key == "drying_capacity"}
    fails += 0 if check("型号数（共用规格 → 两个）", len(models), 2) else 1
    fails += 0 if check("spin_speed 值",
                        sorted(set(by_key.get("spin_speed", []))),
                        ["1200r/min"]) else 1
    # ★ 回归断言：烘干容量不许被 capacity 吞掉（同分特异性修补）
    cap_vals = by_key.get("capacity", [])
    fails += 0 if check("capacity 不得含 6kg（烘干容量错配）",
                        "6kg" in cap_vals, False) else 1

    # ---------------------------------------------------------------
    section("③ 参数名匹配：同分特异性 + 防误报")
    fails += 0 if check("'烘干 容量' → drying_capacity",
                        match_parameter("烘干 容量", cat)[0],
                        "drying_capacity") else 1
    fails += 0 if check("'洗涤/脱水 容量' → wash_spin（配置意图）",
                        match_parameter("洗涤/脱水 容量", cat)[0],
                        "wash_spin") else 1
    fails += 0 if check("'洗涤加热 功率' → heating_power（不冒充额定功率）",
                        match_parameter("洗涤加热 功率", cat)[0],
                        "heating_power") else 1
    # 保留并纠正旧映射断言：原页明确区分两种阶段功率与额定功率。
    fails += 0 if check("'洗涤/脱水 功率' → wash_spin_power",
                        match_parameter("洗涤/脱水 功率", cat)[0],
                        "wash_spin_power") else 1
    fails += 0 if check("'额定功率' → power",
                        match_parameter("额定功率", cat)[0],
                        "power") else 1
    fails += 0 if check("'脱水转速' → spin_speed",
                        match_parameter("脱水转速", cat)[0],
                        "spin_speed") else 1
    # 单行标签行为不能被变体逻辑改变（无回归）
    fails += 0 if check("'分辨率' 单行标签不受影响",
                        match_parameter("分辨率", reg.get("tv"))[0],
                        "resolution") else 1

    section("④ 防误报：量值不许被识别成型号")
    for s in ["220V", "150/500W", "1750W", "1200r/min"]:
        r = resolve(s, reg)
        fails += 0 if check(f"resolve({s!r}) 无候选", len(r), 0) else 1

    section("⑤ 型号粒度回归（G3 同款：两个产品不许塌缩）")
    a = resolve("100T6-B", reg)
    b = resolve("100T6-HB", reg)
    same = bool(a and b and a[0].normalized == b[0].normalized)
    fails += 1 if same else 0
    print(f"  {'❌' if same else '✅'} 100T6-B 与 100T6-HB 的 normalized 必须不同"
          f"（{'相同了！' if same else 'OK'}）")

    section("结论")
    if fails == 0:
        print("✅ 全部通过。行级投影可作为 L1/L2 的补充路径。")
    else:
        print(f"❌ {fails} 项失败。")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
