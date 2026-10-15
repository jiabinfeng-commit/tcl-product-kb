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
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from tclkb.ingest.fetcher import Fetcher, RobotsDenied  # noqa: E402

RAW = PROJECT_ROOT / "data" / "raw"
MANUAL_DIR = RAW / "manuals"
PARSED_DIR = PROJECT_ROOT / "data" / "parsed"
INDEX = RAW / "manuals_index.jsonl"
OUT = PARSED_DIR / "manuals.jsonl"
CACHE_DIR = RAW / "_cache"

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


def load_done(path: Path) -> set[str]:
    """已入语料的 source_path 集合（断点续跑 + 去重）。

    ⚠️ 这是补的一个真 bug：初版落盘用追加模式（mode="a"），
       但**不检查文档是否已在语料里**。跑了多轮之后，
       同一份说明书被写进去 2~3 次（实测 194 条里有 28 条是重复）。
       后果：下游建索引会把同一文档切两遍 → 检索出重复结果。

       注意 step2_ingest.py 是有 load_done() 的，step2d 漏了 ——
       **同一个项目里两个脚本，一个做了去重一个没做，这就是隐患。**
    """
    if not path.exists():
        return set()
    done: set[str] = set()
    for line in path.open(encoding="utf-8"):
        try:
            d = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        sp = d.get("source_path") or ""
        if sp:
            done.add(sp)
    return done


def load_index() -> list[dict]:
    rows = []
    for line in INDEX.open(encoding="utf-8"):
        d = json.loads(line)
        u = d.get("url") or ""
        if not u.lower().endswith(".pdf") or not valid_url(u) or not d.get("model"):
            continue
        rows.append(d)
    return rows


def download(fetcher: Fetcher, url: str, dest: Path) -> tuple[bool, str]:
    """下载 PDF。返回 (成功?, 失败原因)。

    ⚠️ 修补记录：初版这里是裸 urllib.request.urlopen —— 绕过 Fetcher，
       丢了 robots 检查 / 单调时钟限速 / 重试三项，且失败只 return False
       不记原因（调用方只能笼统记「下载失败」，无法排查）。
       fetcher.py 的 docstring 写明「所有下载都走这里，不允许业务代码
       自己发请求」，step2d 是违反者之一。

    为什么不落 Fetcher 磁盘缓存：PDF 单文件 ~3.5MB，dest 本身就是缓存
    （已存在且 >1024B 就跳过），再存一份 sha256 缓存等于翻倍占盘。
    robots / 限速 / 重试照常生效（use_cache=False 只关缓存）。
    """
    if dest.exists() and dest.stat().st_size > 1024:
        return True, ""
    try:
        r = fetcher.get(url, use_cache=False)
    except RobotsDenied as e:
        return False, f"robots拒绝: {e}"
    if not r.ok:
        return False, r.error or "未知错误"
    try:
        dest.write_bytes(r.content)
    except Exception as e:  # noqa: BLE001
        return False, f"写盘失败: {type(e).__name__}: {e}"
    return dest.stat().st_size > 1024, ""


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

    # ★ 已入库去重：语料里有的文档不再重复解析
    done_paths = load_done(OUT)
    print(f"\n语料已有 {len(done_paths)} 份文档（将跳过）")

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

    # 合规抓取器：robots 检查 + 限速 + 重试（见 fetcher.py docstring：
    # 「所有下载都走这里，不允许业务代码自己发请求」）
    fetcher = Fetcher(cache_dir=CACHE_DIR, delay=args.delay, timeout=120)

    stats: Counter = Counter()
    failures: list[tuple[str, str]] = []
    out_records: list[dict] = []

    for cat, chain, items in plan:
        print(f"{LINE}\n【{cat}】{chain} 链路\n{LINE}")

        for i, d in enumerate(items, 1):
            model = d["model"]
            fn = MANUAL_DIR / f"{cat}_{safe_name(model)}.pdf"
            tag = f"  [{i}/{len(items)}] {model[:26]:<28}"

            # 已在语料里 → 跳过（避免重复入库）
            if str(fn) in done_paths:
                stats["跳过(已入库)"] += 1
                continue

            ok, why = download(fetcher, d["url"], fn)
            if not ok:
                stats["下载失败"] += 1
                failures.append((model, why))
                print(f"{tag}✗ {why}")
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
