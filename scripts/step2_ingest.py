#!/usr/bin/env python3
"""
Step 2 · 批量入库：把 sitemap 里的页面真正抓下来 → 解析成 UIF → 落盘。

跑法：
    /opt/miniconda3/bin/python3 scripts/step2_ingest.py --only blog
    /opt/miniconda3/bin/python3 scripts/step2_ingest.py --only blog --limit 10
    /opt/miniconda3/bin/python3 scripts/step2_ingest.py --only products --limit 20
    /opt/miniconda3/bin/python3 scripts/step2_ingest.py --all

产出：
    data/raw/_cache/        原始 HTML（缓存，重跑不重抓）
    data/parsed/*.jsonl     解析后的 UIF，一行一篇
    data/parsed/_index.json 汇总统计

设计要点：
    · 断点续跑：已解析过的 URL 直接跳过（靠 jsonl 里的 source_url 去重）
    · 失败不中断：单篇失败记下来继续，最后统一汇报
    · 可用性过滤：正文太短的（JS 空壳页/404）标记为不可用，不入库
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from tclkb.ingest.fetcher import Fetcher, RobotsDenied          # noqa: E402
from tclkb.ingest.html_parser import parse_html                  # noqa: E402
from tclkb.ingest.sitemap import (                               # noqa: E402
    category_of, doc_type_of, load_sitemap_file,
)

SITEMAP = PROJECT_ROOT / "data" / "raw" / "_sitemap.xml"
CACHE = PROJECT_ROOT / "data" / "raw" / "_cache"
OUT_DIR = PROJECT_ROOT / "data" / "parsed"

LINE = "=" * 70


def section(t: str) -> None:
    print(f"\n{LINE}\n{t}\n{LINE}")


def pick(entries: list, only: str) -> list:
    """按类型挑要抓的页面。

    ⚠️ 一个实测踩到的坑：sitemap 里 URL 层级不同，含义不同 ——
        /cn/zh/blog              → 栏目首页（列表页，不是文章）
        /cn/zh/blog/guides       → 子栏目首页（还是列表页）
        /cn/zh/blog/guides/xxx   → 真正的文章  ← 只要这个
    区分方法：`slug != sub` 说明 URL 在子栏目下还有一层，才是文章。
    不区分的话会混进一堆列表页，它们没有唯一 h1，去壳失效，
    正文里全是导航噪音。
    """
    if only == "blog":
        return [
            e for e in entries
            if e.section == "blog" and e.sub and e.slug and e.slug != e.sub
        ]
    if only == "products":
        return [e for e in entries if category_of(e) and e.sub and e.sub != "compare"]
    if only == "all":
        return [
            e for e in entries
            if e.slug and e.sub != "compare" and e.slug != e.sub
        ]
    return [
        e for e in entries
        if e.slug and e.sub != "compare" and e.slug != e.sub
        and (e.section == "blog" or category_of(e))
    ]


def load_done(path: Path) -> set[str]:
    """已解析过的 URL（断点续跑用）。"""
    done: set[str] = set()
    if not path.exists():
        return done
    with path.open(encoding="utf-8") as f:
        for line in f:
            try:
                done.add(json.loads(line)["source_url"])
            except Exception:  # noqa: BLE001
                continue
    return done


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="all",
                    choices=["blog", "products", "all"])
    ap.add_argument("--limit", type=int, default=0, help="每个分区最多抓几个（0=不限）")
    ap.add_argument("--delay", type=float, default=1.5)
    ap.add_argument("--min-chars", type=int, default=300)
    args = ap.parse_args()

    print(f"\n{'#' * 70}\n#  Step 2 · 批量入库（抓取 → 解析 → 落盘）\n{'#' * 70}")

    if not SITEMAP.exists():
        print(f"❌ 找不到 sitemap: {SITEMAP}\n   先跑 scripts/step2_harvest.py")
        return 1

    entries = load_sitemap_file(SITEMAP)
    targets = pick(entries, args.only)
    if args.limit:
        by_sec: dict[str, int] = {}
        kept = []
        for e in targets:
            n = by_sec.get(e.section, 0)
            if n < args.limit:
                kept.append(e)
                by_sec[e.section] = n + 1
        targets = kept

    print(f"待抓取：{len(targets)} 个页面")
    print(f"  分区分布：{dict(Counter(e.section for e in targets))}")

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out_file = OUT_DIR / f"{args.only}.jsonl"
    done = load_done(out_file)
    print(f"  已完成（跳过）：{len(done)}")

    todo = [e for e in targets if e.url not in done]
    if not todo:
        print("\n✅ 全部已完成，无需重抓")
        return 0
    print(f"  本次待处理：{len(todo)}")

    fetcher = Fetcher(cache_dir=CACHE, delay=args.delay)
    stats: Counter = Counter()
    failures: list[tuple[str, str]] = []

    section(f"开始抓取（间隔 {args.delay}s，预计 "
            f"{len(todo) * args.delay / 60:.1f} 分钟）")

    with out_file.open("a", encoding="utf-8") as fout:
        for i, e in enumerate(todo, 1):
            try:
                r = fetcher.get(e.url)
            except RobotsDenied:
                stats["robots拒绝"] += 1
                failures.append((e.url, "robots 拒绝"))
                continue

            if not r.ok:
                stats["抓取失败"] += 1
                failures.append((e.url, r.error))
                continue

            # ⚠️ 修补记录：初版这个 try 只包住 fetcher.get()，
            #    parse_html 和写盘都在 try 外 —— 单篇解析异常会中断整批。
            #    step2d 的同类链路做了「文字链路失败降级 OCR」的兜底，
            #    两个脚本两套健壮性标准。现在统一：单篇失败记下来继续。
            try:
                doc = parse_html(
                    r.text,
                    source_url=e.url,
                    doc_type=doc_type_of(e),
                    category_id=category_of(e),
                    site_section=f"{e.section}/{e.sub}".strip("/"),
                    min_chars=args.min_chars,
                )

                if not doc.is_usable(args.min_chars):
                    stats["正文过短"] += 1
                    failures.append((e.url, f"仅 {doc.char_count} 字"))
                    continue

                fout.write(json.dumps(doc.to_dict(), ensure_ascii=False) + "\n")
                fout.flush()
                stats["入库"] += 1
            except Exception as e:  # noqa: BLE001
                stats["解析异常"] += 1
                failures.append((e.url, f"{type(e).__name__}: {e}"))
                continue

            if i % 10 == 0 or i == len(todo):
                print(f"  [{i}/{len(todo)}] 入库 {stats['入库']} | "
                      f"失败 {stats['抓取失败']} | 过短 {stats['正文过短']}")

    print(f"\n抓取统计：{fetcher.summary()}")

    # ---------- 汇总 ----------
    section("入库结果")
    for k, v in stats.most_common():
        print(f"  {k:<10}{v:>5}")

    all_docs = []
    with out_file.open(encoding="utf-8") as f:
        for line in f:
            all_docs.append(json.loads(line))

    if all_docs:
        print(f"\n累计入库 {len(all_docs)} 篇")
        print(f"  总字数：{sum(d['char_count'] for d in all_docs):,}")
        print(f"  平均字数：{sum(d['char_count'] for d in all_docs) // len(all_docs)}")
        by_type = Counter(d["doc_type"] for d in all_docs)
        print(f"  文档类型：{dict(by_type)}")
        by_sec = Counter(d["site_section"] for d in all_docs)
        print(f"  来源分区（前 8）：{dict(by_sec.most_common(8))}")

    if failures:
        print(f"\n未入库 {len(failures)} 个（前 10）：")
        for u, why in failures[:10]:
            print(f"  [{why}] {u.replace('https://www.tcl.com/cn/zh/', '')}")

    index = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "only": args.only,
        "total": len(all_docs),
        "total_chars": sum(d["char_count"] for d in all_docs),
        "doc_types": dict(Counter(d["doc_type"] for d in all_docs)),
        "sections": dict(Counter(d["site_section"] for d in all_docs)),
        "failures": [{"url": u, "reason": w} for u, w in failures],
    }
    (OUT_DIR / "_index.json").write_text(
        json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"\n索引 → {OUT_DIR.relative_to(PROJECT_ROOT)}/_index.json")
    print(f"正文 → {out_file.relative_to(PROJECT_ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
