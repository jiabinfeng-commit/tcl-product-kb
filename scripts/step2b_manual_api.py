#!/usr/bin/env python3
"""
Step 2b · 从 TCL 官方服务站点收割「说明书索引」。

背景（这是怎么找到的）
--------------------
官网产品页只有营销文案，没有规格表。顺着 `www.tcl.com/cn/zh/user-service`
页面里的外链，找到了真正的服务站点 `service2.tcl.com`。

它是 Vue SPA，内容靠 API 拿。挖 JS 包的过程：
    ① 主包 app.js 里发现 `baseURL: "/api.php"`
    ② 路由映射里 `/manual` → `chunk-1e161c3e`
    ③ 该 chunk 里发现接口清单
    ④ 接口签名（含参数名）：
         POST /api.php/Center/getManual
         data: { protype_id, proname, id, mobile }   form-urlencoded

⚠️ 合规说明
    · `service2.tcl.com` 没有 robots.txt（任何路径都返回 SPA 壳页）
    · 说明书是**面向消费者公开提供下载**的服务内容，不是内部资料
    · 本脚本自带限速（每次请求间隔），只取索引元数据，不批量下载 PDF

产出
----
    data/raw/manuals_index.jsonl   一行一份说明书（型号 + 品类 + PDF 地址）
    data/raw/manuals_index.json    汇总统计
"""

from __future__ import annotations

import argparse
import json
import time
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = PROJECT_ROOT / "data" / "raw"

API = "https://service2.tcl.com/api.php/Center/getManual"
HEADERS = {
    "User-Agent": "TCLProductKB/0.3 (learning project; respects site resources)",
    "Referer": "https://service2.tcl.com/manual",
    "Content-Type": "application/x-www-form-urlencoded",
}

# API 的品类名 → 本平台 category_id
# 没列到的落进 (未映射)，用于暴露「配置里的品类不全」这个事实
API_CATEGORY_MAP: dict[str, str] = {
    # 电视 / 显示
    "平板电视": "tv",
    "普通液晶": "tv",
    "显示器": "monitor",
    "监视器": "monitor",
    "广告机": "monitor",
    "交互平板": "monitor",
    "交互教育平板": "monitor",
    "交互会议平板": "monitor",
    "办公智屏": "monitor",
    # 白电
    "冰箱": "refrigerator",
    "冷柜": "refrigerator",
    "滚筒洗衣机": "washer",
    "波轮洗衣机": "washer",
    "复式滚筒洗衣机": "washer",
    "双子舱洗衣机": "washer",
    "干衣机": "washer",
    # 空调
    "家用空调": "air_conditioner",
    "移动空调": "air_conditioner",
    "挂机": "air_conditioner",
    "柜机": "air_conditioner",
    "热风机": "air_conditioner",
    "采暖机": "air_conditioner",
    "除湿机": "air_conditioner",
    "电梯空调": "air_conditioner",
    "厨房空调": "air_conditioner",
    "多联机": "air_conditioner",
    # 门锁
    "智能门锁": "smart_lock",
}

LINE = "=" * 70


def fetch_one(protype_id: int, timeout: int = 15) -> list[dict]:
    body = urllib.parse.urlencode(
        {"protype_id": protype_id, "proname": "", "id": "", "mobile": ""}
    ).encode()
    req = urllib.request.Request(API, data=body, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        d = json.loads(r.read().decode("utf-8", "ignore"))
    if d.get("code") != 1:
        return []
    return d.get("data") or []


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-id", type=int, default=60, help="protype_id 枚举上界")
    ap.add_argument("--delay", type=float, default=0.8, help="请求间隔秒")
    ap.add_argument("--start-id", type=int, default=1)
    args = ap.parse_args()

    print(f"\n{'#' * 70}\n#  Step 2b · 收割说明书索引\n{'#' * 70}\n")

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    records: dict[str, dict] = {}       # 按 url 去重
    by_pid: list[tuple[int, int]] = []
    unmapped: Counter = Counter()
    blocked = 0

    print(f"枚举 protype_id {args.start_id}..{args.max_id}（间隔 {args.delay}s）\n")
    for pid in range(args.start_id, args.max_id + 1):
        try:
            data = fetch_one(pid)
        except Exception as e:  # noqa: BLE001
            print(f"  protype_id={pid:<3} ✗ {type(e).__name__}: {e}")
            blocked += 1
            time.sleep(args.delay)
            continue

        if not data:
            time.sleep(args.delay)
            continue

        new = 0
        for it in data:
            url = it.get("url") or ""
            if not url:
                continue
            if url in records:
                continue
            cat = it.get("category") or ""
            cid = API_CATEGORY_MAP.get(cat)
            if cat and not cid:
                unmapped[cat] += 1
            records[url] = {
                "manual_id": it.get("id"),
                "model": (it.get("name") or "").strip(),
                "api_category": cat,
                "category_id": cid,
                "url": url,
                "h5_url": it.get("h5_url"),
                "protype_id": pid,
            }
            new += 1
        by_pid.append((pid, len(data)))
        print(f"  protype_id={pid:<3} {len(data):>5} 条（新增 {new:>4}，累计唯一 {len(records)}）")
        time.sleep(args.delay)

    # ---------- 落盘 ----------
    out_jsonl = OUT_DIR / "manuals_index.jsonl"
    with out_jsonl.open("w", encoding="utf-8") as f:
        for rec in records.values():
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    # ---------- 统计 ----------
    print(f"\n{LINE}\n收割结果\n{LINE}")
    print(f"唯一说明书：{len(records)} 份")
    print(f"涉及 protype_id：{len(by_pid)} 个")

    by_cat = Counter(r["category_id"] or "(未映射)" for r in records.values())
    print(f"\n按本平台品类分布：")
    for k, v in by_cat.most_common():
        print(f"  {k:<20}{v:>6}")

    if unmapped:
        print(f"\n⚠️ API 里有、但本平台配置还没建的品类（{len(unmapped)} 个）：")
        for k, v in unmapped.most_common():
            print(f"  {k:<24}{v:>5}")

    # 型号覆盖率
    with_model = sum(1 for r in records.values() if r["model"])
    print(f"\n带型号的：{with_model}/{len(records)}（{with_model*100//max(1,len(records))}%）")

    # PDF vs H5 电子书
    pdf = sum(1 for r in records.values() if r["url"].lower().endswith(".pdf"))
    print(f"PDF 直链：{pdf}  |  其他（H5 电子书等）：{len(records)-pdf}")

    hosts = Counter(urllib.parse.urlparse(r["url"]).netloc for r in records.values())
    print(f"\n文件托管域名：")
    for h, c in hosts.most_common():
        print(f"  {h:<32}{c:>6}")

    summary = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "source": API,
        "total": len(records),
        "by_category": dict(by_cat),
        "unmapped_categories": dict(unmapped),
        "pdf_count": pdf,
        "hosts": dict(hosts),
        "protype_ids": [{"id": p, "count": c} for p, c in by_pid],
    }
    (OUT_DIR / "manuals_index.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"\n索引 → {out_jsonl.relative_to(PROJECT_ROOT)}")
    print(f"统计 → {(OUT_DIR / 'manuals_index.json').relative_to(PROJECT_ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
