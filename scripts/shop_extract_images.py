#!/usr/bin/env python3
"""P2 · 从已抓取的官方产品页提取商品主图。

背景：`shop_sku.image_url` 默认为空，前端显示「商品图待补充」。
本脚本离线扫描 `data/raw/_cache/` 里缓存的 TCL 官网页面，
从页面内嵌的 `pageData` JSON 读取 productTitle / productPictures，
按「型号归一化后完全相等」匹配数据库 products，只处理能一一对上的主图。

为什么要把图片落到本地：
    TCL CDN 对非同源页面返回 403（只认 `Referer: https://www.tcl.com/`），
    浏览器直接从商城页热链会失败。脚本带官方 Referer 下载到
    `data/shop/images/`（data/ 已 gitignore），再由只读接口
    `/api/shop/media/{filename}` 提供给前端。

取舍：
    · 不做模糊匹配。型号对不上就留空，前端继续显示明确占位图。
    · 只接受 tcl.com 官方 CDN 的 https 图片地址；只写 PNG/JPEG。
    · 已有 image_url 的行默认不覆盖（--overwrite 才覆盖），方便人工修正。

跑法：
    ... scripts/shop_extract_images.py --dry-run   # 只报告匹配结果
    ... scripts/shop_extract_images.py             # 下载并写入 shop_sku.image_url
"""

from __future__ import annotations

import argparse
import gzip
import html
import json
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from tclkb.storage import pg  # noqa: E402

CACHE_DIR = PROJECT_ROOT / "data" / "raw" / "_cache"
IMAGE_DIR = PROJECT_ROOT / "data" / "shop" / "images"
OUT_PATH = PROJECT_ROOT / "data" / "eval" / "shop_images.json"
PAGE_DATA_RE = re.compile(r'id="pageData"\s+value="([^"]*)"')
MODEL_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9/+.-]*\d[A-Za-z0-9/+.-]*")
ALLOWED_HOST_SUFFIX = ".tcl.com"
MEDIA_URL_PREFIX = "/api/shop/media/"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
JPEG_MAGIC = b"\xff\xd8\xff"
FETCH_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
    "Referer": "https://www.tcl.com/",
}

LINE = "=" * 74


def section(title: str) -> None:
    print(f"\n{LINE}\n{title}\n{LINE}")


def model_key(value: str) -> str:
    """型号归一化：只保留字母数字，避免连字符/斜杠/加号造成假不匹配。"""
    return re.sub(r"[^A-Za-z0-9]", "", value or "").upper()


def official_image(url: str) -> str | None:
    """把 //host/path 补成 https，并拒绝非 tcl.com 域名。"""
    url = (url or "").strip()
    if not url:
        return None
    if url.startswith("//"):
        url = "https:" + url
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        return None
    if not (parts.hostname.endswith(ALLOWED_HOST_SUFFIX) or parts.hostname == "tcl.com"):
        return None
    return url


def parse_page(path: Path) -> list[dict]:
    """返回页面 pageData 里的全部商品条目（标题 + 官方主图）。"""
    text = path.read_text(encoding="utf-8", errors="ignore")
    match = PAGE_DATA_RE.search(text)
    if not match:
        return []
    try:
        data = json.loads(html.unescape(match.group(1)))
    except (ValueError, TypeError):
        return []
    out: list[dict] = []
    for item in data.get("allproducts") or []:
        info = item.get("productInfo") or {}
        title = str(info.get("productTitle") or "").strip()
        pictures = info.get("productPictures") or []
        urls = [official_image(str(pic.get("pictureUrl") or "")) for pic in pictures
                if isinstance(pic, dict)]
        urls = [url for url in urls if url]
        if title and urls:
            out.append({"title": title, "image_url": urls[0], "page": path.name})
    return out


def title_model_key(title: str) -> str | None:
    """取标题里最后一个含数字的型号片段，如「144Hz 真高刷电视 55T7E」→ 55T7E。"""
    tokens = MODEL_TOKEN_RE.findall(title)
    return model_key(tokens[-1]) if tokens else None


