#!/usr/bin/env python3
"""
Step 4 · 建索引 + 文档问答（BM25）。

跑法：
    # 建索引
    /Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3 scripts/step4_build_index.py

    # 问一句
    /Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3 scripts/step4_build_index.py --ask "冰箱结霜怎么办"

设计：这一步只做「检索」，不做「生成」。
      先把"能不能找到相关内容"验证掉，再接 LLM 生成。
      否则检索没做好就上 LLM，出了问题分不清是检索错还是生成错。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

PARSED = PROJECT_ROOT / "data" / "parsed"
INDEX_PATH = PROJECT_ROOT / "data" / "index" / "bm25.json"
LINE = "=" * 74


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ask", default="", help="问一句（建完索引后直接检索）")
    ap.add_argument("--top-k", type=int, default=5)
    ap.add_argument("--category", default="", help="限定品类")
    args = ap.parse_args()

    from tclkb.ingest.uif import ParsedDoc
    from tclkb.retrieve.bm25 import BM25Index
    from tclkb.retrieve.chunker import chunk_document, strip_boilerplate_corpus

    print(f"\n{'#' * 74}\n#  Step 4 · 建索引 + 文档问答\n{'#' * 74}\n")

    # ---------- 读语料 ----------
    docs: list[ParsedDoc] = []
    for name in ("manuals.jsonl", "blog.jsonl", "products.jsonl"):
        p = PARSED / name
        if not p.exists():
            continue
        for line in p.open(encoding="utf-8"):
            docs.append(ParsedDoc.from_dict(json.loads(line)))
    print(f"语料：{len(docs)} 份文档")

    # ---------- 切块 ----------
    all_chunks = []
    for d in docs:
        all_chunks.extend(chunk_document(d))
    # 跨文档去模板（站点导航/页脚）—— 必须在 overlap 前、建索引前
    all_chunks = strip_boilerplate_corpus(all_chunks)
    print(f"切块：{len(all_chunks)} 块")
    lens = [len(c.text) for c in all_chunks]
    if lens:
        print(f"  块长  平均 {sum(lens)//len(lens)} 字 / 最短 {min(lens)} / 最长 {max(lens)}")

    # ---------- 建索引 ----------
    idx = BM25Index()
    idx.build(all_chunks)
    INDEX_PATH.parent.mkdir(parents=True, exist_ok=True)
    idx.save(INDEX_PATH)
    st = idx.stats()
    print(f"\n索引已存 → {INDEX_PATH.relative_to(PROJECT_ROOT)}")
    print(f"  {st['chunks']} 块 / 词表 {st['vocab']} / 平均块长 {st['avg_len']}")
    print(f"  按类型: {st['by_doc_type']}")

    # ---------- 问答 ----------
    questions = [args.ask] if args.ask else [
        "冰箱结霜怎么办",
        "电视怎么连接网络",
        "洗衣机不进水是什么原因",
        "空调显示 E5 是什么意思",
        "55C11 支持 HDMI 2.1 吗",
    ]
    for q in questions:
        if not q:
            continue
        print(f"\n{LINE}\n问：{q}\n{LINE}")
        where = {"category_id": args.category} if args.category else None
        hits = idx.search(q, top_k=args.top_k, where=where)
        if not hits:
            print("  （未检索到相关内容）")
            continue
        for rank, (c, s) in enumerate(hits, 1):
            src = c.doc_title or Path(c.source_path or "").stem
            loc = f"p{c.page}" if c.page else ""
            print(f"\n  [{rank}] 相关度 {s:.2f}  {src} {loc}  [{c.doc_type}]")
            txt = c.text.replace("\n", " ")
            print(f"      {txt[:190]}{'…' if len(txt) > 190 else ''}")
            if c.heading:
                print(f"      所属章节：{c.heading[:40]}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
