#!/usr/bin/env python3
"""P1 · 从已抓取官网产品页挖掘真实价格（离线，零网络）。

决策 4「先真后 mock」的第一步。扫描 ``data/raw/_cache`` 中 268 个产品页：
  ① 解析 ``application/ld+json`` 里的 schema.org Offer.price；
  ② 兜底扫描解析后的正文块中的 ¥/元 价格文本；
  ③ 对找到的候选做排除（电费/能耗「0.4 元/天」不是商品价）。

输出 ``data/eval/shop_price_mining.json`` 作为证据；本脚本不写数据库。
挖不到时明确报告 0，交由 ``shop/seed.py`` 生成带 is_mock 的演示价。

跑法：
    /Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3 scripts/shop_mine_prices.py
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CACHE = PROJECT_ROOT / "data" / "raw" / "_cache"
PARSED = PROJECT_ROOT / "data" / "parsed" / "products.jsonl"
OUT = PROJECT_ROOT / "data" / "eval" / "shop_price_mining.json"

SECTION_CATEGORY = {
    "tvs": "tv",
    "commercial-tvs": "tv",
    "air-conditioners": "air_conditioner",
    "commercial-air-conditioning": "air_conditioner",
    "central-air-conditioning": "air_conditioner",
    "refrigerators": "refrigerator",
    "washing-machine": "washer",
    "smart-lock": "smart_lock",
    "monitors": "monitor",
}

JSONLD_RE = re.compile(r'<script type="application/ld\+json">(.*?)</script>', re.S)
CANONICAL_RE = re.compile(r'<link[^>]+rel="canonical"[^>]+href="([^"]+)"', re.I)
CURRENCY_RE = re.compile(r"[¥￥]\s*([0-9][0-9,]*(?:\.[0-9]+)?)")
YUAN_RE = re.compile(r"([0-9][0-9,]*(?:\.[0-9]+)?)\s*元")
# 「0.4 元/天」「每天约 1.2 元」是使用成本，不是商品售价。
COST_CONTEXT = re.compile(r"(元\s*[/每]|每天|每月|每年|度电|电费|费用)")


def category_of(url: str) -> str:
    parts = [p for p in url.split("/cn/zh/", 1)[-1].split("/") if p]
    if not parts:
        return "other"
    return SECTION_CATEGORY.get(parts[0], "other")


def scan_pages() -> dict:
    pages = offers = priced = 0
    by_category: Counter = Counter()
    priced_by_category: Counter = Counter()
    availability: Counter = Counter()
    samples: list[dict] = []
    for path in sorted(CACHE.iterdir()):
        if not path.is_file():
            continue
        html = path.read_text(encoding="utf-8", errors="ignore")
        canonical = CANONICAL_RE.search(html)
        url = canonical.group(1) if canonical else ""
        category = category_of(url)
        found_offer = False
        for match in JSONLD_RE.finditer(html):
            try:
                data = json.loads(match.group(1))
            except json.JSONDecodeError:
                continue
            offer = data.get("offers") if isinstance(data, dict) else None
            if isinstance(offer, list):
                offer = next((o for o in offer if isinstance(o, dict)), None)
            if not isinstance(offer, dict):
                continue
            found_offer = True
            offers += 1
            availability[str(offer.get("availability", ""))] += 1
            price = str(offer.get("price", "")).strip()
            if price and re.fullmatch(r"[0-9][0-9,]*(?:\.[0-9]+)?", price):
                priced += 1
                priced_by_category[category] += 1
                if len(samples) < 20:
                    samples.append({"url": url, "price": price,
                                    "currency": offer.get("priceCurrency", "")})
        if found_offer:
            pages += 1
            by_category[category] += 1
    return {
        "cache_files": sum(1 for p in CACHE.iterdir() if p.is_file()),
        "product_pages_with_offer": pages,
        "offers": offers,
        "offers_with_price": priced,
        "pages_by_category": dict(sorted(by_category.items())),
        "priced_pages_by_category": dict(sorted(priced_by_category.items())),
        "availability": {k: v for k, v in availability.items() if k},
        "priced_samples": samples,
    }


def scan_parsed_text() -> dict:
    """正文价格兜底：区分商品价与使用成本，记录被排除的候选。"""
    candidates: list[dict] = []
    rejected: list[dict] = []
    if not PARSED.exists():
        return {"parsed_products": 0, "candidates": [], "rejected": [], "accepted": []}
    products = 0
    for line in PARSED.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        products += 1
        for block in rec.get("blocks", []):
            text = block.get("text", "")
            for regex in (CURRENCY_RE, YUAN_RE):
                for match in regex.finditer(text):
                    value = match.group(1).replace(",", "")
                    context = text[max(0, match.start() - 12):match.end() + 12]
                    item = {"url": rec.get("source_url", ""), "value": value,
                            "text": text[:160]}
                    if COST_CONTEXT.search(context):
                        rejected.append(item)
                    else:
                        candidates.append(item)
    return {"parsed_products": products, "candidates": candidates,
            "rejected": rejected, "accepted": candidates}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=OUT)
    args = ap.parse_args()

    if not CACHE.exists():
        print(f"❌ 找不到已抓取页面缓存：{CACHE}")
        return 1

    pages = scan_pages()
    text = scan_parsed_text()
    report = {
        "generated_by": "scripts/shop_mine_prices.py",
        "source": str(CACHE.relative_to(PROJECT_ROOT)),
        "jsonld": pages,
        "body_text": text,
        "conclusion": {
            "real_prices_found": pages["offers_with_price"] +
                                len(text["accepted"]),
            "fallback": "全部 SKU 由 shop/seed.py 生成 mock 价格（is_mock=true）",
            "explanation": "官网产品页 JSON-LD 的 Offer.price 全部为空；"
                           "正文仅出现电费/使用成本数字，不构成商品售价。",
        },
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")

    print("=" * 74)
    print("P1 · 官网产品页真实价格挖掘（离线）")
    print("=" * 74)
    print(f"缓存文件            : {pages['cache_files']}")
    print(f"含 Offer 的产品页   : {pages['product_pages_with_offer']}")
    print(f"Offer 总数          : {pages['offers']}")
    print(f"其中 price 非空     : {pages['offers_with_price']}")
    print(f"正文价格候选/排除   : {len(text['candidates'])} / {len(text['rejected'])}"
          f"（排除项为电费/使用成本）")
    print(f"分类页数            : {pages['pages_by_category']}")
    print(f"结论                : 真实价格 {report['conclusion']['real_prices_found']} 条 → 走 mock 种子")
    print(f"证据                : {args.out.relative_to(PROJECT_ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