def fetch_image(url: str, dest_base: Path) -> str | None:
    """带官方 Referer 下载，校验 PNG/JPEG 后落到 data/shop/images。"""
    request = urllib.request.Request(url, headers=FETCH_HEADERS)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            body = response.read(8 * 1024 * 1024 + 1)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        print(f"      ❌ 下载失败：{type(exc).__name__}: {exc}")
        return None
    if len(body) > 8 * 1024 * 1024:
        print("      ❌ 图片超过 8 MB，已跳过")
        return None
    if body[:2] == b"\x1f\x8b":
        try:
            body = gzip.decompress(body)
        except OSError:
            print("      ❌ gzip 解压失败")
            return None
    if body.startswith(PNG_MAGIC):
        suffix = ".png"
    elif body.startswith(JPEG_MAGIC):
        suffix = ".jpg"
    else:
        print("      ❌ 不是 PNG/JPEG，已跳过")
        return None
    dest = dest_base.with_suffix(suffix)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(body)
    return MEDIA_URL_PREFIX + dest.name


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只报告匹配，不写数据库")
    ap.add_argument("--overwrite", action="store_true", help="覆盖已有 image_url")
    args = ap.parse_args()

    print(f"\n{'#' * 74}\n#  P2 · 商品主图提取（离线缓存 → shop_sku.image_url）\n{'#' * 74}")
    if not CACHE_DIR.is_dir():
        print(f"    ❌ 缓存目录不存在：{CACHE_DIR}")
        return 1

    pg.load_env()
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT id, model_normalized, model FROM products ORDER BY id")
        products = [{"id": r[0], "model_normalized": r[1], "model": r[2]}
                    for r in cur.fetchall()]
    by_key: dict[str, dict] = {}
    for product in products:
        by_key.setdefault(model_key(product["model_normalized"]), product)

    section("① 扫描缓存页面")
    pages = sorted(p for p in CACHE_DIR.iterdir() if p.is_file())
    entries: dict[str, dict] = {}
    parsed_pages = 0
    for page in pages:
        rows = parse_page(page)
        if rows:
            parsed_pages += 1
        for row in rows:
            key = title_model_key(row["title"])
            if key and key in by_key and key not in entries:
                entries[key] = {**row, "product": by_key[key]}
    print(f"    缓存文件 {len(pages)} / 含商品数据 {parsed_pages} / "
          f"命中数据库型号 {len(entries)}")

    section("② 匹配结果")
    matched = sorted(entries.values(), key=lambda row: row["product"]["model"])
    for row in matched:
        print(f"    {row['product']['model']:18s} ← {row['title']}")
        print(f"      {row['image_url']}")
    missing = len(products) - len(entries)
    if missing:
        print(f"    未匹配 {missing} 个型号：保持 image_url 为空，前端显示明确占位图")

    prepared: list[dict] = []
    failed: list[dict] = []
    if args.dry_run:
        prepared = [{**row, "local_url": row["image_url"], "cached": False}
                    for row in matched]
    else:
        section("③ 下载到 data/shop/images")
        IMAGE_DIR.mkdir(parents=True, exist_ok=True)
        for row in matched:
            key = model_key(row["product"]["model"])
            existing = sorted(IMAGE_DIR.glob(f"{key}.*"))
            if existing and existing[0].stat().st_size > 0:
                local_url = MEDIA_URL_PREFIX + existing[0].name
                cached = True
            else:
                local_url = fetch_image(row["image_url"], IMAGE_DIR / key)
                cached = False
            if local_url:
                prepared.append({**row, "local_url": local_url, "cached": cached})
                print(f"    ✓ {row['product']['model']} → {local_url}"
                      f"{'（复用缓存）' if cached else ''}")
            else:
                failed.append(row)

        section("④ 写入 shop_sku.image_url")
        updated = 0
        with pg.connect() as conn, conn.cursor() as cur:
            for row in prepared:
                guard = "" if args.overwrite else " AND image_url IS NULL"
                cur.execute(f"""
                    UPDATE shop_sku SET image_url = %s, updated_at = now()
                    WHERE product_id = %s{guard} AND image_url IS DISTINCT FROM %s
                """, (row["local_url"], row["product"]["id"], row["local_url"]))
                updated += cur.rowcount
            conn.commit()
        print(f"    更新 {updated} 行（已有图片{'可覆盖' if args.overwrite else '默认跳过'}）")
        if failed:
            print(f"    下载失败 {len(failed)} 个，保持原值："
                  f"{', '.join(row['product']['model'] for row in failed)}")

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps({
        "matched": [
            {"product_id": row["product"]["id"], "model": row["product"]["model"],
             "title": row["title"], "source_url": row["image_url"],
             "image_url": row["local_url"], "page": row["page"]}
            for row in prepared
        ],
        "failed": [row["product"]["model"] for row in failed],
        "cache_files": len(pages),
        "unmatched_products": missing,
        "dry_run": args.dry_run,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\n    报告：{OUT_PATH.relative_to(PROJECT_ROOT)}")
    print("    ⚠️ 图片来自 TCL 官网，仅作演示；未匹配型号不臆造图片。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
