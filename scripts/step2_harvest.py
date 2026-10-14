#!/usr/bin/env python3
"""
Step 2 · 数据源发现 + 真实型号收割。

跑法：
    /opt/miniconda3/bin/python3 scripts/step2_harvest.py            # 用缓存/本地 sitemap
    /opt/miniconda3/bin/python3 scripts/step2_harvest.py --fetch 6  # 每个品类抓 6 个页面取面包屑

它做四件事：
    1. 读 sitemap，把所有 URL 按品类归类（数据源盘点）
    2. 从 URL slug 收割型号候选
    3. 【可选】抓产品页，从 JSON-LD 面包屑取**权威**型号
    4. **用真实型号回头检验 Step 1 的正则** —— 这是本轮的重点
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from tclkb.config.loader import get_registry                          # noqa: E402
from tclkb.ingest.fetcher import Fetcher, RobotsDenied                 # noqa: E402
from tclkb.ingest.sitemap import (                                     # noqa: E402
    SECTION_TO_CATEGORY, category_of, doc_type_of,
    load_sitemap_file, model_from_breadcrumb, model_from_slug, parse_sitemap,
)
from tclkb.ingest.uif import ParsedDoc                                 # noqa: E402
from tclkb.ingest.html_parser import parse_html                        # noqa: E402

SITEMAP_URL = "https://www.tcl.com/cn/zh/sitemap.xml"
SITEMAP_CACHE = PROJECT_ROOT / "data" / "raw" / "_sitemap.xml"
REPORT_PATH = PROJECT_ROOT / "data" / "extracted" / "model_harvest.json"

LINE = "=" * 70
SUB = "-" * 70


def section(t: str) -> None:
    print(f"\n{LINE}\n{t}\n{LINE}")


# ============================================================
# 1. 数据源盘点
# ============================================================

def load_entries(fetcher: Fetcher, refresh: bool) -> list:
    if refresh or not SITEMAP_CACHE.exists():
        SITEMAP_CACHE.parent.mkdir(parents=True, exist_ok=True)
        r = fetcher.get(SITEMAP_URL, use_cache=False)
        if not r.ok:
            print(f"❌ sitemap 抓取失败: {r.error}")
            return []
        SITEMAP_CACHE.write_bytes(r.content)
        print(f"sitemap 已更新 → {SITEMAP_CACHE.relative_to(PROJECT_ROOT)}"
              f"（{len(r.content)} 字节）")
    else:
        print(f"sitemap 用本地缓存 → {SITEMAP_CACHE.relative_to(PROJECT_ROOT)}")
    return load_sitemap_file(SITEMAP_CACHE)


def step1_inventory(entries: list) -> dict[str, list]:
    section("① 数据源盘点（按品类归类）")

    by_cat: dict[str, list] = defaultdict(list)
    by_section: Counter = Counter()
    for e in entries:
        by_section[e.section] += 1
        c = category_of(e)
        if c:
            by_cat[c].append(e)

    reg = get_registry()
    print(f"sitemap 共 {len(entries)} 条 URL\n")
    print(f"{'品类':<16}{'配置名':<10}{'产品页':>7}{'占本平台':>9}")
    print(SUB)
    total = 0
    for cid in reg.ids:
        n = len(by_cat.get(cid, []))
        total += n
        print(f"{cid:<16}{reg.get(cid).name:<10}{n:>7}{'':>9}")
    print(SUB)
    print(f"{'合计':<16}{'':<10}{total:>7}")

    print(f"\n站点一级分区分布（前 12，含非本平台内容）：")
    for s, n in by_section.most_common(12):
        mark = f"  → {SECTION_TO_CATEGORY[s]}" if s in SECTION_TO_CATEGORY else ""
        print(f"  {s:<32}{n:>4}{mark}")

    blog = [e for e in entries if e.section == "blog"]
    print(f"\n📄 文档类语料（blog 区）：{len(blog)} 篇")
    for sub, n in Counter(e.sub for e in blog).most_common():
        print(f"     blog/{sub:<12}{n:>3}")

    return by_cat


# ============================================================
# 2+3. 型号收割
# ============================================================

def step2_harvest(entries: list, by_cat: dict, fetcher: Fetcher,
                  per_cat: int, do_fetch: bool) -> dict:
    section("② 型号收割")

    # ---- slug 收割（快，不联网） ----
    slug_hits: dict[str, list] = defaultdict(list)
    for cid, es in by_cat.items():
        for e in es:
            if e.sub in ("compare", "") :
                continue
            c = model_from_slug(e.slug, e.section, e.url)
            if c:
                slug_hits[cid].append(c)

    print("【A】从 URL slug 收割（不联网）")
    for cid in sorted(slug_hits):
        got = slug_hits[cid]
        print(f"  {cid:<16}{len(got):>3} 个  样例: "
              f"{', '.join(g.raw for g in got[:6])}")

    # ---- 面包屑收割（准，要联网） ----
    crumb_hits: dict[str, list] = defaultdict(list)
    if do_fetch:
        print(f"\n【B】抓产品页取权威型号（每品类 {per_cat} 个，会限速）")
        for cid in sorted(by_cat):
            pages = [e for e in by_cat[cid] if e.sub not in ("compare", "")]
            for e in pages[:per_cat]:
                try:
                    r = fetcher.get(e.url)
                except RobotsDenied:
                    print(f"    [robots 拒绝] {e.url}")
                    continue
                if not r.ok:
                    print(f"    [失败 {r.error}] {e.url}")
                    continue
                c = model_from_breadcrumb(r.text, e.url, e.section)
                if c:
                    crumb_hits[cid].append(c)
            got = crumb_hits.get(cid, [])
            print(f"  {cid:<16}{len(got):>3} 个  权威型号: "
                  f"{', '.join(g.raw for g in got)}")
        print(f"\n  {fetcher.summary()}")
    else:
        print("\n【B】跳过（未加 --fetch）")

    return {"slug": slug_hits, "breadcrumb": crumb_hits}


# ============================================================
# 4. 用真实型号检验 Step 1 的正则
# ============================================================

def step3_validate_regex(harvest: dict, by_cat: dict) -> dict:
    section("③ 用真实型号检验 Step 1 的正则（本轮重点）")

    reg = get_registry()
    report: dict = {}

    # 真实型号集合：优先用面包屑（权威），没有则用 slug
    truth: dict[str, set[str]] = {}
    for cid in set(list(harvest["breadcrumb"]) + list(harvest["slug"])):
        crumbs = {c.normalized for c in harvest["breadcrumb"].get(cid, [])}
        slugs = {c.normalized for c in harvest["slug"].get(cid, [])}
        truth[cid] = crumbs or slugs

    print(f"{'品类':<16}{'真实型号数':>9}{'规则命中':>9}{'漏报':>7}{'误报':>7}{'结果':>8}")
    print(SUB)

    for cid in reg.ids:
        samples = sorted(truth.get(cid, set()))
        if not samples:
            print(f"{cid:<16}{'—':>9}{'—':>9}{'—':>7}{'—':>7}{'无样本':>8}")
            continue

        cat = reg.get(cid)
        patterns = [re.compile(p.regex, re.I) for p in cat.model_patterns]

        # 漏报：真实型号里，没有任何规则能命中
        missed = []
        for s in samples:
            if not any(p.search(s) for p in patterns):
                missed.append(s)

        # 误报：本品类以外的真实型号，被本品类规则命中（跨品类冲突）
        crossed = []
        for other_cid, others in truth.items():
            if other_cid == cid:
                continue
            for s in others:
                if any(p.search(s) for p in patterns):
                    crossed.append(f"{s}({other_cid})")

        ok = not missed and not crossed
        status = "✅" if ok else "⚠️"
        print(f"{cid:<16}{len(samples):>9}{len(samples)-len(missed):>9}"
              f"{len(missed):>7}{len(crossed):>7}{status:>8}")

        report[cid] = {
            "samples": samples,
            "missed": missed,
            "cross_category": sorted(set(crossed))[:20],
        }

    print(f"\n{SUB}\n漏报明细（真实型号匹配不上正则）：")
    for cid, r in report.items():
        if r["missed"]:
            print(f"  [{cid}] {r['missed'][:15]}")
    print(f"\n跨品类冲突（被别的品类正则误吞）：")
    for cid, r in report.items():
        if r["cross_category"]:
            print(f"  [{cid}] {r['cross_category'][:12]}")

    return report


# ============================================================
# main
# ============================================================

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fetch", type=int, default=0,
                    help="每个品类抓几个页面取权威型号（0=不抓）")
    ap.add_argument("--refresh", action="store_true", help="强制重新抓 sitemap")
    ap.add_argument("--delay", type=float, default=1.5, help="请求间隔秒")
    args = ap.parse_args()

    print(f"\n{'#' * 70}\n#  Step 2 · 数据源发现 + 真实型号收割\n{'#' * 70}")

    fetcher = Fetcher(
        cache_dir=PROJECT_ROOT / "data" / "raw" / "_cache",
        delay=args.delay,
    )

    entries = load_entries(fetcher, args.refresh)
    if not entries:
        return 1

    by_cat = step1_inventory(entries)
    harvest = step2_harvest(entries, by_cat, fetcher, args.fetch, args.fetch > 0)
    report = step3_validate_regex(harvest, by_cat)

    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(
        json.dumps(
            {
                "truth": {k: sorted(v) for k, v in
                          {c: {x.normalized for x in harvest["breadcrumb"].get(c, [])}
                              or {x.normalized for x in harvest["slug"].get(c, [])}
                           for c in set(list(harvest["breadcrumb"]) + list(harvest["slug"]))}
                          .items() if v},
                "validation": report,
            },
            ensure_ascii=False, indent=2,
        ),
        encoding="utf-8",
    )
    print(f"\n报告已存 → {REPORT_PATH.relative_to(PROJECT_ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
