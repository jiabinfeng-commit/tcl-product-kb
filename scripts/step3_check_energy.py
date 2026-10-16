#!/usr/bin/env python3
"""空调专用抽取：独立视觉金标、原生文字、矢量文字与拒抽回归。"""
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import pymupdf
from tclkb.extract.energy_label import extract_energy_params


# 前4份金标来自开发前渲染原 PDF 的独立人工核对；其余9份来自
# 根代理再次逐项审阅原 PDF 参数页，不由解析器输出生成。
GOLD = [
    ("air_conditioner_KFR-72LW_KF21_B1.pdf", 32, "KFR72LWKF21B1", "一级", 4.52, 7330),
    ("air_conditioner_KFR-72LW_YP7Ca_B1.pdf", 33, "KFR72LWYP7CAB1", "一级", 4.60, 7330),
    ("air_conditioner_KFR-72LW_YP2Tc_B1.pdf", 20, "KFR72LWYP2TCB1", "一级", 4.43, 7320),
    ("air_conditioner_KFR-80LW_RQ2Ea_B1.pdf", 32, "KFR80LWRQ2EAB1", "一级", 4.45, 8000),
    ("air_conditioner_KFR-51LW_JV2Ea_B2.pdf", 32, "KFR51LWJV2EAB2", "二级", 4.30, 5130),
    ("air_conditioner_KFR-51L_AD5a_B1_____.pdf", 32, "KFR51LWAD5AB1", "一级", 4.95, 5220),
    ("air_conditioner_KFR-72LW_KD11_B1.pdf", 37, "KFR72LWKD11B1", "一级", 4.52, 7330),
    ("air_conditioner_KFR-72LW_KP61_B1.pdf", 29, "KFR72LWKP61B1", "一级", 4.80, 7330),
    ("air_conditioner_KFR-72LW_RD1Ca_B1.pdf", 36, "KFR72LWRD1CAB1", "一级", 4.60, 7330),
    ("air_conditioner_KFR-72LW_RT2Ea_B1.pdf", 31, "KFR72LWRT2EAB1", "一级", 4.80, 7330),
    ("air_conditioner_KFR-72LW_YP7Cb_B1.pdf", 33, "KFR72LWYP7CBB1", "一级", 4.60, 7330),
    ("air_conditioner_KFRd-120LW_DBp-F11S_B2.pdf", 26, "KFRD120LWDBPF11SB2", "二级", 3.93, 12050),
    ("air_conditioner_KFRd-51LW_DBp-MC21_B3.pdf", 34, "KFRD51LWDBPMC21B3", "三级", 3.83, 5130),
]


def text_doc(rows):
    doc = pymupdf.open()
    page = doc.new_page()
    for i, (label, value) in enumerate(rows):
        page.insert_text((30, 40 + 20 * i), label, fontname="china-s", fontsize=10)
        page.insert_text((300, 40 + 20 * i), value, fontname="china-s", fontsize=10)
    return doc


def main():
    start = time.perf_counter()
    total = 0
    for filename, page, model, grade, apf, cooling in GOLD:
        path = ROOT / "data/raw/manuals" / filename
        assert path.exists(), f"缺真实PDF：{filename}"
        with pymupdf.open(path) as doc:
            rows = extract_energy_params(doc, page - 1)
            by_key = {r.param_key: r for r in rows}
            assert len(rows) == 3, (filename, [r.to_dict() for r in rows])
            assert {r.model_normalized for r in rows} == {model}, filename
            assert by_key["energy_level"].value_text == grade, filename
            assert abs(by_key["apf"].value_num - apf) < 1e-9, filename
            assert by_key["cooling_capacity_w"].value_num == cooling, filename
            assert all(r.page == page and r.source_excerpt and len(r.source_bbox) == 4 for r in rows)
            assert all(r.table_source == "energy_label" for r in rows)
            # 同一真实说明书的封面不能凭文档型号猜能效值。
            assert extract_energy_params(doc, 0, doc_model=model) == [], filename
        total += len(rows)
        print(f"PASS {filename} p{page}: {model} / {grade} / APF={apf} / {cooling}W", flush=True)

    good = [("整机型号", "KFR-72LW/KF21+B1"), ("能效等级", "1"),
            ("全年能源消耗效率APF", "4.52"), ("额定制冷量(W)", "7330")]
    with text_doc(good) as doc:
        assert len(extract_energy_params(doc, 0)) == 3, "原生单页正例"
    for name, rows in [
        ("组件型号不能充当整机", [("室内机型号", good[0][1]), *good[1:]]),
        ("多个整机拒绝归属", [good[0], ("整机型号", "KFR-80LW/RQ2Ea+B1"), *good[1:]]),
        ("冲突值拒抽", [*good, ("额定制冷量(W)", "8000")]),
        ("中间制冷量不能冒充额定", [*good[:3], ("额定中间制冷量(W)", "7330")]),
        ("无标签不猜", [("说明", "KFR-72LW/KF21+B1 1 4.52 7330")]),
        ("非法能效值拒抽", [good[0], ("能效等级", "12"), *good[2:]]),
    ]:
        with text_doc(rows) as doc:
            assert extract_energy_params(doc, 0, doc_model="KFR-72LW/KF21+B1") == [], name
        print("PASS " + name, flush=True)
    print(f"PASS {len(GOLD)}份独立金标 / {total}条参数 / {len(GOLD)}封面负例 / 6歧义与错误值负例；耗时{time.perf_counter()-start:.2f}s")


if __name__ == "__main__":
    main()
