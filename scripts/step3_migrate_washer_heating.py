#!/usr/bin/env python3
"""Migrate evidence-backed legacy washer power keys; dry-run unless --apply.

This does not re-extract numbers or add facts. It changes only parameter_key
when the stored source label explicitly says 洗涤加热功率, after checking the
registered physical PDF page. The complete original rows are backed up before
the transactional update. A second run is a no-op; target collisions abort.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "src"))
from tclkb.storage import pg


def compact(value: str) -> str:
    return re.sub(r"\s+", "", value)


def digest(rows) -> str:
    return hashlib.sha256(json.dumps(rows, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if pg.pg_info().database != "tcl_product":
        raise RuntimeError("This migration is limited to tcl_product")
    import pymupdf

    with pg.connect() as conn, conn.cursor() as cur:
        if args.apply:
            cur.execute("LOCK TABLE product_parameters IN SHARE ROW EXCLUSIVE MODE")
        else:
            conn.read_only = True
        cur.execute("SELECT count(*) FROM parameters WHERE category_id='washer' AND key='heating_power' AND value_type='number' AND unit='W' AND normalized_unit IN ('W','w')")
        if cur.fetchone()[0] != 1:
            raise RuntimeError("Sync the verified heating_power configuration first")
        cur.execute("SELECT row_to_json(pp) FROM product_parameters pp ORDER BY id")
        before = [r[0] for r in cur.fetchall()]
        cur.execute("""SELECT pp.id,p.model,d.source_path,pp.source_page,pp.value_raw,pp.source_excerpt,
                       EXISTS (SELECT 1 FROM product_parameters target
                               WHERE target.product_id=pp.product_id AND target.parameter_key='heating_power')
                       FROM product_parameters pp JOIN products p ON p.id=pp.product_id
                       LEFT JOIN documents d ON d.id=pp.source_doc_id
                       WHERE pp.category_id='washer' AND pp.parameter_key='power' ORDER BY pp.id""")
        selected = []
        skipped = []
        for record_id, model, source, page_no, raw, excerpt, collision in cur.fetchall():
            if not excerpt or "洗涤加热功率" not in compact(excerpt):
                skipped.append(record_id)
                continue
            if collision:
                raise RuntimeError(f"Target collision for record {record_id}; manual review required")
            if not source or not isinstance(page_no, int) or page_no < 1:
                raise RuntimeError(f"Missing source for record {record_id}")
            path = Path(source)
            if not path.is_absolute():
                path = PROJECT / path
            path = path.resolve()
            if not path.is_relative_to((PROJECT / "data").resolve()):
                raise RuntimeError(f"Source outside registered project data: record {record_id}")
            with pymupdf.open(path) as pdf:
                source_text = compact(pdf[page_no - 1].get_text())
            if "洗涤加热功率" not in source_text or compact(raw or "") not in source_text or compact(model) not in source_text:
                raise RuntimeError(f"Source page no longer matches record {record_id}")
            selected.append({"id": record_id, "model": model, "value_raw": raw,
                             "source_path": str(path.relative_to(PROJECT)), "page": page_no,
                             "from": "power", "to": "heating_power"})
        result = {"apply": args.apply, "changes": selected, "skipped_ids": skipped,
                  "count": len(before), "before_sha256": digest(before)}
        if args.apply and selected:
            directory = PROJECT / "data" / "backups" / ("washer-heating-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ"))
            directory.mkdir(parents=True, exist_ok=False)
            (directory / "before.json").write_text(json.dumps(before, ensure_ascii=False, indent=2))
            (directory / "plan.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
            for item in selected:
                cur.execute("UPDATE product_parameters SET parameter_key='heating_power' WHERE id=%s AND category_id='washer' AND parameter_key='power'", (item["id"],))
                if cur.rowcount != 1:
                    raise RuntimeError("Concurrent or unexpected row change")
            cur.execute("SELECT row_to_json(pp) FROM product_parameters pp ORDER BY id")
            after = [r[0] for r in cur.fetchall()]
            expected = [dict(row, parameter_key="heating_power") if row["id"] in {i["id"] for i in selected} else row for row in before]
            if after != expected:
                raise RuntimeError("A field other than the approved key changed; rolling back")
            result.update({"backup": str(directory.relative_to(PROJECT)), "after_sha256": digest(after),
                           "only_approved_keys_changed": True, "all_values_and_sources_preserved": True})
            (directory / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
        print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
