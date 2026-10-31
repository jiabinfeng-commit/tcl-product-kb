#!/usr/bin/env python3
"""商城扩容 · 从 TCL 官网产品页导入「目前在售」产品信息（离线，零网络）。

为什么要这个脚本
----------------
商城此前只有 56 个型号，全部来自说明书 PDF，且多为老型号；
官网在售的新系列（X11G / Q10K / T7G / R491P8-U …）根本没进库。

数据来源（两层，均已在本机）
  · data/parsed/products.jsonl —— 268 个官网产品页的解析结果（标题 + 正文块）
  · data/raw/_cache/*          —— 同批页面原始 HTML（取 JSON-LD 面包屑里的官方型号名）
  2026-10-31 已核对线上 sitemap：936 条 URL 与本地缓存 932 条对比，产品页新增/下线均为 0，
  所以缓存就是当前在售清单，不必联网重抓。

只做一件事：补产品信息
--------------------
  · 写 products（型号 / 系列 / 尺寸 / status=on_sale / extra.source_url）
  · 写 product_parameters（只抽页面上写得极明确的少数参数，带 source_excerpt 溯源）
  · 不碰 documents、不建索引、不动价格与前端
已存在的型号一律跳过（ON CONFLICT DO NOTHING 语义），不会覆盖说明书来的数据。

型号怎么定（避免「编型号」）
--------------------------
  ① 官网 JSON-LD 面包屑里的官方型号名（最权威）
  ② 标题里的型号（复用 tclkb.normalize.model.resolve）
  ③ URL slug（官网自己标的；冰箱/洗衣机 slug 比面包屑更完整，如 g100p2-di → G100P2-DI）
  取三者中「归一化后包含其它写法」的最长候选；无法相互包含时取最长。
  空调挂机/柜机页（slug 形如 35gw-yp7cab1）按 TCL 命名规则补 KFR- 前缀与 +B1 后缀重建，
  做不到精确形态就跳过，不猜。

跑法：
    /Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3 scripts/shop_import_web_products.py --dry-run
    ... scripts/shop_import_web_products.py            # 真写库
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

PARSED = PROJECT_ROOT / "data" / "parsed" / "products.jsonl"
CACHE = PROJECT_ROOT / "data" / "raw" / "_cache"

# 官网分区 → 本项目 6 个品类（monitors 官网无分区，保持说明书来源）
SECTION_TO_CATEGORY = {
    "tvs": "tv",
    "commercial-tvs": "tv",
    "refrigerators": "refrigerator",
    "washing-machine": "washer",
    "air-conditioners": "air_conditioner",
    "commercial-air-conditioning": "air_conditioner",
    "central-air-conditioning": "air_conditioner",
    "smart-lock": "smart_lock",
    "monitors": "monitor",
}

SIZE_PREFIX = re.compile(r"^(\d{2,3})\s*(?:-?\s*inch|寸)\s*-?", re.I)
BRAND_PREFIX = re.compile(r"^(?:TCL|tcl|ＴＣＬ)\s*[-：:]?\s*", re.I)
MARKETING_SUFFIX = re.compile(r"[-_](set|kit|bundle)$", re.I)
AIR_CON_SLUG = re.compile(r"^(?:kfr-)?(\d{2})(gw|lw|qw)-([a-z0-9]+?)-?(b\d+)$", re.I)
LDJSON = re.compile(r'<script type="application/ld\+json">(.*?)</script>', re.S)

# 只抽「页面上写死了」的参数；宁缺勿编。
# key 必须来自各品类参数字典（parameters 表），否则详情页会显示裸 key。
PARAM_RULES: dict[str, list[tuple[str, re.Pattern, str]]] = {
    "tv": [
        ("panel_type", re.compile(r"(QD-Mini\s*LED|Mini\s*LED|QLED|OLED)"), "text"),
        ("backlight_zones", re.compile(r"(\d{2,5})\s*(?:级|个)?\s*(?:背光)?分区"), "number"),
        ("resolution", re.compile(r"(3840\s*[×xX]\s*2160|7680\s*[×xX]\s*4320|4K|8K)"), "text"),
        ("refresh_rate", re.compile(r"(?:全通道|原生|屏幕|最高|支持)\s*(?:最高)?\s*(\d{2,3})\s*Hz"
                                    r"|(\d{2,3})\s*Hz"), "hz"),
        ("hdmi_version", re.compile(r"HDMI\s*(\d\.\d)"), "text"),
    ],
    "refrigerator": [
        ("door_structure", re.compile(r"(十字四门|十字对开门|法式多门|对开门|双门|三门|两门)"), "text"),
        ("cooling_type", re.compile(r"(风冷无霜|风冷|直冷|混冷)"), "text"),
        ("inverter", re.compile(r"(变频|定频)"), "text"),
    ],
    "washer": [
        ("capacity", re.compile(r"(\d{1,2})\s*(?:KG|kg|公斤)\s*(?:洗烘一体|洗烘|洗涤|容量|变频|直驱)?"), "kg"),
        ("motor_type", re.compile(r"(直驱变频|变频直驱|BLDC\s*变频|直驱电机|直驱)"), "text"),
    ],
    "smart_lock": [
        ("unlock_methods", re.compile(r"(指纹|人脸|密码|NFC|指静脉|掌静脉|钥匙|刷卡|App)"), "multi"),
    ],
    "air_conditioner": [
        ("cooling_capacity", re.compile(r"(\d(?:\.\d)?)\s*(?:匹|P)(?![A-Za-z0-9])"), "text"),
        ("energy_level", re.compile(r"(新?一级能效|二级能效|三级能效)"), "text"),
    ],
}
NUM_RE = re.compile(r"-?\d+(?:\.\d+)?")


def section_and_slug(url: str) -> tuple[str, str]:
    tail = url.split("/cn/zh/", 1)[-1]
    section, _, slug = tail.partition("/")
    return section, slug


def category_of(url: str) -> str | None:
    return SECTION_TO_CATEGORY.get(section_and_slug(url)[0])


def clean_model(s: str) -> str:
    s = s.replace("\u00a0", " ").strip()
    s = BRAND_PREFIX.sub("", s)
    s = SIZE_PREFIX.sub("", s)
    s = MARKETING_SUFFIX.sub("", s)
    return re.sub(r"\s+", " ", s).strip()


def norm(s: str) -> str:
    return re.sub(r"[^0-9A-Za-z]", "", s).upper()


def split_size(model: str) -> tuple[str | None, str | None]:
    """电视/显示器型号是「尺寸+系列」结构：98X11G → ('98', 'X11G')。"""
    m = re.match(r"^(\d{2,3})(?=[A-Za-z])", model)
    if not m:
        return None, model or None
    return m.group(1), model[m.end():] or None


def pick_model(cands: list[str]) -> str | None:
    """从多个写法里挑最完整的一个：能包含其它写法的优先，否则取最长。"""
    cands = [c for c in (clean_model(c) for c in cands if c) if c]
    if not cands:
        return None
    uniq = list(dict.fromkeys(cands))
    for c in sorted(uniq, key=lambda x: -len(norm(x))):
        nc = norm(c)
        if all(norm(o) in nc or nc in norm(o) for o in uniq):
            if all(norm(o) in nc for o in uniq):
                return c
    return max(uniq, key=lambda x: len(norm(x)))


def breadcrumb_model(html: str) -> str | None:
    for block in LDJSON.findall(html):
        try:
            data = json.loads(block)
        except json.JSONDecodeError:
            continue
        items = data.get("itemListElement") if isinstance(data, dict) else None
        if items:
            name = (items[-1] or {}).get("name") or ""
            if name.strip():
                return name.strip()
    return None


def air_con_from_slug(slug: str) -> str | None:
    """35gw-yp7cab1 → KFR-35GW/YP7Ca+B1（按 TCL 命名规则重建，失败返回 None）。"""
    m = AIR_CON_SLUG.match(slug)
    if not m:
        return None
    cap, kind, series, batch = m.groups()
    return f"KFR-{cap}{kind.upper()}/{series.upper()}+{batch.upper()}"


def derive_model(rec: dict, breadcrumb: str | None) -> tuple[str, str]:
    """返回 (展示型号, 型号来源标签)。"""
    section, slug = section_and_slug(rec["source_url"])
    cat = SECTION_TO_CATEGORY[section]
    cands: list[tuple[str, str]] = []
    if breadcrumb:
        cands.append((breadcrumb, "jsonld_breadcrumb"))
    try:
        from tclkb.normalize.model import resolve

        for ref in resolve(rec["title"], source_section=section):
            cands.append((ref.raw, "title"))
            break
    except Exception:  # noqa: BLE001 - 解析器异常不阻断导入，走 slug 兜底
        pass
    if cat == "air_conditioner":
        slug_model = air_con_from_slug(slug) or ""
    else:
        slug_model = slug.upper()
    if slug_model:
        cands.append((slug_model, "url_slug"))

    picked = pick_model([c for c, _ in cands])
    if not picked:
        return "", ""
    source = next((s for c, s in cands if clean_model(c) == picked), "url_slug")
    # 电视：尺寸写在 slug 前缀里，型号本身没有尺寸时才补（98-inch-x11g → 98X11G）
    if cat == "tv":
        m = SIZE_PREFIX.match(slug)
        if m and not split_size(picked)[0]:
            picked = f"{m.group(1)}{picked}"
    return picked, source


def sentence_of(text: str, start: int, end: int, width: int = 60) -> str:
    left = max(0, start - width)
    right = min(len(text), end + width)
    return re.sub(r"\s+", " ", text[left:right]).strip()


def extract_params(cat: str, text: str) -> list[dict]:
    out: list[dict] = []
    for key, pattern, kind in PARAM_RULES.get(cat, []):
        if kind == "multi":
            found = list(dict.fromkeys(m.group(1) for m in pattern.finditer(text)))
            if len(found) >= 2:
                sentences = [sentence_of(text, m.start(), m.end(), width=25)
                             for m in list(pattern.finditer(text))[:3]]
                out.append({"parameter_key": key, "value_raw": "/".join(found),
                            "value_text": "/".join(found), "value_num": None,
                            "excerpt": " ".join(sentences)})
            continue
        m = pattern.search(text)
        if not m:
            continue
        raw = next((g for g in m.groups() if g), None)
        if not raw:
            continue
        value_text = None
        value_num = None
        if kind == "number":
            num = NUM_RE.search(raw)
            value_num = float(num.group()) if num else None
            value_text = f"{value_num:g}" if value_num is not None else raw
        elif kind == "hz":
            value_num = float(raw)
            value_text = f"{raw}Hz"
        elif kind == "kg":
            value_num = float(raw)
            value_text = f"{raw}kg"
        else:
            value_text = raw
        sentence = sentence_of(text, m.start(), m.end())
        out.append({"parameter_key": key, "value_raw": sentence or raw,
                    "value_text": value_text, "value_num": value_num,
                    "excerpt": sentence})
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只统计，不写库")
    ap.add_argument("--category", default="", help="只导某个品类")
    ap.add_argument("--preview", type=int, default=5, help="dry-run 时每品类打印几个样例")
    args = ap.parse_args()

    from tclkb.storage import pg

    pg.load_env()

    records = [json.loads(line) for line in PARSED.open(encoding="utf-8")]

    planned: dict[tuple[str, str], dict] = {}
    skipped = Counter()
    for rec in records:
        cat = category_of(rec["source_url"])
        if not cat or (args.category and cat != args.category):
            continue
        cache_suffix = "__cn_zh_" + rec["site_section"].replace("/", "_")
        breadcrumb = None
        for path in CACHE.glob("*" + cache_suffix):
            try:
                breadcrumb = breadcrumb_model(path.read_text(encoding="utf-8", errors="ignore"))
            except OSError:
                breadcrumb = None
            break
        model, source = derive_model(rec, breadcrumb)
        if not model:
            skipped[f"{cat}/型号无法确定"] += 1
            continue
        key = (cat, norm(model))
        if key in planned:
            continue
        text = " ".join(b.get("text", "") for b in rec.get("blocks", []))
        size_hint, series = split_size(model) if cat in ("tv", "monitor") else (None, None)
        planned[key] = {
            "category_id": cat, "model": model, "model_normalized": norm(model),
            "series": series, "size_hint": size_hint,
            "source_url": rec["source_url"], "title": rec.get("title", ""),
            "model_source": source,
            "params": extract_params(cat, text),
        }

    # 与库内已有型号对账
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT category_id, model_normalized FROM products")
        existing = {(c, n) for c, n in cur.fetchall()}

    todo = {k: v for k, v in planned.items() if k not in existing}
    dup = len(planned) - len(todo)

    print(f"\n{'#' * 74}\n#  官网在售产品导入（{'dry-run' if args.dry_run else '写库'}）\n{'#' * 74}\n")
    print(f"官网产品页 {len(records)} 个 → 可确定型号 {len(planned)} 个"
          f"（库内已存在 {dup}，待新增 {len(todo)}）")
    for cat in dict.fromkeys(SECTION_TO_CATEGORY.values()):
        got = sum(1 for v in todo.values() if v["category_id"] == cat)
        have = sum(1 for c, _ in existing if c == cat)
        if got or have:
            print(f"  {cat:16s} 库内 {have:3d} → 新增 {got:3d}")
    bad = {k: v for k, v in skipped.items() if v}
    if bad:
        print("  跳过：", dict(bad))

    if not todo:
        print("\n没有需要新增的产品。")
        return 0

    if args.dry_run:
        for cat in dict.fromkeys(SECTION_TO_CATEGORY.values()):
            samples = [v for v in todo.values() if v["category_id"] == cat][:args.preview]
            if not samples:
                continue
            print(f"\n样例 · {cat}（{len(samples)}/{sum(1 for v in todo.values() if v['category_id'] == cat)}）：")
            for v in samples:
                keys = ",".join(p["parameter_key"] for p in v["params"]) or "-"
                print(f"  {v['model']:22s} 参数[{keys}]  来源 {v['model_source']}  {v['source_url']}")
        print("\ndry-run：未写入任何数据。")
        return 0

    n_prod = n_param = 0
    with pg.connect() as conn, conn.cursor() as cur:
        for (cat, _), v in todo.items():
            cur.execute("""
                INSERT INTO products (category_id, model, model_normalized, series,
                                      size_hint, brand, status, extra)
                VALUES (%s,%s,%s,%s,%s,'TCL','on_sale',%s)
                ON CONFLICT (category_id, model_normalized) DO NOTHING
                RETURNING id
            """, (v["category_id"], v["model"], v["model_normalized"], v["series"] or None,
                  v["size_hint"] or None,
                  json.dumps({"source_url": v["source_url"], "source": "tcl.com 官网产品页",
                              "model_source": v["model_source"],
                              "imported_at": date.today().isoformat()},
                             ensure_ascii=False)))
            row = cur.fetchone()
            if not row:
                continue
            pid = row[0]
            n_prod += 1
            for p in v["params"]:
                cur.execute("""
                    INSERT INTO product_parameters
                        (product_id, category_id, parameter_key, value_raw, value_num,
                         value_text, source_excerpt, value_source, confidence)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,'rule',0.6)
                    ON CONFLICT (product_id, parameter_key) DO NOTHING
                """, (pid, v["category_id"], p["parameter_key"], p["value_raw"],
                      p["value_num"], p["value_text"],
                      (p["excerpt"] or v["title"])[:400]))
                n_param += 1
        conn.commit()

    print(f"\n✓ 新增产品 {n_prod} 个 / 参数 {n_param} 条")
    print("下一步：跑 scripts/shop_init.py 让新商品生成 SKU（演示价，is_mock）后在 /shop 可见。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
