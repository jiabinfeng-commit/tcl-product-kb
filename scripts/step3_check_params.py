#!/usr/bin/env python3
"""
Step 3 自检（其三）· 表头关联 + 参数抽取。

跑法：
    /Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3 scripts/step3_check_params.py

⚠️ 这个自检**只覆盖已验证正确的部分**。
   已知未解决的问题也列在最后（见"已知问题"一节），
   它们是下一轮的工作项，不是本自检的失败项。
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

    from tclkb.config.loader import get_registry
    from tclkb.extract.params import (
        _norm_name, extract_table_params, match_parameter, split_models, split_values,
    )
    from tclkb.extract.table import extract_tables
    from tclkb.normalize.model import resolve

    reg = get_registry()
    fails = 0

    def check(label: str, got, want) -> None:
        nonlocal fails
        ok = got == want
        fails += 0 if ok else 1
        print(f"  {'✅' if ok else '❌'} {label:<42}{got!r}"
              + ("" if ok else f"   want={want!r}"))

    # ---------------------------------------------------------------
    section("① 参数名匹配（收紧后：无共同子串档，包含匹配要求 ≥3 字）")
    tv = reg.get("tv")
    ac = reg.get("air_conditioner")
    for name, cat, want in [
        ("分辨率", tv, "resolution"), ("刷新率", tv, "refresh_rate"),
        ("HDMI", tv, "hdmi_version"), ("背光分区", tv, "backlight_zones"),
        ("屏幕尺寸", tv, "screen_size"),
        ("制冷量", ac, "cooling_capacity_w"), ("匹数", ac, "cooling_capacity"),
        ("噪音", ac, "noise_level"), ("能效等级", ac, "energy_level"),
        # 以下都**不该**匹配上 —— 它们不在 config 的参数维度里。
        # 初版会因"共同子串"误匹配（额定电压→制冷量、防水等级→能效等级）。
        ("额定电压", ac, ""), ("额定频率", ac, ""), ("防水等级", ac, ""),
        ("日除湿量", ac, ""), ("产品尺寸", ac, ""),
    ]:
        key, _ = match_parameter(name, cat)
        check(f"{name} → {'匹配' if want else '不匹配'}", key, want)

    # ---------------------------------------------------------------
    section("② 多值切分")
    for text, n, want_vals, want_mode in [
        ("14升/天 18升/天 21升/天", 3, ["14升/天", "18升/天", "21升/天"], "match"),
        ("220V 220V 220V", 3, ["220V"] * 3, "match"),
        ("220V", 3, ["220V"], "one"),
        ("50HZ 50HZ 50HZ 190W", 3, ["50HZ", "50HZ", "50HZ", "190W"], "mismatch"),
    ]:
        vals, mode = split_values(text, n)
        check(f"{text[:20]} (n={n})", (vals, mode), (want_vals, want_mode))

    # ---------------------------------------------------------------
    section("③ 型号切分：整格是一个型号时不许切碎")
    # 实测踩的坑：`KFR-51LW/JV2Ea+B2` 会被切成 3 个
    # （完整型号 + JV2EA + B2），一条记录变三条。
    refs = split_models("KFR-51LW/JV2Ea+B2", "air_conditioner")
    check("整格型号只出 1 个", len(refs), 1)
    if refs:
        check("且是最完整的那个", refs[0].normalized, "KFR51LWJV2EAB2")
    refs2 = split_models("DEC14 DEC18 DEC21E", "air_conditioner")
    print(f"  ℹ️ 多型号格（DEC14 DEC18 DEC21E）→ {len(refs2)} 个"
          f"（除湿机型号形态不在空调正则里，0 个属预期）")

    # ---------------------------------------------------------------
    section("④ 端到端：冰箱说明书 → 参数记录")
    f = MANUALS / "refrigerator_BCD-215TC.pdf"
    if not f.exists():
        print("  ⚠️ 样本缺失，跳过")
    else:
        doc = pymupdf.open(f)
        recs = []
        for i in range(min(len(doc), 40)):
            if not any(k in doc[i].get_text() for k in ("总容积", "能效", "噪声", "耗电")):
                continue
            dm = resolve("BCD-215TC", source_section=None)
            for t in extract_tables(doc[i], i + 1):
                if t.n_rows < 2 or t.n_cols < 2:
                    continue
                recs += extract_table_params(t, reg.get("refrigerator"),
                                             page=i + 1, doc_models=dm)
        doc.close()
        print(f"  抽出 {len(recs)} 条：")
        seen = set()
        for r in recs:
            d = r.to_dict()
            kk = (d["param_key"], d["value_raw"])
            if kk in seen:
                continue
            seen.add(kk)
            print(f"    {d['model_normalized']:<12}| {d['param_raw']:<8}"
                  f"→ {d['param_key']:<16}= {d['value_raw']}")
        check("有记录产出", len(recs) > 0, True)
        check("参数名全匹配", all(r.param_key for r in recs), True)
        check("型号全归属", all(r.model_normalized for r in recs), True)

    # ---------------------------------------------------------------
    section("已知问题（下一轮的工作项，不算本自检失败）")
    for item in [
        "表格错位：某些页的值会取到相邻格的文字（如「制冷剂种类 = 空调器制冷量 房间面积要求」）",
        "覆盖率低：166 份文档里只有约 24 份产出记录",
        "规格页识别太粗：按参数关键词判断，会漏掉措辞不同的页",
        "扫描版（77 份走 OCR）没有任何版面信息，表格抽取完全失效",
        "除湿机等子品类的型号形态不在品类正则里",
        "config 的 60 个参数维度只覆盖「选购维度」，表格里的工程参数（电压/电流/频率/尺寸/重量）全部未匹配",
    ]:
        print(f"  · {item}")

    section("结论")
    if fails == 0:
        print("✅ 已验证的部分全部通过。")
        print("   端到端链路已跑通：型号识别 → 表格重建 → 表头关联 → 值归一化")
        print("   但覆盖率与准确率还远未达到可交付水平，见上面的「已知问题」。")
    else:
        print(f"❌ {fails} 项失败。")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
