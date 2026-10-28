#!/usr/bin/env python3
"""投影字段归属：拼接标签不能借邻格值；真实 PDF 上传，零云、零写库。"""
from __future__ import annotations

import hashlib
import json
import shutil
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import pymupdf

from tclkb.config.loader import get_registry
from tclkb.extract.params import extract_table_params
from tclkb.extract.table import Cell, Table, extract_tables
from tclkb.ingest import uploads
from tclkb.normalize.model import resolve


def main() -> int:
    checks = 0

    def check(name, condition):
        nonlocal checks
        assert condition, name
        checks += 1
        print(f"PASS {name}")

    cat = get_registry().get("refrigerator")

    def projected_records(category_id, model, label, value):
        table = Table(page=1, n_rows=3, n_cols=2, col_bounds=[0, 50, 100],
                      row_bounds=[0, 20, 40, 60], header_rows=[0], source="line_projection")
        for row, values in enumerate((("参数", "值"), (label, value), ("重量", "43kg"))):
            for col, text in enumerate(values):
                table.cells.append(Cell(row, col, col * 50, row * 20,
                                        (col + 1) * 50, (row + 1) * 20, text))
        return extract_table_params(table, get_registry().get(category_id), page=1,
                                    doc_models=resolve(model))

    for label, value in (("防触电保护类别 星级标志", "I"),
                         ("总容积 星级标志", "206L"),
                         ("重量 总容积", "43kg"),
                         ("未知保护类别 气候类型", "SN")):
        check(f"projected independent labels rejected: {label}", not any(
            r.row == 1 for r in projected_records("refrigerator", "BCD-185WF2", label, value)))
    for label, key in (("洗涤/脱水 容量", "wash_spin"), ("烘干 容量", "drying_capacity")):
        check(f"genuine split label preserved: {label}", any(
            r.row == 1 and r.param_key == key for r in
            projected_records("washer", "XQG90-U5", label, "10kg")))
    table = Table(page=1, n_rows=2, n_cols=3, col_bounds=[0, 50, 100, 150],
                  row_bounds=[0, 20, 40], header_rows=[0], source="line_projection")
    for row, values in enumerate((("型号", "视觉图像 对角线尺寸", "额定功率"), ("PID43P60N", "43 吋", "65W"))):
        for col, text in enumerate(values):
            table.cells.append(Cell(row, col, col * 50, row * 20,
                                    (col + 1) * 50, (row + 1) * 20, text))
    check("row-model table keeps descriptive multiline column header", any(
        r.param_key == "screen_size" and r.value_raw == "43 吋" for r in
        extract_table_params(table, get_registry().get("monitor"), page=1)))
    # 改前抽取器按（型号、字段、原值）排序的完整记录集合。
    # 此处冻结既有覆盖，不将其冒充金标；旧投影路径仍有已知边界。
    frozen = {
        "refrigerator_BCD-188WF2.pdf": (0, "4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945"),
        "refrigerator_BCD-215TC.pdf": (91, "6f4fcb8a53f78daf1d6271a08ad9d03443e9690faef780258b2097a72ae0a5d4"),
    }
    upload_frozen = {
        "refrigerator_BCD-188WF2.pdf": (53, "ccd2aa8c3f3eee76f21560a88af4f7efeb98237163111e92ab211d434d24c9a0"),
        "refrigerator_BCD-215TC.pdf": (91, "61c29f7424e9b9d300daf1393e4338dad980988f3093ec17211095f7133097b5"),
    }
    for filename in ("refrigerator_BCD-188WF2.pdf", "refrigerator_BCD-215TC.pdf"):
        path = ROOT / "data" / "raw" / "manuals" / filename
        # 真实样本缺失须明确失败，不能把跳过当成回归通过。
        check(f"{filename}: real fixture exists", path.is_file())
        with pymupdf.open(path) as doc:
            tables = extract_tables(doc[6], 7)
        star_rows = [row for table in tables for row in table.grid()
                     if "星级标志" in row[0]]
        check(f"{filename}: real graphic row located", bool(star_rows))
        check(f"{filename}: graphic values remain empty",
              all(not value.strip() for row in star_rows for value in row[1:]))
        records = [record for table in tables for record in
                   extract_table_params(table, cat, page=7)]
        check(f"{filename}: no manufactured star record",
              not any(record.param_key == "star_level" for record in records))
        values = sorted((r.model_normalized, r.param_key, r.value_raw) for r in records)
        digest = hashlib.sha256(json.dumps(values, ensure_ascii=False,
                               separators=(",", ":")).encode()).hexdigest()
        check(f"{filename}: complete legacy raw-record collection unchanged",
              (len(records), digest) == frozen[filename])
        if filename == "refrigerator_BCD-215TC.pdf":
            annual = [record for record in records if record.param_key == "annual_energy"]
            check("projection compatibility retains seven annual-energy records", len(annual) == 7)
    # 两份完整 PDF 实际经过上传入口；临时受控目录避免生产写入，
    # 并明确禁止云端与 PostgreSQL 调用。
    with tempfile.TemporaryDirectory(prefix="tclkb-cell-ownership-") as directory:
        upload_root = Path(directory).resolve()
        with patch.object(uploads, "UPLOAD_ROOT", upload_root), \
             patch("tclkb.serve.llm.chat", side_effect=AssertionError("cloud forbidden")), \
             patch("tclkb.storage.pg.connect", side_effect=AssertionError("database forbidden")):
            for filename in frozen:
                path = upload_root / filename
                shutil.copyfile(ROOT / "data/raw/manuals" / filename, path)
                doc = uploads.parse_upload(path, filename, "refrigerator")
                records = uploads.extract_upload(doc, path, "refrigerator", use_llm=False)
                check(f"{filename}: upload verified real models",
                      bool(doc.meta["upload"].get("verified_models")))
                check(f"{filename}: upload never invents graphic star value",
                      not any(r.param_key == "star_level" for r in records))
                facts = sorted((r.model_normalized, r.param_key, r.value_raw, r.page)
                               for r in records if r.param_key != "star_level")
                digest = hashlib.sha256(json.dumps(facts, ensure_ascii=False,
                                        separators=(",", ":")).encode()).hexdigest()
                check(f"{filename}: all other upload facts unchanged",
                      (len(facts), digest) == upload_frozen[filename])
                print(f"INFO {filename}: {len(records)} upload records, cloud disabled")
    print(f"{checks}/{checks} cell ownership checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
