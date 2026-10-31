#!/usr/bin/env python3
"""商城扩容 · 为官网在售新品补齐说明书 PDF（联网，只下精确匹配的）。

背景
----
官网产品页只有营销文案，没有规格表；功率/噪音/容积这类硬参数只在说明书里。
本地已下的 180 份说明书都是老型号（L32A71C / BCD-185WF2 之类），与官网新品型号不重叠，
所以新品参数一直是空的。

做法
----
`data/raw/manuals_index.jsonl` 是 TCL 服务端说明书索引（3632 条 / 2547 份 PDF），
里面确实有新品型号。本脚本按「归一化型号完全相等」去匹配官网新品，只下这批：
  · 不做模糊匹配 —— 型号差一位就是另一个产品，参数会串（55C11 vs 85C11 的教训）
  · 已存在同名文件跳过，可重复跑
  · Content-Type 不是 application/pdf 的跳过（索引里有 h5 电子书链接）
  · 落地名 `<品类>_<型号>.pdf`，与既有语料命名一致，step3 靠前缀识别品类

跑法：
    /Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3 scripts/shop_fetch_manuals.py --dry-run
    ... scripts/shop_fetch_manuals.py            # 真下载
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

INDEX = PROJECT_ROOT / "data" / "raw" / "manuals_index.jsonl"
MANUALS = PROJECT_ROOT / "data" / "raw" / "manuals"

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")


def norm(s: str) -> str:
    return re.sub(r"[^0-9A-Za-z]", "", s or "").upper()


def safe_name(s: str) -> str:
    return re.sub(r"[^0-9A-Za-z._+-]", "_", s).strip("_")


def load_targets() -> list[tuple[str, str, str]]:
    """官网新品 → (品类, 型号, PDF URL)，仅归一化模型完全相等的。"""
    from tclkb.storage import pg

    pg.load_env()
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT category_id, model, model_normalized FROM products
             WHERE extra->>'source' = 'tcl.com 官网产品页'
        """)
        web = cur.fetchall()

    by_norm: dict[tuple[str, str], dict] = {}
    for line in INDEX.open(encoding="utf-8"):
        item = json.loads(line)
        cat = item.get("category_id") or ""
        key = (cat, norm(item.get("model") or ""))
        if key[1] and key not in by_norm:
            by_norm[key] = item

    out = []
    for cat, model, normalized in web:
        item = by_norm.get((cat, normalized))
        if not item or not item.get("url"):
            continue
        out.append((cat, item["model"], item["url"]))
    return out


def download(url: str, dest: Path) -> tuple[bool, str]:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "pdf" not in ctype and not url.lower().endswith(".pdf"):
                return False, f"非 PDF（{ctype or '未知'}）"
            data = resp.read()
    except Exception as exc:  # noqa: BLE001 - 单份失败不应中断整批
        return False, f"{type(exc).__name__}: {exc}"
    if not data.startswith(b"%PDF"):
        return False, "响应不是 PDF 内容"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    return True, f"{len(data) / 1024 / 1024:.1f} MB"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=0, help="只下前 N 份（调试）")
    ap.add_argument("--delay", type=float, default=0.5)
    args = ap.parse_args()

    targets = load_targets()
    print(f"\n{'#' * 74}\n#  新品说明书下载（{'dry-run' if args.dry_run else '联网'}）\n{'#' * 74}\n")
    print(f"官网新品精确匹配到说明书：{len(targets)} 份")

    plan, skip = [], 0
    for cat, model, url in targets:
        dest = MANUALS / f"{cat}_{safe_name(model)}.pdf"
        if dest.exists():
            skip += 1
            continue
        plan.append((cat, model, url, dest))
    if args.limit:
        plan = plan[: args.limit]
    print(f"已存在跳过 {skip} 份 / 本次待下 {len(plan)} 份")

    if args.dry_run:
        for cat, model, url, dest in plan[:10]:
            print(f"  {cat:16s} {model:24s} → {dest.name}")
        print("\ndry-run：未下载。")
        return 0

    ok = 0
    fail: dict[str, int] = {}
    for i, (cat, model, url, dest) in enumerate(plan, 1):
        good, info = download(url, dest)
        if good:
            ok += 1
            print(f"  [{i:3d}/{len(plan)}] ✓ {dest.name}  {info}")
        else:
            fail[info.split(":")[0]] = fail.get(info.split(":")[0], 0) + 1
            print(f"  [{i:3d}/{len(plan)}] ✗ {dest.name}  {info}")
        time.sleep(args.delay)

    # 落一份 sidecar：文件名里的型号可能被 safe_name 改过（KFR-35GW/YP7Ca+B1 → KFR-35GW_YP7Ca+B1），
    # step3 靠这份映射还原真实型号，不靠文件名反推。
    sidecar = MANUALS / "_downloaded_meta.json"
    mapping = {}
    if sidecar.exists():
        mapping = json.loads(sidecar.read_text(encoding="utf-8"))
    for cat, model, url in targets:
        name = f"{cat}_{safe_name(model)}.pdf"
        if (MANUALS / name).exists():
            mapping[name] = {"category_id": cat, "model": model,
                             "source_url": url, "title": f"{model} 说明书"}
    sidecar.write_text(json.dumps(mapping, ensure_ascii=False, indent=1), encoding="utf-8")

    print(f"\n✓ 下载成功 {ok} 份" + (f"，失败 {sum(fail.values())} 份 {fail}" if fail else ""))
    print(f"  型号映射已写入 {sidecar.relative_to(PROJECT_ROOT)}（{len(mapping)} 条）")
    print("下一步：跑 scripts/step3_load_db.py 抽参数。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
