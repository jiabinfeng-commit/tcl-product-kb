#!/usr/bin/env python3
"""
Step 2c · 分层抽样下载说明书 PDF + 结构一致性验证。

为什么先抽样再全量？
-------------------
  ① 样本偏差风险：上一轮只验证了 1 份，是 2013 年的老机型。
     如果新机型说明书结构不同（参数表变图片/分册），全量下载 8.9GB 就白下。
  ② 体量：2,547 份 PDF × ~3.5MB ≈ 8.9GB，需要先知道"值不值"。
  ③ 采样还能回答一个关键问题：**说明书里到底有多少份真的带规格表？**

抽样策略
--------
  · 按本平台品类分层（tv / air_conditioner / refrigerator / washer / monitor / smart_lock）
  · 每层各抽 N 份，保证小品类（monitor 只有 60 份）不被淹没
  · 只要 PDF 直链，排除 H5 电子书（解析方式不同）
  · 排除 URL 异常的脏数据（域名里混进了型号名）

产出
----
    data/raw/manuals/*.pdf     下载的样本
    data/raw/manuals_sample_report.json   结构验证报告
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
from urllib.parse import urlparse

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from tclkb.ingest.fetcher import Fetcher, RobotsDenied  # noqa: E402

RAW = PROJECT_ROOT / "data" / "raw"
MANUAL_DIR = RAW / "manuals"
INDEX = RAW / "manuals_index.jsonl"
CACHE_DIR = RAW / "_cache"

# 规格章节的关键词（中英文说明书常见写法）
SPEC_MARKERS = [
    "整机技术规格", "技术规格", "规格参数", "技术参数", "产品规格",
    "规格", "Specification", "specifications", "参数",
]
# 参数表常见字段
PARAM_FIELDS = [
    "工作电压", "额定功率", "消耗功率", "电源", "分辨率", "刷新率",
    "重量", "尺寸", "温度", "湿度", "能效", "接口", "功率",
]
# 故障排查章节
FAULT_MARKERS = ["故障分析", "故障排除", "故障与排除", "常见故障", "故障检修", "Troubleshooting"]


def safe_name(model: str) -> str:
    """PDF 文件名安全化。

    ⚠️ 必须与 step2d_build_corpus.py 的 safe_name 保持一致（[:40]）：
       初版这里是 [:28]，同一份 PDF 会被两个脚本下载成两个文件名，
       下游当成两份数据重复入库（manuals.jsonl 曾出现 28 条重复，同源）。
    """
    return re.sub(r"[^0-9A-Za-z._-]", "_", model)[:40] or "unnamed"


def is_valid_pdf_url(url: str) -> bool:
    """URL 是否正常。

    实测发现脏数据：型号名被拼进了域名，例如
        kycloud4.koyoo.cnJZDY(T)-BE07
    判断方法：域名的「路径部分」非空 —— 正常 URL 一定有 /uploads/... 或 /xxx.pdf。
    """
    try:
        p = urlparse(url)
    except Exception:  # noqa: BLE001
        return False
    if not p.netloc or not p.path or p.path == "/":
        return False
    # 域名里出现中括号/括号 → 脏数据
    if any(c in p.netloc for c in "()（）"):
        return False
    return True


def year_of(url: str) -> str:
    """从 URL 里抽年份（尽量）。抽不到返回 unknown。"""
    m = re.search(r"/uploads/(\d{4})(\d{2})(\d{2})/", url)
    if m:
        return m.group(1)
    m = re.search(r"/(\d{4})\d{2}\d{2}", url)
    if m:
        return m.group(1)
    return "unknown"


def extract_pdf_text(path: Path, max_pages: int = 40) -> tuple[int, str]:
    """返回 (页数, 全文文本)。抽取失败返回 (-1, '')。"""
    try:
        from pypdf import PdfReader
    except ImportError:
        return -1, ""
    try:
        r = PdfReader(str(path))
        n = len(r.pages)
        t = "".join((p.extract_text() or "") for p in r.pages[:max_pages])
        return n, t
    except Exception:  # noqa: BLE001
        return -1, ""


def analyse(text: str) -> dict:
    """分析一份说明书的文本结构。"""
    if not text:
        return {"has_text": False}

    spec_pos = -1
    for mk in SPEC_MARKERS:
        spec_pos = text.find(mk)
        if spec_pos >= 0:
            break
    fault_pos = -1
    for mk in FAULT_MARKERS:
        fault_pos = text.find(mk)
        if fault_pos >= 0:
            break

    fields = [f for f in PARAM_FIELDS if f in text]
    return {
        "has_text": True,
        "chars": len(text),
        "has_spec_section": spec_pos >= 0,
        "spec_marker_pos": spec_pos,
        "has_fault_section": fault_pos >= 0,
        "param_fields_found": fields,
        "n_param_fields": len(fields),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-category", type=int, default=5)
    ap.add_argument("--delay", type=float, default=1.0)
    ap.add_argument("--timeout", type=int, default=60)
    args = ap.parse_args()

    print(f"\n{'#' * 70}\n#  Step 2c · 分层抽样 + 结构验证\n{'#' * 70}\n")

    if not INDEX.exists():
        print("❌ 没有索引，先跑 scripts/step2b_manual_api.py")
        return 1

    rows = []
    for line in INDEX.open(encoding="utf-8"):
        d = json.loads(line)
        u = d.get("url") or ""
        if not u.lower().endswith(".pdf"):
            continue
        if not is_valid_pdf_url(u):
            continue
        if not d.get("model"):
            continue
        d["year"] = year_of(u)
        rows.append(d)

    print(f"可用 PDF（直链 + URL 正常 + 有型号）：{len(rows)} 份")

    # ---------- 分层抽样 ----------
    by_cat: dict[str, list[dict]] = defaultdict(list)
    for d in rows:
        by_cat[d["category_id"] or "(未映射)"].append(d)

    MANUAL_DIR.mkdir(parents=True, exist_ok=True)
    sample: list[dict] = []
    for cat, items in sorted(by_cat.items()):
        # 每年份尽量抽 1~2 份，让样本跨年代
        by_year: dict[str, list[dict]] = defaultdict(list)
        for d in items:
            by_year[d["year"]].append(d)
        years = sorted(by_year, key=lambda y: (y == "unknown", y))
        picked: list[dict] = []
        # 先每年代抽 1
        for y in years:
            picked.append(by_year[y][0])
            if len(picked) >= args.per_category:
                break
        # 不够再补齐
        if len(picked) < args.per_category:
            rest = [d for d in items if d not in picked]
            picked.extend(rest[: args.per_category - len(picked)])
        for d in picked:
            sample.append(d)
        print(f"  {cat:<12}{len(items):>5} 份 → 抽 {len(picked)}")

    print(f"\n合计抽样 {len(sample)} 份，开始下载（间隔 {args.delay}s）\n")

    # ---------- 下载 + 分析 ----------
    # 合规抓取器：robots + 限速 + 重试（fetcher.py 规定所有下载走这里）
    fetcher = Fetcher(cache_dir=CACHE_DIR, delay=args.delay, timeout=args.timeout)
    report: list[dict] = []
    ok = fail = 0
    for i, d in enumerate(sample, 1):
        fn = MANUAL_DIR / f"{d['category_id']}_{safe_name(d['model'])}.pdf"
        rec = {
            "model": d["model"], "category_id": d["category_id"],
            "year": d["year"], "file": fn.name,
        }
        # 走 Fetcher（robots + 限速 + 重试）；不落它的磁盘缓存，
        # PDF 的"缓存"就是 MANUAL_DIR 里已下载的文件本身
        rec_error = ""
        try:
            r = fetcher.get(d["url"], use_cache=False)
            if not r.ok:
                rec_error = r.error or "未知错误"
        except RobotsDenied as e:
            rec_error = f"robots拒绝: {e}"
        if rec_error:
            rec["error"] = rec_error
            fail += 1
            report.append(rec)
            print(f"  [{i}/{len(sample)}] ✗ {d['model'][:24]:<26}{rec_error}")
            time.sleep(args.delay)
            continue
        fn.write_bytes(r.content)
        ok += 1

        pages, text = extract_pdf_text(fn)
        rec["pages"] = pages
        rec["size_kb"] = fn.stat().st_size // 1024
        rec.update(analyse(text))
        report.append(rec)
        spec = "有规格" if rec.get("has_spec_section") else "无规格"
        fault = "有故障" if rec.get("has_fault_section") else "无故障"
        print(f"  [{i}/{len(sample)}] {d['model'][:22]:<24}"
              f"{d['year']:<6}{pages:>3}页 {rec['size_kb']:>6}KB  {spec} {fault}")
        time.sleep(args.delay)

    # ---------- 汇总 ----------
    print(f"\n{'=' * 70}\n结构验证汇总\n{'=' * 70}")
    done = [r for r in report if r.get("pages", -1) >= 0]
    print(f"下载成功 {ok} / 失败 {fail}")
    if not done:
        print("无成功样本")
        return 1

    with_text = [r for r in done if r.get("has_text")]
    print(f"能抽出文本：{len(with_text)}/{len(done)}")
    print(f"有规格章节：{sum(1 for r in done if r.get('has_spec_section'))}/{len(done)}")
    print(f"有故障排查章节：{sum(1 for r in done if r.get('has_fault_section'))}/{len(done)}")

    print(f"\n按年代看（判断新老结构差异）：")
    by_year: dict[str, list[dict]] = defaultdict(list)
    for r in done:
        by_year[r["year"]].append(r)
    for y in sorted(by_year):
        rs = by_year[y]
        spec_n = sum(1 for r in rs if r.get("has_spec_section"))
        print(f"  {y:<10}{len(rs):>3} 份   有规格章节 {spec_n:>2}   平均页数 "
              f"{sum(r['pages'] for r in rs)//len(rs):>3}")

    print(f"\n按品类看：")
    by_cat2: dict[str, list[dict]] = defaultdict(list)
    for r in done:
        by_cat2[r["category_id"] or "(未映射)"].append(r)
    for c in sorted(by_cat2):
        rs = by_cat2[c]
        spec_n = sum(1 for r in rs if r.get("has_spec_section"))
        print(f"  {c:<16}{len(rs):>3} 份   有规格 {spec_n:>2}   平均 "
              f"{sum(r['pages'] for r in rs)//len(rs):>3} 页")

    fields = Counter(f for r in done for f in r.get("param_fields_found", []))
    print(f"\n规格字段出现频次：")
    for f, c in fields.most_common():
        print(f"  {f:<10}{c:>3}")

    out = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "total_sampled": len(sample),
        "downloaded": ok,
        "failed": fail,
        "by_year": {y: {"count": len(rs),
                        "with_spec": sum(1 for r in rs if r.get("has_spec_section")),
                        "avg_pages": sum(r["pages"] for r in rs) // len(rs)}
                    for y, rs in by_year.items()},
        "records": report,
    }
    (RAW / "manuals_sample_report.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"\n报告 → {(RAW / 'manuals_sample_report.json').relative_to(PROJECT_ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
