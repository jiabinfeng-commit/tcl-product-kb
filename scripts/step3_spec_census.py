#!/usr/bin/env python3
"""
Step 3 · 规格表普查（Spec Census）。

为什么先普查再写抽取器？
-----------------------
因为差一点又犯 Step 2 那个错：**在不知道覆盖率的情况下动手写规则。**

Step 2 的教训：我凭想象写型号正则，真实数据漏报 90%。
抽取器如果也这么写，可能花两天做出来一个只覆盖 30% 语料的东西。

普查要回答三个问题：
  ① 多少份说明书含**真表格**（有框线 / 有对齐列）？→ 决定表格抽取的投入产出比
  ② 参数信息以什么形态存在？（KV / 表格 / 散文）→ 决定要建几条链路
  ③ 按品类分布如何？→ 决定先做哪个品类

判据（三层，由强到弱）
--------------------
  L1 有框线      page.get_drawings() 里检出足够多的横竖线 → 几乎确定是表格
  L2 列对齐      文本行的 x 起始位置聚成少数几簇 → 无线表格
  L3 参数词密度  该页参数关键词命中数 → 至少说明这页有参数（散文也算）

输出：data/extracted/spec_census.json + 终端报表
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

OUT = PROJECT_ROOT / "data" / "extracted" / "spec_census.json"

# 各品类的参数关键词（普查只需"像不像参数页"，不需要精确）
PARAM_KEYWORDS: dict[str, list[str]] = {
    "air_conditioner": ["制冷量", "匹数", "额定制冷", "能效", "冷媒", "适用面积",
                        "额定功率", "噪音", "电源", "循环风量"],
    "tv": ["刷新率", "分辨率", "背光", "色域", "HDR", "HDMI", "面板", "音响",
           "响应时间", "亮度"],
    "refrigerator": ["总容积", "冷冻能力", "耗电量", "能效", "制冷剂", "噪音",
                     "冷藏室", "冷冻室", "门体"],
    "washer": ["额定容量", "洗涤容量", "额定功率", "水效", "脱水", "转速",
               "电机", "噪音", "能效"],
    "smart_lock": ["锁芯", "指纹", "电池", "开锁", "安全等级", "门厚", "材质",
                   "联网"],
    "monitor": ["分辨率", "刷新率", "响应时间", "色域", "接口", "曲率", "面板"],
}
ALL_KEYWORDS = sorted({k for v in PARAM_KEYWORDS.values() for k in v})

# 规格章节标题
SPEC_TITLES = ["技术参数", "技术规格", "规格参数", "产品规格", "整机技术规格",
               "主要参数", "基本参数", "参数表"]


def analyse_page(page) -> dict:
    """分析单页：是否有框线表格 / 列对齐 / 参数词密度。

    只看"有没有"，不试图解析内容 —— 普查阶段不要过早引入复杂度。
    """
    # L1：框线
    try:
        drawings = page.get_drawings()
    except Exception:  # noqa: BLE001
        drawings = []
    h_lines = v_lines = 0
    for d in drawings:
        r = d.get("rect")
        if r is None:
            continue
        # 很扁 = 水平线；很窄 = 垂直线
        if r.height <= 1.5 and r.width > 40:
            h_lines += 1
        elif r.width <= 1.5 and r.height > 25:
            v_lines += 1
    has_grid = h_lines >= 3 and v_lines >= 2

    # 取文本行
    try:
        blocks = [b for b in page.get_text("blocks") if str(b[4]).strip()]
    except Exception:  # noqa: BLE001
        blocks = []
    texts = [str(b[4]) for b in blocks]
    joined = " ".join(texts)

    # L2：列对齐（x 起始位置聚类）
    xs = sorted({round(b[0] / 8) * 8 for b in blocks})
    col_clusters = 0
    if xs:
        col_clusters = 1
        for a, b in zip(xs, xs[1:]):
            if b - a > 16:
                col_clusters += 1

    # L3：参数词密度
    kw_hits = [k for k in ALL_KEYWORDS if k in joined]
    has_spec_title = any(t in joined for t in SPEC_TITLES)

    return {
        "h_lines": h_lines,
        "v_lines": v_lines,
        "has_grid": has_grid,
        "col_clusters": col_clusters,
        "kw_hits": kw_hits,
        "kw_count": len(kw_hits),
        "has_spec_title": has_spec_title,
    }


def probe_pdf(path: Path, category: str, max_pages: int) -> dict:
    """扫描一份 PDF，找出「最像规格页」的那些页。"""
    try:
        import pymupdf
    except ImportError:
        return {"error": "PyMuPDF 未安装"}

    try:
        doc = pymupdf.open(str(path))
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}"}

    pages_info: list[dict] = []
    try:
        n = min(len(doc), max_pages)
        for i in range(n):
            try:
                info = analyse_page(doc[i])
            except Exception as e:  # noqa: BLE001
                continue
            info["page"] = i + 1
            pages_info.append(info)
    finally:
        doc.close()

    # 整份文档的判定
    grid_pages = [p for p in pages_info if p["has_grid"]]
    # "规格页" = 参数词 >=3 且（有框线 或 列对齐 >=3）
    spec_pages = [
        p for p in pages_info
        if p["kw_count"] >= 3 and (p["has_grid"] or p["col_clusters"] >= 3)
    ]
    # 纯参数页（无表格但有参数词）→ 散文形态
    prose_pages = [
        p for p in pages_info
        if p["kw_count"] >= 3 and not p["has_grid"] and p["col_clusters"] < 3
    ]

    return {
        "pages": len(pages_info),
        "pages_scanned": min(len(pages_info), max_pages),
        "grid_pages": [p["page"] for p in grid_pages][:8],
        "grid_page_count": len(grid_pages),
        "spec_pages": [p["page"] for p in spec_pages][:8],
        "prose_spec_pages": [p["page"] for p in prose_pages][:8],
        "max_kw": max((p["kw_count"] for p in pages_info), default=0),
        "has_spec_title": any(p["has_spec_title"] for p in pages_info),
        # 形态判定
        # ⚠️ 初版这里写错了：只判"有没有框线表格"就给 grid_table，
        #    结果把「故障排除表」「线径对照表」这类表格也算成了规格表 ——
        #    于是 85% 的文档被标成"有规格表"，虚高。
        #    正确判据：**表格 + 参数关键词同时出现**才算规格表。
        "form": (
            "grid_table" if spec_pages and any(p["has_grid"] for p in spec_pages) else
            "aligned_table" if spec_pages else
            "prose" if prose_pages else
            "table_no_param" if grid_pages else
            "none"
        ),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-pages", type=int, default=40, help="每份最多扫几页")
    args = ap.parse_args()

    print(f"\n{'#' * 74}\n#  Step 3 · 规格表普查\n{'#' * 74}\n")

    # 从已解析语料拿目录（比遍历磁盘更准，能带上品类）
    corpus_path = PROJECT_ROOT / "data" / "parsed" / "manuals.jsonl"
    if not corpus_path.exists():
        print("❌ 没有 manuals.jsonl，先跑 step2d_build_corpus.py")
        return 1

    rows = [json.loads(l) for l in corpus_path.open(encoding="utf-8")]
    print(f"语料：{len(rows)} 份说明书")

    # 同时也扫磁盘上"下了但没进语料"的 PDF（那些也是资产）
    manual_dir = PROJECT_ROOT / "data" / "raw" / "manuals"
    in_corpus = {Path(r.get("source_path") or "").name for r in rows}
    extra = [p for p in sorted(manual_dir.glob("*.pdf")) if p.name not in in_corpus]
    print(f"另有磁盘 PDF 未入语料：{len(extra)} 份（一并普查）")

    results: list[dict] = []
    for r in rows:
        p = Path(r.get("source_path") or "")
        if not p.exists():
            continue
        info = probe_pdf(p, r.get("category_id") or "", args.max_pages)
        info.update({"model": r["meta"].get("model", ""),
                     "category": r.get("category_id"),
                     "chain": r["meta"].get("chain"),
                     "in_corpus": True})
        results.append(info)

    for p in extra:
        cat = p.name.split("_")[0]
        info = probe_pdf(p, cat, args.max_pages)
        info.update({"model": p.stem, "category": cat if cat != "None" else None,
                     "chain": "pre-downloaded", "in_corpus": False})
        results.append(info)

    # ---------- 报表 ----------
    ok = [r for r in results if "error" not in r]
    print(f"\n{'=' * 74}\n形态分布（按整份文档判定）\n{'=' * 74}")
    forms = Counter(r["form"] for r in ok)
    label = {"grid_table": "① 有框线表格（最理想）",
             "aligned_table": "② 列对齐表格（无线表格）",
             "prose": "③ 散文提及（无表格）",
             "table_no_param": "⑤ 有表格但无参数（故障表等）",
             "none": "④ 无参数信息"}
    for f, c in forms.most_common():
        pct = c * 100 // max(1, len(ok))
        print(f"  {label.get(f, f):<28}{c:>4} 份  {pct:>3}%")

    print(f"\n{'=' * 74}\n按品类 × 形态\n{'=' * 74}")
    grid = defaultdict(int)
    byc = defaultdict(int)
    for r in ok:
        byc[r["category"]] += 1
        if r["form"] in ("grid_table", "aligned_table"):
            grid[r["category"]] += 1
    print(f"{'品类':<18}{'总数':>6}{'含表格':>8}{'占比':>7}")
    print("-" * 42)
    for c in sorted(byc, key=lambda x: str(x)):
        g, t = grid[c], byc[c]
        print(f"{str(c):<18}{t:>6}{g:>8}{g*100//max(1,t):>6}%")

    # 框线页最多的文档（表格抽取的首批测试样本）
    print(f"\n{'=' * 74}\n框线表格页最多 → 表格抽取的首批测试样本\n{'=' * 74}")
    top = sorted(ok, key=lambda r: -r["grid_page_count"])[:10]
    for r in top:
        if r["grid_page_count"] == 0:
            break
        print(f"  {str(r['category']):<16}{r['model'][:24]:<26}"
              f"{r['grid_page_count']:>3} 个框线页  例: {r['grid_pages'][:4]}")

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "total": len(ok),
        "form_distribution": dict(forms),
        "by_category": {str(c): {"total": byc[c], "with_table": grid[c]} for c in byc},
        "records": results,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n报告 → {OUT.relative_to(PROJECT_ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
