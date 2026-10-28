#!/usr/bin/env python3
"""Offline fault-code order/identity regressions. No PG, cloud or index writes.

--snapshot prints exact per-case observations and totals (use before/after).
--manuals-dir optionally checks the real, read-only source PDFs as well.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser()
parser.add_argument("--snapshot", action="store_true")
parser.add_argument("--source-root", type=Path, default=ROOT,
                    help="Read-only project root for an independently frozen baseline")
parser.add_argument("--manuals-dir", type=Path, default=ROOT / "data/raw/manuals")
arguments, remaining = parser.parse_known_args()
SOURCE_ROOT = arguments.source_root.resolve()
MANUALS_DIR = arguments.manuals_dir
sys.path.insert(0, str(SOURCE_ROOT / "src"))
from tclkb.retrieve.bm25 import BM25Index
from tclkb.retrieve.chunker import Chunk
from tclkb.retrieve.hybrid import (HybridIndex, code_tokens, fault_codes,
                                  has_exact_code, is_fault_model,
                                  query_identifiers)


CODE_CASES = [
    # New explicit code-first classifications, without a bare-right-trigger rule.
    ("E0故障码是什么问题", ["E0"]),
    ("E5是什么故障", ["E5"]),
    ("空调E5是什么故障", ["E5"]),
    ("E5/E6是什么故障", ["E5", "E6"]),
    ("E5/E6故障码是什么意思", ["E5", "E6"]),
    ("e5 是什么故障？", ["E5"]),
    ("E0：故障代码是什么意思", ["E0"]),
    ("E6错误码怎么解决", ["E6"]),
    ("E5代表什么故障", ["E5"]),
    ("E5表示哪种错误", ["E5"]),
    ("E5是哪一种故障", ["E5"]),
    ("E50是什么故障", ["E50"]),
    # Direct postfix questions from the user review; no code-prefix allowlist.
    ("空调E5故障怎么处理", ["E5"]),
    ("E5错误怎么办", ["E5"]),
    ("E5代码是什么意思", ["E5"]),
    # Existing trigger + intervening-gap semantics must remain identical.
    ("空调显示 E5 是什么意思", ["E5"]),
    ("空调故障E5/E6怎么办", ["E5", "E6"]),
    ("空调报E5是什么问题", ["E5"]),
    ("空调报 E5 怎么办", ["E5"]),
    ("故障代码为：E0", ["E0"]),
    ("C11显示E5是什么意思", ["E5"]),
    ("C11出现了错误代码E5", ["E5"]),
    ("报E5，错误E6", ["E5", "E6"]),
    # Product ownership / trigger locality and phrase boundaries.
    ("C11的故障", []),
    ("C11显示效果怎么样", []),
    ("C11出现什么故障", []),
    ("C11故障维修", []),
    ("C11的故障代码列表", []),
    ("C11代码是什么", []),
    ("C11的故障怎么处理", []),
    ("C11的错误怎么办", []),
    ("C11的代码是什么意思", []),
    ("C11故障维修怎么办", []),
    ("C11代码是什么功能", []),
    ("C11显示效果错误怎么办", []),
    # Protect only direct-handling / code-meaning suffixes using explicit
    # category/model syntax. A short token alone remains ambiguous.
    ("电视C11故障怎么处理", []),
    ("电视型号C11错误怎么办", []),
    ("电视C11代码是什么意思", []),
    ("TV C11错误怎么办", []),
    ("智屏C11故障如何排查", []),
    ("型号C11故障怎么处理", []),
    ("产品型号C11错误怎么办", []),
    ("这款C11代码是什么意思", []),
    ("这台C11故障怎么处理", []),
    ("空调E5错误怎么办", ["E5"]),
    ("空调E5代码是什么意思", ["E5"]),
    # Strong explicit classification and existing preceding-trigger rules
    # are intentionally unchanged even beside a product-shaped token.
    ("电视C11故障码是什么意思", ["C11"]),
    ("电视C11是什么故障", ["C11"]),
    ("电视C11显示E5错误怎么办", ["E5"]),
    ("电视C11的显示问题", []),
    ("故障，产品C11显示效果怎么样", []),
    ("E5的故障", []),
    ("E5", []),
    # Decimal suffix / complete composite model remains indivisible.
    ("E5.1是什么故障", []),
    ("E5.1故障码是什么", []),
    ("故障E5.1", []),
    ("KFR-35GW/E5是什么故障", []),
    ("KFR-35GW/E5故障码是什么", []),
    ("KFR-35GW/E5 出现故障", []),
    ("故障KFR-35GW/E5", []),
    ("E5A是什么故障", []),
    ("故障E5A", []),
    ("E5.1故障怎么处理", []),
    ("KFR-35GW/E5错误怎么办", []),
    ("E5A代码是什么意思", []),
]


def observations():
    rows = [{"question": question, "expected": expected,
             "actual": fault_codes(question)} for question, expected in CODE_CASES]
    for row in rows:
        row["passed"] = row["actual"] == row["expected"]
    source = SOURCE_ROOT / "src/tclkb/retrieve/hybrid.py"
    return {"source_root": str(SOURCE_ROOT),
            "hybrid_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "cases": rows, "passed": sum(row["passed"] for row in rows),
            "total": len(rows)}


class FaultOrderChecks(unittest.TestCase):
    def test_order_and_boundary_matrix(self):
        for question, expected in CODE_CASES:
            with self.subTest(question=question):
                self.assertEqual(fault_codes(question), expected)

    def test_model_filter_keeps_real_identity_and_removes_explicit_codes(self):
        for question in ("C11的故障", "C11显示效果怎么样", "C11的故障代码列表",
                         "C11故障维修", "C11代码是什么", "C11的故障怎么处理",
                         "C11的错误怎么办", "C11的代码是什么意思",
                         "电视C11故障怎么处理", "电视型号C11错误怎么办",
                         "电视C11代码是什么意思", "TV C11错误怎么办"):
            with self.subTest(question=question):
                models, codes = query_identifiers(question)
                self.assertIn("C11", models)
                self.assertEqual(codes, [])
        for question, codes in (("E0故障码是什么问题", ["E0"]),
                                ("E5是什么故障", ["E5"]),
                                ("空调E5故障怎么处理", ["E5"]),
                                ("E5错误怎么办", ["E5"]),
                                ("E5代码是什么意思", ["E5"]),
                                ("E5/E6是什么故障", ["E5", "E6"])):
            with self.subTest(question=question):
                models, actual = query_identifiers(question)
                self.assertEqual(actual, codes)
                self.assertFalse(any(code in models for code in codes))
        models, codes = query_identifiers("C11显示E5是什么意思")
        self.assertEqual(codes, ["E5"])
        self.assertIn("C11", models)

    def test_postfix_handling_grammar_is_not_a_code_allowlist(self):
        # Both E0 and E6 also appear on the independently checked real p17.
        # Classification must depend on the phrase, not E5 or an E-prefix rule.
        for code in ("E0", "E6", "F123", "ab45"):
            for suffix in ("故障怎么处理", "错误怎么办", "代码是什么意思",
                           "故障如何排查", "错误怎么解决"):
                with self.subTest(code=code, suffix=suffix):
                    self.assertEqual(fault_codes(code + suffix), [code.upper()])

    def test_product_prefix_protection_reads_category_configuration(self):
        # A new category and regex must work without Python category/model
        # lists. Full-token matching also rejects misleading partial models.
        category = SimpleNamespace(name="样机", display_name="示例设备",
                                   aliases=["Custom Unit"],
                                   context_hints=["演示屏"], model_excludes=[],
                                   model_patterns=[SimpleNamespace(regex=r"ZZ[0-9]{2}")])
        registry = SimpleNamespace(all=lambda: [category])
        with patch("tclkb.config.loader.get_registry", return_value=registry):
            for name in ("样机", "示例设备", "Custom Unit ", "演示屏"):
                with self.subTest(name=name):
                    self.assertEqual(fault_codes(name + "ZZ12错误怎么办"), [])
            self.assertEqual(fault_codes("样机ZZ123错误怎么办"), ["ZZ123"])
            self.assertEqual(fault_codes("样机E5错误怎么办"), ["E5"])
            self.assertEqual(fault_codes("样机ZZ12故障码是什么"), ["ZZ12"])

    def test_exact_code_matching_does_not_borrow_prefix_or_model_component(self):
        self.assertTrue(has_exact_code("故障E5表示配置异常", "E5"))
        self.assertEqual(code_tokens("故障E5/E6，请查说明书"), ["E5", "E6"])
        for text in ("E50故障", "XE5", "E5A", "E51故障", "E5.1表示测试",
                     "KFR-35GW/E5 使用说明"):
            with self.subTest(text=text):
                self.assertFalse(has_exact_code(text, "E5"))

    def test_fault_model_requires_complete_code_identity(self):
        self.assertTrue(is_fault_model("E5", ["E5"]))
        self.assertTrue(is_fault_model("e5", ["E5"]))
        self.assertTrue(is_fault_model("E5/E6", ["E5", "E6"]))
        for raw in ("C11", "E50", "E5.1", "KFR-35GW/E5", "E5/E6"):
            with self.subTest(raw=raw):
                self.assertFalse(is_fault_model(raw, ["E5"]))

    def test_code_first_retrieval_finds_only_exact_source_without_cloud(self):
        # Fixed adversarial distractors prove the request does not retain E5
        # as a product model or match the numeric prefix of a longer code.
        chunks = [Chunk("E5 机型配置错误", category_id="air_conditioner", page=17),
                  Chunk("E0 室内外通信故障", category_id="air_conditioner", page=17),
                  Chunk("E50 故障，与E5不同", category_id="air_conditioner", page=1),
                  Chunk("E5.1 表示测试故障", category_id="air_conditioner", page=2),
                  Chunk("KFR-35GW/E5 使用说明", category_id="air_conditioner", page=3)]
        # Keep E50 distractor free of a separate literal E5 token.
        chunks[2].text = "E50 故障，另一码型"
        bm25 = BM25Index()
        bm25.build(chunks)
        with patch("tclkb.retrieve.embedding.CloudEmbedding.query",
                   side_effect=AssertionError("cloud forbidden")), \
             patch("tclkb.storage.pg.connect", side_effect=AssertionError("PG forbidden")):
            index = HybridIndex(bm25, vectors=None)
            for question, code, source in (("E5是什么故障", "E5", chunks[0]),
                                            ("空调E5故障怎么处理", "E5", chunks[0]),
                                            ("E5错误怎么办", "E5", chunks[0]),
                                            ("E5代码是什么意思", "E5", chunks[0]),
                                            ("E0故障码是什么问题", "E0", chunks[1])):
                with self.subTest(question=question):
                    hits = index.search(question, 10, {"category_id":"air_conditioner"})
                    self.assertEqual([chunk for chunk, _score in hits], [source])
                    self.assertTrue(all(has_exact_code(chunk.text, code) for chunk,_ in hits))

    def test_real_pdf_source_tokens(self):
        manuals = MANUALS_DIR
        if not manuals.is_dir():
            self.skipTest("Pass --manuals-dir to check existing real PDFs read-only")
        import pymupdf
        with pymupdf.open(manuals / "air_conditioner_KFR-51LW_JV2Ea_B2.pdf") as doc:
            page = doc[16].get_text()
            self.assertIn("E0  室内外通信故障", page)
            self.assertIn("E5  机型配置错误", page)
            self.assertTrue(has_exact_code(page, "E0"))
            self.assertTrue(has_exact_code(page, "E5"))
        with pymupdf.open(manuals / "tv_LE32C11_B32F729B_Y32G1B_Y32G33_L32F1B.pdf") as doc:
            self.assertIn("LE32C11", doc[0].get_text())


if __name__ == "__main__":
    if arguments.snapshot:
        print(json.dumps(observations(), ensure_ascii=False, indent=2))
    else:
        unittest.main(argv=[sys.argv[0], *remaining], verbosity=2)
