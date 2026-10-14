#!/usr/bin/env python3
"""
Step 3 · 说明书语料构建（两条链路编排）。

链路选择逻辑
------------
    探测 PDF 文字密度
      ├─ 文本充足  → 文字链路（pdf_parser）    快、准、保留页码
      └─ 文本稀少  → OCR 链路（ocr.py）        慢、有识别误差、但能救扫描版

这个分流是**抽样实测逼出来的设计**：
    35 份抽样里 34% 是扫描版，且集中在冰箱（4/5）和门锁（3/5）。
    如果不分流，要么冰箱/门锁全丢，要么全走 OCR（浪费 3 倍时间在有文本的 PDF 上）。

用法
----
    # 文字链路：电视/空调/洗衣机
    python scripts/step3_build_corpus.py --categories tv,air_conditioner,washer --per-category 12

    # OCR 链路：冰箱/门锁
    python scripts/step3_build_corpus.py --categories refrigerator,smart_lock --per-category 6

    # 两条一起
    python scripts/step3_build_corpus.py --all --per-category 8

产出
----
    data/parsed/manuals.jsonl   一行一份说明书的 UIF
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

RAW = PROJECT_ROOT / "data" / "raw"
MANUAL_DIR = RAW / "manuals"
PARSED_DIR = PROJECT_ROOT / "data" / "parsed"
INDEX = RAW / "manuals_index.jsonl"
OUT = PARSED_DIR / "manuals.jsonl"

HDR = {"User-Agent": "TCLProductKB/0.3 (learning project)"}

TEXT_CATEGORIES = {"tv", "air_conditioner", "washer", "monitor"}
OCR_CATEGORIES = {"refrigerator", "smart_lock"}

LINE = "=" * 70


def safe_name(model: str) -> str:
    return re.sub(r"[^0-9A-Za-z._-]", "_", model)[:40] or "unnamed"


def valid_url(url: str) -> bool:
    from urllib.parse import urlparse
    try:
        p = urlparse(url)
    except Exception:  # noqa: BLE001
        return False
    if not p.netloc or not p.path or p.path == "/":
        return False
    return not any(c in p.netloc for c in "()（）")


def load_index() -> list[dict]:
    rows = []
    for line in INDEX.open(encoding="utf-8"):
        d = json.loads(line)
        u = d.get("url") or ""
        if not u.lower().endswith(".pdf") or not valid_url(u) or not d.get("model"):
            continue
        rows.append(d)
    return rows


def download(url: str, dest: Path, timeout: int = 90) -> bool:
    if dest.exists() and dest.stat().st_size > 1024:
        return True
    try:
        req = urllib.request.Request(url, headers=HDR)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            dest.write_bytes(r.read())
        return dest.stat().st_size > 1024
    except Exception:  # noqa: BLE001
        return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--categories", default="")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--per-category", type=int, default=8)
    ap.add_argument("--delay", type=float, default=0.8)
    ap.add_argument("--ocr-dpi", type=int, default=200)
    ap.add_argument("--ocr-max-pages", type=int, default=30)
    args = ap.parse_args()

    print(f"\n{'#' * 70}\n#  Step 3 · 构建说明书语料（文字链路 + OCR 链路）\n{'#' * 70}\n")

    if not INDEX.exists():
        print("❌ 没有索引，先跑 scripts/step2b_manual_api.py")
        return 1

    rows = load_index()
    print(f"索引可用 PDF：{len(rows)} 份")

    cats = set()
    if args.all:
        cats = TEXT_CATEGORIES | OCR_CATEGORIES
    elif args.categories:
        cats = {c.strip() for c in args.categories.split(",") if c.strip()}
    else:
        cats = TEXT_CATEGORIES | OCR_CATEGORIES

    by_cat: dict[str, list[dict]] = defaultdict(list)
    for d in rows:
        c = d.get("category_id") or "(未映射)"
        if c in cats:
            by_cat[c].append(d)

    MANUAL_DIR.mkdir(parents=True, exist_ok=True)
    PARSED_DIR.mkdir(parents=True, exist_ok=True)

    plan = []
    for c in sorted(by_cat):
        chain = "ocr" if c in OCR_CATEGORIES else "text"
        items = by_cat[c][: args.per_category]
        plan.append((c, chain, items))
        print(f"  {c:<16}{chain:<6}{len(items):>4} 份（该品类共 {len(by_cat[c])}）")

    total = sum(len(p[2]) for p in plan)
    print(f"\n合计 {total} 份，开始处理\n")

    # ---------- 导入解析器（文字链路不需要 OCR 引擎，延迟导入省时间）----------
    from tclkb.ingest.pdf_parser import parse_pdf, probe_pdf

    stats: Counter = Counter()
    failures: list[tuple[str, str]] = []
    out_records: list[dict] = []

    for cat, chain, items in plan:
        print(f"{LINE}\n【{cat}】{chain} 链路\n{LINE}")

        for i, d in enumerate(items, 1):
            model = d["model"]
            fn = MANUAL_DIR / f"{cat}_{safe_name(model)}.pdf"
            tag = f"  [{i}/{len(items)}] {model[:26]:<28}"

            if not download(d["url"], fn):
                stats["下载失败"] += 1
                failures.append((model, "下载失败"))
                print(f"{tag}✗ 下载失败")
                time.sleep(args.delay)
                continue

            size_kb = fn.stat().st_size // 1024

            if chain == "text":
                doc, q = parse_pdf(fn, source_url=d["url"], category_id=cat, model=model)
                if doc is None:
                    # 文字链路失败 → 自动降级到 OCR（这是分流的兜底）
                    print(f"{tag}{size_kb:>7}KB  {q.pages:>3}页  文字不足({q.verdict}) → 降级 OCR")
                    chain_used = "ocr"
                else:
                    chain_used = "text"
            else:
                doc, chain_used = None, "ocr"

            if doc is None and chain_used == "ocr":
                from tclkb.ingest.ocr import ocr_pdf
                doc, ores = ocr_pdf(
                    fn, source_url=d["url"], category_id=cat, model=model,
                    dpi=args.ocr_dpi, max_pages=args.ocr_max_pages,
                )
                if doc is None:
                    stats["OCR失败"] += 1
                    failures.append((model, f"OCR失败: {ores.error[:40]}"))
                    print(f"{tag}{size_kb:>7}KB  ✗ OCR 失败 {ores.error[:40]}")
                    time.sleep(args.delay)
                    continue
                doc.meta["ocr_lines"] = ores.total_lines

            stats["入库"] += 1
            doc.meta["chain"] = chain_used
            doc.meta["model"] = model
            doc.meta["size_kb"] = size_kb
            doc.meta["api_category"] = d.get("api_category")
            doc.meta["protype_id"] = d.get("protype_id")
            out_records.append(doc.to_dict())

            kv = sum(1 for b in doc.blocks if b.kind.value == "kv")
            print(f"{tag}{size_kb:>7}KB  {len(doc.blocks):>4}块 {doc.char_count:>6}字 "
                  f"KV{kv:>3}  [{chain_used}]")
            time.sleep(args.delay)

    # ---------- 落盘 ----------
    if out_records:
        mode = "a" if OUT.exists() else "w"
        with OUT.open(mode, encoding="utf-8") as f:
            for r in out_records:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

    # ---------- 汇总 ----------
    print(f"\n{LINE}\n构建结果\n{LINE}")
    for k, v in stats.most_common():
        print(f"  {k:<10}{v:>5}")

    all_rows = []
    if OUT.exists():
        for line in OUT.open(encoding="utf-8"):
            all_rows.append(json.loads(line))
    print(f"\n累计入库：{len(all_rows)} 份 / {sum(r['char_count'] for r in all_rows):,} 字")

    if all_rows:
        print(f"\n按链路：{dict(Counter(r['meta'].get('chain') for r in all_rows))}")
        print(f"按品类：{dict(Counter(r.get('category_id') or '(未映射)' for r in all_rows).most_common())}")
        print(f"带规格章节：{sum(1 for r in all_rows if 'spec' in (r['meta'].get('sections') or []))}")
        print(f"带故障章节：{sum(1 for r in all_rows if 'fault' in (r['meta'].get('sections') or []))}")
        kv_total = sum(1 for r in all_rows for b in r["blocks"] if b.get("kind") == "kv")
        print(f"键值对总数：{kv_total}")

    if failures:
        print(f"\n失败 {len(failures)} 个（前 10）：")
        for m, why in failures[:10]:
            print(f"  {m[:30]:<32}{why}")

    print(f"\n输出 → {OUT.relative_to(PROJECT_ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
