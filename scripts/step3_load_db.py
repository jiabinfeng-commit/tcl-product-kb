#!/usr/bin/env python3
"""
Step 3 · 把抽取出的参数写入 PostgreSQL。

为什么单独一个脚本
----------------
抽取（extract）和入库（load）必须分开：
  · 抽取慢且容易调（改正则、改阈值），要能反复跑
  · 入库要幂等（重复跑不能产生重复行）
  · 分开之后，"重新抽取"不用清库，"清库重灌"不用重新解析 PDF

跑法：
    /Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3 scripts/step3_load_db.py
    ... scripts/step3_load_db.py --dry-run     # 只看会写什么，不真写
    ... scripts/step3_load_db.py --max-docs 20 # 只跑前 20 份（调试用）

幂等设计
------
  · products 用 ON CONFLICT (category_id, model_normalized) DO UPDATE
  · product_parameters 用 ON CONFLICT (product_id, parameter_key) DO UPDATE
  · 重复跑只会更新，不会插重复行
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

MANUALS = PROJECT_ROOT / "data" / "raw" / "manuals"
PARSED = PROJECT_ROOT / "data" / "parsed"

# 每个品类扫前 N 页（规格表通常在中后部，空调实测在 p33）
SCAN_PAGES = 45

# 规格页关键词（用于缩小扫描范围，全扫太慢）
KW: dict[str, list[str]] = {
    "tv": ["分辨率", "刷新率", "背光", "色域", "屏幕"],
    "air_conditioner": ["制冷量", "匹数", "额定", "噪音", "能效"],
    "refrigerator": ["总容积", "冷冻", "耗电", "能效", "冷藏"],
    "washer": ["额定容量", "额定功率", "水效", "脱水", "容量"],
    "smart_lock": ["锁芯", "指纹", "电池"],
    "monitor": ["分辨率", "刷新率", "响应"],
}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--max-docs", type=int, default=0)
    ap.add_argument("--category", default="", help="仅处理指定品类")
    ap.add_argument("--report", type=Path, help="保存本次抽取记录，便于独立核验")
    args = ap.parse_args()

    import pymupdf

    from tclkb.config.loader import get_registry
    from tclkb.extract.line_table import extract_line_tables
    from tclkb.extract.energy_label import extract_energy_params
    from tclkb.extract.params import extract_table_params
    from tclkb.extract.table import extract_tables
    from tclkb.normalize.model import resolve
    from tclkb.storage import pg

    reg = get_registry()
    if args.category and args.category not in reg.ids:
        ap.error(f"未知品类：{args.category}")
    pg.load_env()

    print(f"\n{'#' * 74}\n#  Step 3 · 参数入库\n{'#' * 74}\n")

    # 文档级型号/品类：从 manuals.jsonl 拿（比文件名可靠）
    # ⚠️ 品类优先用语料里记录的 category_id，不用文件名前缀推断 ——
    #    "用来源标签推断数据属性"是 docs/03 §6.4 坑2 踩过的：
    #    文件名前缀只说明"怎么存的"，不说明"它是什么品类"。
    meta: dict[str, tuple[str, str]] = {}
    doc_meta: dict[str, dict] = {}
    for line in (PARSED / "manuals.jsonl").open(encoding="utf-8"):
        d = json.loads(line)
        name = Path(d.get("source_path") or "").name
        if name:
            meta[name] = (d["meta"].get("model", ""), d.get("category_id") or "")
            doc_meta[name] = d

    files = sorted(MANUALS.glob("*.pdf"))
    if args.max_docs:
        files = files[: args.max_docs]

    # 商城扩容下载的新品说明书不在 manuals.jsonl 里（那是 step2c 的产物），
    # 用 shop_fetch_manuals.py 落的 sidecar 还原真实型号；文件名里的型号可能被 safe_name 改过。
    sidecar = MANUALS / "_downloaded_meta.json"
    if sidecar.exists():
        for name, d in json.loads(sidecar.read_text(encoding="utf-8")).items():
            meta.setdefault(name, (d.get("model", ""), d.get("category_id", "")))
            doc_meta.setdefault(name, {"title": d.get("title") or name,
                                       "source_url": d.get("source_url")})

    n_doc = n_prod = n_param = 0
    skipped = Counter()
    per_cat = Counter()
    unique_models: set[tuple[str, str]] = set()
    report = []

    for f in files:
        # 品类识别：语料记录的 category_id 优先，文件名前缀兜底
        # （兜底是为了兼容磁盘上"下了但没进语料"的 PDF）
        model, doc_cat = meta.get(f.name, ("", ""))
        cat = doc_cat if doc_cat in reg.ids else None
        if not cat:
            for k in KW:
                if f.name.startswith(k):
                    cat = k
                    break
        if not cat:
            skipped["品类未识别"] += 1
            continue
        if args.category and cat != args.category:
            continue
        catdef = reg.get(cat)
        dm = resolve(model, source_section=None)
        if not dm and cat != "air_conditioner":
            skipped["文档级型号解析失败"] += 1
            continue

        recs = []
        try:
            doc = pymupdf.open(f)
        except Exception as e:  # noqa: BLE001
            # 保留异常类型：和 step3_spec_census 的标准一致，
            # "打不开"和"不是 PDF"是两种完全不同的故障
            skipped[f"PDF 打不开({type(e).__name__})"] += 1
            continue
        for i in range(min(len(doc), SCAN_PAGES)):
            if cat == "air_conditioner":
                # 专用语义标签解析先于文本关键词过滤：路径文字页没有文本层。
                recs += extract_energy_params(
                    doc, i, reg=reg, doc_model=model,
                    cache_dir=PROJECT_ROOT / "data" / "extracted" / "energy_ocr")
            if not dm:
                continue
            if not any(k in doc[i].get_text() for k in KW[cat]):
                continue
            for t in extract_tables(doc[i], i + 1):
                if t.n_rows < 2 or t.n_cols < 2:
                    continue
                recs += extract_table_params(t, catdef, page=i + 1, doc_models=dm)
            # 无线框转置规格表（洗衣机实测 L1/L2 全败的那一类）：
            # 行级投影追加尝试。扫描版无文本行 → 自然返回空，不影响。
            for t in extract_line_tables(doc[i], i + 1, category_id=cat):
                recs += extract_table_params(t, catdef, page=i + 1, doc_models=dm)
        doc.close()

        if not recs:
            skipped["无参数记录"] += 1
            continue

        n_doc += 1
        # 按 (型号, 参数) 去重（同一份文档里同一参数可能出现在多张表）
        uniq: dict[tuple[str, str], object] = {}
        for r in recs:
            if not r.param_key or not r.value_raw:
                continue
            key = (r.model_normalized, r.param_key)
            if key not in uniq or (r.table_source == "energy_label"
                                   and uniq[key].table_source != "energy_label"):
                uniq[key] = r
        unique_models.update((cat, k[0]) for k in uniq)
        report.extend({"document": f.name, **r.to_dict()} for r in uniq.values())

        if args.dry_run:
            n_prod += len({k[0] for k in uniq})
            n_param += len(uniq)
            per_cat[cat] += len(uniq)
            continue

        # ---- 真写库 ----
        with pg.connect() as conn, conn.cursor() as cur:
            source = doc_meta.get(f.name, {})
            checksum = hashlib.sha256(f.read_bytes()).hexdigest()
            cur.execute("""
                INSERT INTO documents (category_id, doc_type, title, source_path,
                                       source_url, checksum, status)
                VALUES (%s,'manual',%s,%s,%s,%s,'extracted')
                ON CONFLICT (checksum) WHERE checksum IS NOT NULL DO UPDATE SET
                    title=EXCLUDED.title, source_path=EXCLUDED.source_path,
                    source_url=COALESCE(EXCLUDED.source_url,documents.source_url),
                    status='extracted', updated_at=now()
                RETURNING id
            """, (cat, source.get("title") or f.stem,
                  str(f.relative_to(PROJECT_ROOT)), source.get("source_url") or None,
                  checksum))
            source_doc_id = cur.fetchone()[0]
            for model_norm, group in _group_by_model(uniq).items():
                m = group[0]
                cur.execute("""
                    INSERT INTO products (category_id, model, model_normalized,
                                          series, size_hint, status)
                    VALUES (%s,%s,%s,%s,%s,'on_sale')
                    ON CONFLICT (category_id, model_normalized) DO UPDATE SET
                        model = EXCLUDED.model,
                        series = EXCLUDED.series,
                        size_hint = EXCLUDED.size_hint
                    RETURNING id
                """, (cat, m.model_raw, model_norm, m.series or None,
                      m.size_hint or None))
                pid = cur.fetchone()[0]
                n_prod += 1

                for r in group:
                    cur.execute("""
                        INSERT INTO product_parameters
                            (product_id, category_id, parameter_key,
                             value_raw, value_num, value_text,
                             source_page, value_source, confidence,
                             source_doc_id,source_bbox,source_excerpt)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                        ON CONFLICT (product_id, parameter_key) DO UPDATE SET
                            value_raw = EXCLUDED.value_raw,
                            value_num = EXCLUDED.value_num,
                            value_text = EXCLUDED.value_text,
                            source_page = EXCLUDED.source_page,
                            value_source = EXCLUDED.value_source,
                            confidence = EXCLUDED.confidence,
                            source_doc_id = EXCLUDED.source_doc_id,
                            source_bbox = EXCLUDED.source_bbox,
                            source_excerpt = EXCLUDED.source_excerpt
                    """, (pid, cat, r.param_key, r.value_raw,
                          r.value_num, r.value_text, r.page,
                          r.table_source or "table", r.confidence, source_doc_id,
                          json.dumps(r.source_bbox) if r.source_bbox else None,
                          r.source_excerpt or f"{r.model_raw} · {r.param_raw}：{r.value_raw}"))
                    n_param += 1
                    per_cat[cat] += 1

    print(f"{'=' * 74}")
    if args.dry_run:
        print("（dry-run，未写库）")
    print(f"  有参数产出的文档 : {n_doc} 份")
    print(f"  产品记录（按文档）: {n_prod} 条")
    print(f"  不重复型号       : {len(unique_models)} 个")
    print(f"  参数记录         : {n_param} 条")
    print(f"\n  按品类：")
    for c, n in per_cat.most_common():
        print(f"    {c:<18}{n} 条")
    if skipped:
        print(f"\n  跳过原因：")
        for k, v in skipped.most_common():
            print(f"    {k:<20}{v}")
    print(f"{'=' * 74}")
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                               encoding="utf-8")

    if not args.dry_run:
        # 刷新物化视图：EAV 写入 + 宽表查询的架构下，
        # 只写不刷 = mv_tv_params 永远是旧数据（查得到、格式对、值是旧的）
        print()
        pg.refresh_materialized_views()
        h = pg.health()
        print(f"\n  库内现状：products={h['row_counts'].get('products', 0)} "
              f"product_parameters={h['row_counts'].get('product_parameters', 0)}")
    return 0


def _group_by_model(uniq: dict):
    """按型号分组，保持顺序。"""
    out: dict[str, list] = {}
    for (model_norm, _key), r in uniq.items():
        out.setdefault(model_norm, []).append(r)
    return out


if __name__ == "__main__":
    raise SystemExit(main())
