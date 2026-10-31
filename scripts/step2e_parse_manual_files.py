#!/usr/bin/env python3
"""Step 2e · 增量解析磁盘上已有的说明书 PDF（不联网、不下载）。

背景
----
data/parsed/manuals.jsonl 由 step2d_build_corpus.py 生成，但 step2d 的输入是
data/raw/manuals_index.jsonl，且每个品类只取前 N 份；后来通过
shop_fetch_manuals.py 下载的新品说明书虽然已经躺在 data/raw/manuals/ 下，
却永远进不了语料 —— 于是 step4_build_index.py 建出的 BM25 里查不到这些型号，
Agent 的 search_docs 对它们只能拒答。

本脚本只做一件事：把「磁盘上有、语料里没有」的 PDF 增量解析进
data/parsed/manuals.jsonl。

⚠️ 它不读远程索引、不下载任何文件。用户已明确要求停止抓取，
   新增 PDF 只能由人工放进 data/raw/manuals/。

型号与品类的来源（按可信度排序）
--------------------------------
1) data/raw/manuals/_downloaded_meta.json —— shop_fetch_manuals.py 落的 sidecar，
   带 category_id / model / source_url，最可靠；
2) 文件名前缀 <category_id>_<safe_name(model)>.pdf —— 兜底；
3) 两者都识别不出（例如 None_ 前缀的抽油烟机/燃气灶，不属于 6 个受支持品类）
   → 跳过并在汇总里报告，不猜测品类。

用法
----
    python scripts/step2e_parse_manual_files.py            # 真跑
    python scripts/step2e_parse_manual_files.py --dry-run  # 只列出计划
    python scripts/step2e_parse_manual_files.py --limit 5  # 先试 5 份

产出
----
    data/parsed/manuals.jsonl   追加缺失文档（一行一份说明书的 UIF）
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

# 说明书 PDF 目录：唯一的数据来源，脚本只读不写
MANUAL_DIR = PROJECT_ROOT / "data" / "raw" / "manuals"
# 语料输出路径：与 step2d 相同，追加模式写入
OUT = PROJECT_ROOT / "data" / "parsed" / "manuals.jsonl"
# shop_fetch_manuals.py 落盘的元信息 sidecar，键是 PDF 文件名
SIDECAR = MANUAL_DIR / "_downloaded_meta.json"

# 受支持的 6 个品类：只有这些品类的文档下游（step3/检索/Agent）才认。
# 顺序按前缀长度降序：文件名是 "<category>_<model>.pdf"，
# 而 air_conditioner / smart_lock 自身含下划线，必须按最长前缀匹配，
# 不能简单 split("_", 1)（会把 air_conditioner_X 拆成 "air"）。
CATEGORY_IDS = ("air_conditioner", "monitor", "refrigerator", "smart_lock", "tv", "washer")
CATEGORY_PREFIXES = tuple(sorted(CATEGORY_IDS, key=len, reverse=True))


def split_prefix(pdf_name: str) -> tuple[str, str]:
    """把文件名拆成 (品类前缀, 其余部分)；前缀不匹配时返回 ("", 原名)。

    例：air_conditioner_KFR-26GW_AD2a+B1.pdf → ("air_conditioner", "KFR-26GW_AD2a+B1")
        smart_lock_AI8-E2.pdf               → ("smart_lock", "AI8-E2")
    """
    for prefix in CATEGORY_PREFIXES:
        marker = prefix + "_"
        if pdf_name.startswith(marker):
            return prefix, pdf_name[len(marker):]
    return "", pdf_name

# 解析链路参数：文字链路优先；文字不足时降级 OCR
OCR_DPI = 200          # OCR 渲染分辨率，越高越准但越慢
OCR_MAX_PAGES = 30     # 单份文档最多 OCR 的页数，避免扫描版拖死整轮
MIN_TEXT_CHARS = 1200  # 文字链路至少拿到这么多字才算可用，否则转 OCR（扫描版常只剩页眉水印）


def load_corpus_paths(path: Path) -> set[Path]:
    """读出语料里已存在的 source_path（解析成绝对路径）用于去重。

    语料里同时存在「绝对路径」和「相对路径」两种历史写法，
    直接比较字符串会漏判；统一 resolve 后再比较。
    """
    done: set[Path] = set()
    if not path.exists():
        return done
    for line in path.open(encoding="utf-8"):
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            # 坏行（写一半中断等）跳过即可，不影响其余文档
            continue
        source_path = record.get("source_path") or ""
        if source_path:
            done.add(Path(source_path).resolve())
    return done


def load_sidecar() -> dict[str, dict]:
    """读 shop_fetch_manuals.py 的 sidecar：文件名 → {category_id, model, source_url, title}。

    文件不存在时返回空字典，让脚本退回到「文件名前缀」兜底逻辑。
    """
    if not SIDECAR.exists():
        return {}
    try:
        data = json.loads(SIDECAR.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def derive_category(pdf_name: str, sidecar: dict[str, dict]) -> str:
    """确定文档品类：sidecar 优先，其次文件名前缀。

    返回空串表示无法确定 —— 调用方必须跳过，不能猜。
    为什么不能猜：品类决定下游的过滤与展示，猜错会让答案张冠李戴。
    """
    entry = sidecar.get(pdf_name) or {}
    category = entry.get("category_id") or ""
    if category in CATEGORY_IDS:
        return category
    prefix, _ = split_prefix(pdf_name)
    return prefix if prefix in CATEGORY_IDS else ""


def derive_model(pdf_path: Path, sidecar: dict[str, dict]) -> str:
    """确定型号：sidecar 优先，其次去掉 <category>_ 前缀与 .pdf 后缀。

    文件名里的型号可能被 safe_name 改写过（"/" → "_"），
    因此 sidecar 缺失时得到的型号只是近似值，仅用于标题与检索的粗匹配。
    """
    entry = sidecar.get(pdf_path.name) or {}
    model = (entry.get("model") or "").strip()
    if model:
        return model
    prefix, rest = split_prefix(pdf_path.stem)
    return rest if prefix else pdf_path.stem


def parse_one(pdf_path: Path, category_id: str, model: str, source_url: str):
    """解析一份 PDF：先走文字链路，文字不足再降级 OCR。

    返回 (ParsedDoc | 无, 使用的链路名, 失败原因)。
    失败原因非空即视为失败；链路名用于统计与排查。

    除了「文字链路返回 None」，「文字太少」也要转 OCR：
    扫描版 PDF 常带一层零星文字（页眉/水印），parse_pdf 的
    min_avg_chars 能过，但整份只有几百字，对检索毫无价值。
    """
    from tclkb.ingest.pdf_parser import parse_pdf

    text_doc, _quality = parse_pdf(
        pdf_path,
        source_url=source_url,
        category_id=category_id,
        model=model,
    )
    if text_doc is not None and text_doc.char_count >= MIN_TEXT_CHARS:
        return text_doc, "text", ""

    # 文字链路失败或内容过少 → OCR 兜底。
    # OCR 依赖较重，缺失时按失败处理，不把整个脚本拖崩；
    # 但若文字链路已拿到「少量可用内容」，OCR 不可用时仍退回它，不至于一份都不进。
    try:
        from tclkb.ingest.ocr import ocr_pdf
    except Exception as exc:  # noqa: BLE001 - 引擎缺失/初始化失败都算不可用
        if text_doc is not None:
            return text_doc, "text", ""
        return None, "ocr", f"OCR 不可用: {type(exc).__name__}"

    doc, result = ocr_pdf(
        pdf_path,
        source_url=source_url,
        category_id=category_id,
        model=model,
        dpi=OCR_DPI,
        max_pages=OCR_MAX_PAGES,
    )
    if doc is None:
        if text_doc is not None:
            return text_doc, "text", ""
        return None, "ocr", f"OCR 失败: {(result.error or '未知')[:60]}"
    doc.meta["ocr_lines"] = result.total_lines
    return doc, "ocr", ""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="只列出待解析文件，不做任何写盘")
    parser.add_argument("--limit", type=int, default=0, help="最多处理 N 份（0 = 不限），用于小批试跑")
    args = parser.parse_args()

    print(f"\n{'#' * 70}\n#  Step 2e · 增量解析磁盘说明书\n{'#' * 70}\n")

    if not MANUAL_DIR.exists():
        print(f"❌ 目录不存在：{MANUAL_DIR}")
        return 1

    done_paths = load_corpus_paths(OUT)
    sidecar = load_sidecar()
    all_pdfs = sorted(MANUAL_DIR.glob("*.pdf"))

    # 计划表：只收集「磁盘上有 + 语料里没有 + 品类可识别」的 PDF
    plan: list[tuple[Path, str, str, str]] = []   # (路径, 品类, 型号, 原始URL)
    skipped: list[tuple[str, str]] = []           # (文件名, 跳过原因)

    for pdf in all_pdfs:
        if pdf.resolve() in done_paths:
            continue
        category = derive_category(pdf.name, sidecar)
        if not category:
            skipped.append((pdf.name, "品类未识别"))
            continue
        entry = sidecar.get(pdf.name) or {}
        plan.append((pdf, category, derive_model(pdf, sidecar), entry.get("source_url") or ""))

    if args.limit:
        plan = plan[: args.limit]

    print(f"PDF 总数：{len(all_pdfs)}  已在语料：{len(done_paths)}  "
          f"本次待解析：{len(plan)}  跳过：{len(skipped)}")
    if skipped:
        print("\n跳过明细：")
        for name, why in skipped:
            print(f"  {name:<44}{why}")

    if args.dry_run:
        print("\n[dry-run] 待解析列表：")
        for pdf, category, model, _ in plan:
            print(f"  {category:<16}{model:<28}{pdf.name}")
        return 0

    if not plan:
        print("\n没有需要解析的文档。")
        return 0

    stats: Counter = Counter()
    failures: list[tuple[str, str]] = []
    records: list[dict] = []

    for index, (pdf, category, model, source_url) in enumerate(plan, 1):
        tag = f"  [{index}/{len(plan)}] {model[:26]:<28}"
        doc, chain, error = parse_one(pdf, category, model, source_url)
        if doc is None:
            stats["解析失败"] += 1
            failures.append((pdf.name, error))
            print(f"{tag}✗ {error}")
            continue

        # 补齐 step2d 会写入的 meta 字段，保证下游（切块/入库）看到同样的结构
        doc.meta.update({
            "chain": chain,
            "model": model,
            "size_kb": pdf.stat().st_size // 1024,
            "api_category": "",
            "protype_id": "",
        })
        records.append(doc.to_dict())
        stats[f"入库({chain})"] += 1
        print(f"{tag}{len(doc.blocks):>4}块 {doc.char_count:>6}字  [{chain}]")

    if records:
        mode = "a" if OUT.exists() else "w"
        OUT.parent.mkdir(parents=True, exist_ok=True)
        with OUT.open(mode, encoding="utf-8") as stream:
            for record in records:
                stream.write(json.dumps(record, ensure_ascii=False) + "\n")

    print(f"\n{'=' * 70}\n汇总\n{'=' * 70}")
    for key, value in stats.most_common():
        print(f"  {key:<12}{value:>5}")
    print(f"  追加写入   {len(records):>5}  → {OUT.relative_to(PROJECT_ROOT)}")
    if failures:
        print(f"\n失败 {len(failures)} 份（前 10）：")
        for name, why in failures[:10]:
            print(f"  {name:<44}{why}")
    if skipped:
        print(f"跳过 {len(skipped)} 份（品类未识别，需人工确认是否属于受支持品类）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
