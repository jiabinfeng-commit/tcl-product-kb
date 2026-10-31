#!/usr/bin/env python3
"""P3 · 导购 Agent / RAG 回归（本地 DB + 本地索引；零网络、零云模型）。

覆盖：
  ① 约束抽取：预算写法、品类识别、尺寸/容量/匹数/公斤、能效、模糊品类；
  ② 19 条金标题：返回模式、拒答与否、抽取结果是否符合预期；
  ③ 候选硬约束：品类、预算、有货、槽位必须 match 或显式 unknown，不得静默丢弃；
  ④ 事实可核对：每条 parameter 事实逐条回查 product_parameters 与页码/文档；
     价格、库存事实回查 shop_sku / shop_inventory 演示表；
  ⑤ 拒答可执行：无候选时给出放宽建议，不编造型号；
  ⑥ RAG：故障/说明书类问题返回原文、页码与出处；空查询不编造；
  ⑦ 同一输入结果确定；HTTP 契约与参数校验；
  ⑧ 工具层：注册表/schema/Pydantic 校验，search_products 与导购结果一致，
     compare_products 的值与出处可回查，guide 返回工具调用 trace；
  ⑨ LLM 抽取：19 题录制回放与规则结果一致，模型失败/坏 JSON/越界字段回退规则，
     真实模型调用仅在 SHOP_LLM_LIVE=1 时执行。

跑法：
    /Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3 scripts/shop_check_phase3.py
"""

from __future__ import annotations

import json
import os
import re
import sys
import unittest
from functools import lru_cache
from pathlib import Path
from unittest.mock import patch

from pydantic import ValidationError

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from tclkb.shop import extractor, guide, knowledge, toolkit  # noqa: E402
from tclkb.storage import pg  # noqa: E402

# ------------------------------------------------------------
# 金标题：19 条覆盖选型、拒答、歧义与资料检索（与录制脚本共用）
# ------------------------------------------------------------
sys.path.insert(0, str(Path(__file__).resolve().parent))
from shop_gold import GOLD  # noqa: E402

_RESULTS: dict[str, dict] = {}


def run(question: str) -> dict:
    if question not in _RESULTS:
        _RESULTS[question] = guide.guide(question, limit=3)
    return _RESULTS[question]


def slots_of(result: dict) -> list[tuple[str, float]]:
    return [(s["kind"], s["value"]) for s in result["constraints"]["slots"]]


def db_rows(sql: str, args=None):
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute(sql, args or ())
        return cur.fetchall()


@lru_cache(maxsize=512)
def db_parameter(product_id: int, key: str) -> dict | None:
    rows = db_rows("""
        SELECT pp.value_text, pp.value_num, pp.source_page, d.title, d.id
          FROM product_parameters pp
          LEFT JOIN documents d ON d.id = pp.source_doc_id
         WHERE pp.product_id = %s AND pp.parameter_key = %s
         LIMIT 1
    """, (product_id, key))
    if not rows:
        return None
    text, number, page, title, doc_id = rows[0]
    return {"value_text": text, "value_num": number, "page": page,
            "doc_title": title, "doc_id": doc_id}


@lru_cache(maxsize=128)
def db_sku(sku_id: int) -> dict:
    rows = db_rows("""
        SELECT s.sale_price, COALESCE(SUM(i.quantity), 0)
          FROM shop_sku s LEFT JOIN shop_inventory i ON i.sku_id = s.id
         WHERE s.id = %s GROUP BY s.id, s.sale_price
    """, (sku_id,))
    sale, available = rows[0]
    return {"sale": float(sale), "available": int(available)}


def money_value(text: str) -> float:
    return float(re.sub(r"[^\d.]", "", text))


class ShopPhase3Checks(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        pg.load_env()

    # ---------- ① 抽取 ----------
    def test_01_budget_forms(self):
        cases = {
            "预算5000": (None, 5000.0),
            "3000-5000元": (3000.0, 5000.0),
            "5000以内": (None, 5000.0),
            "3000以上": (3000.0, None),
            "7000左右": (None, 7700.0),
            "1万以内": (None, 10000.0),
            "3000元的电视": (None, 3300.0),
        }
        for text, expected in cases.items():
            low, high, raw = guide.parse_budget(text)
            self.assertEqual((low, high), expected, f"预算抽取错误：{text}")
            self.assertTrue(raw, f"预算应保留原文：{text}")
        self.assertEqual(guide.parse_budget("我想买台电视")[0:2], (None, None))

    def test_02_gold_set_extraction(self):
        for case in GOLD:
            q = case["q"]
            result = run(q)
            with self.subTest(q=q):
                self.assertEqual(result["mode"], case.get("mode", "recommend"))
                self.assertEqual(result["refused"], case.get("refused", False))
                constraints = result["constraints"]
                self.assertIsNotNone(constraints)
                self.assertEqual(constraints["category"], case["category"],
                                 f"品类抽取错误：{q}")
                if "budget_max" in case:
                    self.assertAlmostEqual(
                        constraints["budget"]["max"], case["budget_max"], places=2)
                if "budget" in case:
                    self.assertEqual(
                        (constraints["budget"]["min"], constraints["budget"]["max"]),
                        case["budget"])
                if "slots" in case:
                    self.assertEqual(slots_of(result), case["slots"])
                if case.get("energy"):
                    self.assertEqual(constraints["energy_level"], case["energy"])
                if case.get("in_stock"):
                    self.assertTrue(constraints["in_stock"])
                if case.get("ambiguous"):
                    self.assertEqual(len(constraints["ambiguous_categories"]), 2)
                if case.get("asks_budget"):
                    self.assertIn("预算", result["next_question"])

    def test_03_unknown_category_and_empty_message(self):
        result = guide.guide("")
        self.assertTrue(result["refused"])
        self.assertEqual(result["candidates"], [])
        self.assertIn("家电", result["next_question"])

    # ---------- ② 候选硬约束 ----------
    def test_04_candidates_follow_constraints(self):
        checked = 0
        for case in GOLD:
            if case.get("mode") == "knowledge" or case.get("refused"):
                continue
            q = case["q"]
            result = run(q)
            constraints = result["constraints"]
            self.assertTrue(result["candidates"], f"应返回候选：{q}")
            for candidate in result["candidates"]:
                checked += 1
                self.assertEqual(candidate["category_id"], constraints["category"])
                if constraints["budget"]["max"] is not None:
                    self.assertLessEqual(candidate["price"]["sale"],
                                         constraints["budget"]["max"])
                if constraints["in_stock"]:
                    self.assertTrue(candidate["stock"]["in_stock"])
                # 每个槽位必须有结论：命中，或显式标注「暂未收录」。
                for slot in constraints["slots"]:
                    known = (slot["label"] in candidate["matched_slots"]
                             or slot["label"] in candidate["unknown_slots"])
                    self.assertTrue(known, f"槽位被静默丢弃：{q} / {slot['label']}")
                    if slot["label"] in candidate["unknown_slots"]:
                        unknown = [f for f in candidate["facts"]
                                   if f["kind"] == "unknown"
                                   and f.get("slot") == slot["label"]]
                        self.assertTrue(unknown, "未知槽位必须给出 unknown 事实")
                        self.assertEqual(unknown[0]["value"], "暂未收录")
        self.assertGreaterEqual(checked, 10, "至少核对 10 个候选")

    # ---------- ③ 事实可核对 ----------
    def test_05_parameter_facts_match_database(self):
        checked = 0
        for case in GOLD:
            if case.get("mode") == "knowledge":
                continue
            for candidate in run(case["q"])["candidates"]:
                for fact in candidate["facts"]:
                    if fact["kind"] == "identity":
                        # P9 起对外展示虚构型号；identity 事实也使用展示型号。
                        shown = candidate.get("display_model") or candidate["model"]
                        self.assertTrue(fact["note"].startswith(shown))
                        continue
                    if fact["kind"] != "parameter":
                        continue
                    checked += 1
                    row = db_parameter(candidate["product_id"], fact["key"])
                    self.assertIsNotNone(
                        row, f"事实在参数表找不到：{candidate['model']} / {fact['key']}")
                    if row["value_text"]:
                        self.assertEqual(fact["value"], row["value_text"],
                                         "参数事实与库内值不一致")
                    source = fact["source"] or {}
                    self.assertEqual(source.get("page"), row["page"],
                                     "页码与库内出处不一致")
                    self.assertEqual(source.get("doc_title"), row["doc_title"],
                                     "文档名与库内出处不一致")
                    if source.get("open_url"):
                        self.assertIn("/api/documents/", source["open_url"])
                        if row["page"]:
                            self.assertIn(f"page={row['page']}", source["open_url"])
        self.assertGreaterEqual(checked, 20, "至少核对 20 条参数事实")

    def test_06_price_and_stock_facts_match_demo_tables(self):
        checked = 0
        for case in GOLD:
            if case.get("mode") == "knowledge" or case.get("refused"):
                continue
            for candidate in run(case["q"])["candidates"]:
                facts = {f["key"]: f for f in candidate["facts"]}
                self.assertIn("sale_price", facts)
                self.assertIn("available", facts)
                sku = db_sku(candidate["sku_id"])
                self.assertEqual(money_value(facts["sale_price"]["value"]),
                                 round(sku["sale"]), "演示价与 shop_sku 不一致")
                if sku["available"] > 0:
                    self.assertEqual(money_value(facts["available"]["value"]),
                                     sku["available"], "演示库存与 shop_inventory 不一致")
                else:
                    self.assertEqual(facts["available"]["value"], "暂时缺货")
                self.assertTrue(candidate["price"]["is_mock"])
                self.assertTrue(candidate["stock"]["is_mock"])
                checked += 1
        self.assertGreaterEqual(checked, 10, "至少核对 10 个候选的价格与库存")

    # ---------- ④ 拒答 ----------
    def test_07_refusals_are_actionable(self):
        actionable = 0
        for case in GOLD:
            if not case.get("refused"):
                continue
            q = case["q"]
            result = run(q)
            with self.subTest(q=q):
                self.assertEqual(result["candidates"], [])
                self.assertTrue(result["reply"])
                self.assertNotIn("TCL ", result["reply"], "拒答里不应出现型号")
                if result["constraints"]["category"] and not case.get("ambiguous"):
                    self.assertGreater(len(result["relaxations"]), 0,
                                       "有品类但无候选时应给出放宽建议")
                    actionable += 1
                if case.get("ambiguous"):
                    self.assertIn("多个品类", result["reply"])
                if q == "我想买个礼物":
                    self.assertIn("哪类家电", result["reply"])
        self.assertGreaterEqual(actionable, 3)

    # ---------- ⑤ RAG ----------
    def test_08_knowledge_mode_returns_sourced_text(self):
        checked = 0
        for case in GOLD:
            if case.get("mode") != "knowledge":
                continue
            result = run(case["q"])
            with self.subTest(q=case["q"]):
                self.assertFalse(result["refused"])
                self.assertGreater(len(result["sources"]), 0)
                self.assertIn("原文", result["reply"])
                for source in result["sources"]:
                    self.assertTrue(source["text"].strip())
                    self.assertTrue(source["doc_title"])
                    self.assertGreaterEqual(source["score"], 0)
                self.assertTrue(any(s["page"] for s in result["sources"]),
                                "检索结果应带页码")
                self.assertTrue(any(s.get("open_url") for s in result["sources"]),
                                "检索结果应带可打开链接")
                checked += 1
        self.assertGreaterEqual(checked, 4)

    def test_09_empty_knowledge_does_not_invent(self):
        self.assertEqual(knowledge.search_docs(""), [])
        answer = knowledge.answer_from_docs("")
        self.assertTrue(answer["refused"])
        self.assertEqual(answer["sources"], [])
        self.assertIn("没有找到", answer["reply"])

    # ---------- ⑥ 确定性与 HTTP 契约 ----------
    def test_10_determinism(self):
        def stable(result: dict) -> str:
            # trace 里的耗时是测量值，不属于「结果」；其余字段必须逐字节一致。
            body = {key: value for key, value in result.items() if key != "trace"}
            return json.dumps(body, ensure_ascii=False, sort_keys=True)

        for case in GOLD[:8]:
            self.assertEqual(stable(run(case["q"])),
                             stable(guide.guide(case["q"], limit=3)),
                             f"结果不稳定：{case['q']}")

    def test_11_http_contract(self):
        from fastapi.testclient import TestClient
        from tclkb.serve.app import create_app
        # 不进入上下文：跳过生产启动（索引预热/上传 worker）。
        client = TestClient(create_app())

        response = client.post("/api/shop/guide",
                               json={"message": "300升左右的冰箱", "limit": 2})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertLessEqual(len(body["candidates"]), 2)
        self.assertEqual(body["constraints"]["category"], "refrigerator")
        self.assertIn("演示数据", body["notice"])
        self.assertEqual(body["extractor"]["source"], "rule")
        self.assertFalse(body["extractor"]["fallback"])

        self.assertEqual(client.post("/api/shop/guide",
                                     json={"message": "冰箱", "limit": 0}).status_code, 422)
        self.assertEqual(client.post("/api/shop/guide",
                                     json={"message": "冰箱", "limit": 7}).status_code, 422)
        self.assertEqual(client.post("/api/shop/guide", json={}).status_code, 422)
        self.assertEqual(client.post("/api/shop/guide",
                                     json={"message": "冰箱", "extractor": "magic"}).status_code,
                         422)
        self.assertEqual(client.get("/api/shop/guide").status_code, 405)

        knowledge_response = client.post(
            "/api/shop/knowledge",
            json={"query": "空调故障代码 E5 怎么处理", "top_k": 2})
        self.assertEqual(knowledge_response.status_code, 200)
        payload = knowledge_response.json()
        self.assertLessEqual(len(payload["sources"]), 2)
        self.assertEqual(payload["total"], len(payload["sources"]))
        self.assertIn("原文", payload["notice"])
        self.assertEqual(client.post("/api/shop/knowledge",
                                     json={"query": "x", "top_k": 9}).status_code, 422)

        tv_ids = [row[0] for row in db_rows("""
            SELECT p.id FROM products p JOIN shop_sku s ON s.product_id = p.id
             WHERE p.category_id = 'tv' LIMIT 2
        """)]
        compared = client.post("/api/shop/compare", json={"product_ids": tv_ids})
        self.assertEqual(compared.status_code, 200)
        self.assertTrue(compared.json()["found"])
        self.assertEqual(client.post("/api/shop/compare",
                                     json={"product_ids": [tv_ids[0]]}).status_code, 422)

    def test_12_no_llm_no_write(self):
        # 导购模块不依赖任何云模型客户端；阅读式调用不改商业表。
        import tclkb.shop.guide as module
        source = Path(module.__file__).read_text(encoding="utf-8")
        for name in ("openai", "anthropic", "requests.post"):
            self.assertNotIn(name, source, f"导购不应直接依赖 {name}")

        before = {t: db_rows(f"SELECT count(*) FROM {t}")[0][0]
                  for t in ("shop_cart", "shop_order", "conv_session", "conv_message")}
        run("300升左右的冰箱")
        run("空调故障代码 E5 怎么处理")
        after = {t: db_rows(f"SELECT count(*) FROM {t}")[0][0] for t in before}
        self.assertEqual(before, after)

    # ---------- ⑦ 工具层（P3-B1） ----------
    def test_13_tool_registry_and_validation(self):
        self.assertEqual([schema["name"] for schema in toolkit.schemas()],
                         ["search_products", "get_product",
                          "compare_products", "search_docs"])
        for schema in toolkit.schemas():
            self.assertTrue(schema["description"])
            self.assertIn("input_schema", schema)
            self.assertTrue(schema["input_schema"]["properties"])

        result = toolkit.run_tool("search_products", {
            "category_id": "refrigerator",
            "slots": [{"kind": "volume_l", "value": 300}],
            "limit": 2,
        })
        self.assertFalse(result["refused"])
        self.assertEqual(result["matched"], 2)
        # 品类总量随知识库扩容变化，与库内在售 SKU 数比对，不再写死 19。
        self.assertEqual(result["total_in_category"], db_rows(
            "SELECT count(*) FROM shop_sku WHERE category_id='refrigerator' "
            "AND status='on_sale'")[0][0])
        self.assertTrue(all(c["category_id"] == "refrigerator"
                            for c in result["candidates"]))

        invalid = [
            {"category_id": "tv", "limit": 9},
            {"category_id": "tv", "limit": 0},
            {"category_id": "phone"},
            {"category_id": "tv", "budget_min": 5000, "budget_max": 1000},
            {"category_id": "tv", "slots": [{"kind": "volume_l", "value": 0}]},
        ]
        for payload in invalid:
            with self.subTest(payload=payload):
                with self.assertRaises(ValidationError):
                    toolkit.run_tool("search_products", payload)
        with self.assertRaises(KeyError):
            toolkit.run_tool("delete_database", {})

        product_id = db_rows("""
            SELECT p.id FROM products p JOIN shop_sku s ON s.product_id = p.id
             WHERE p.category_id = 'tv' AND s.status = 'on_sale'
             ORDER BY p.id LIMIT 1
        """)[0][0]
        detail = toolkit.run_tool("get_product", {"product_id": product_id})
        self.assertTrue(detail["found"])
        self.assertGreater(len(detail["product"]["parameters"]), 0)
        self.assertTrue(all("page" in p and "doc_title" in p
                            for p in detail["product"]["parameters"]))
        self.assertFalse(toolkit.run_tool("get_product",
                                          {"product_id": 999999})["found"])

    def test_14_search_tool_matches_guide(self):
        for question in ("300升左右的冰箱", "3匹空调，一级能效",
                         "预算3000到5000的电视"):
            constraints = run(question)["constraints"]
            result = toolkit.run_tool("search_products", {
                "category_id": constraints["category"],
                "budget_min": constraints["budget"]["min"],
                "budget_max": constraints["budget"]["max"],
                "in_stock": constraints["in_stock"],
                "energy_level": constraints["energy_level"],
                "slots": [{"kind": slot["kind"], "value": slot["value"]}
                          for slot in constraints["slots"]],
                "limit": 3,
            })
            with self.subTest(q=question):
                self.assertEqual(
                    [c["model"] for c in result["candidates"]],
                    [c["model"] for c in run(question)["candidates"]],
                    "工具层与自然语言导购必须走同一份筛选实现")

    def test_15_compare_tool_evidence(self):
        tv_ids = [row[0] for row in db_rows("""
            SELECT p.id FROM products p JOIN shop_sku s ON s.product_id = p.id
             WHERE p.category_id = 'tv' AND s.status = 'on_sale'
             ORDER BY p.id LIMIT 2
        """)]
        result = toolkit.run_tool("compare_products", {"product_ids": tv_ids})
        self.assertTrue(result["found"])
        self.assertEqual(result["category_id"], "tv")
        self.assertEqual(len(result["products"]), 2)
        self.assertGreaterEqual(len(result["rows"]), 3)
        self.assertIn("sale_price", result["diff_keys"])

        price_row = next(row for row in result["rows"] if row["key"] == "sale_price")
        for cell, product in zip(price_row["cells"], result["products"]):
            self.assertEqual(money_value(cell["value"]),
                             round(db_sku(product["sku_id"])["sale"]))

        parameter_rows = [row for row in result["rows"] if row["kind"] == "parameter"]
        self.assertGreater(len(parameter_rows), 0)
        sourced = 0
        for row in parameter_rows:
            for product, cell in zip(result["products"], row["cells"]):
                if cell["missing"]:
                    self.assertEqual(cell["value"], "暂未收录")
                    self.assertIsNone(cell["source"])
                    continue
                self.assertIsNotNone(cell["source"]["page"], "有值就必须有页码")
                db = db_parameter(product["product_id"], row["key"])
                self.assertIsNotNone(db)
                if db["value_text"]:
                    self.assertEqual(cell["value"], db["value_text"])
                self.assertEqual(cell["source"]["page"], db["page"])
                self.assertEqual(cell["source"]["doc_title"], db["doc_title"])
                sourced += 1
        self.assertGreater(sourced, 0)

        self.assertEqual(toolkit.run_tool(
            "compare_products", {"product_ids": [tv_ids[0], 999999]})["reason"],
            "not_found")
        fridge_id = db_rows("""
            SELECT p.id FROM products p JOIN shop_sku s ON s.product_id = p.id
             WHERE p.category_id = 'refrigerator' LIMIT 1
        """)[0][0]
        cross = toolkit.run_tool("compare_products",
                                 {"product_ids": [tv_ids[0], fridge_id]})
        self.assertFalse(cross["found"])
        self.assertEqual(cross["reason"], "cross_category")
        with self.assertRaises(ValidationError):
            toolkit.run_tool("compare_products", {"product_ids": [tv_ids[0]]})

    def test_16_trace_records_tool_calls(self):
        result = guide.guide("300升左右的冰箱")
        trace = result["trace"]
        self.assertEqual(len(trace), 1)
        self.assertEqual(trace[0]["tool"], "search_products")
        self.assertEqual(trace[0]["args"]["category_id"], "refrigerator")
        self.assertEqual(trace[0]["result"]["candidates"], len(result["candidates"]))
        # 同上：trace 里的品类总量与库内在售 SKU 数一致即可，不锁死规模。
        self.assertEqual(trace[0]["result"]["total_in_category"], db_rows(
            "SELECT count(*) FROM shop_sku WHERE category_id='refrigerator' "
            "AND status='on_sale'")[0][0])
        self.assertGreaterEqual(trace[0]["elapsed_ms"], 0)

        knowledge_result = guide.guide("空调故障代码 E5 怎么处理")
        self.assertEqual(knowledge_result["trace"][0]["tool"], "search_docs")
        self.assertEqual(knowledge_result["trace"][0]["result"]["sources"],
                         len(knowledge_result["sources"]))

        self.assertEqual(guide.guide("")["trace"], [])
        refusal = guide.guide("5000左右75寸电视")
        self.assertEqual(refusal["trace"][0]["result"]["refused"], True)

    # ---------- ⑧ LLM 约束抽取（P3-B2） ----------
    @staticmethod
    def semantic(constraints: dict) -> dict:
        """只比较语义字段；raw 是原文摘录，规则与模型不必逐字相同。"""
        budget = constraints["budget"]
        return {
            "category": constraints["category"],
            "category_name": constraints["category_name"],
            "budget_min": budget["min"],
            "budget_max": budget["max"],
            "slots": [(slot["kind"], slot["value"], slot["label"])
                      for slot in constraints["slots"]],
            "energy_level": constraints["energy_level"],
            "in_stock": constraints["in_stock"],
            "ambiguous": constraints["ambiguous_categories"],
        }

    @staticmethod
    def signature(constraints) -> tuple:
        return (constraints.category, constraints.budget_min, constraints.budget_max,
                tuple((slot.kind, slot.value) for slot in constraints.slots),
                constraints.energy_level, constraints.in_stock,
                tuple(constraints.ambiguous_categories))

    def test_17_llm_replay_matches_rules(self):
        self.assertTrue(extractor.FIXTURE_PATH.is_file(),
                        "先跑 scripts/shop_llm_record.py 录制 19 题")
        fixture = json.loads(extractor.FIXTURE_PATH.read_text(encoding="utf-8"))
        self.assertEqual(set(fixture["items"]), {case["q"] for case in GOLD})
        self.assertTrue(fixture["model"])

        for case in GOLD:
            question = case["q"]
            with self.subTest(q=question):
                llm_constraints, meta = extractor.extract_constraints(
                    question, mode="replay")
                rule_constraints = guide.parse_constraints(question)
                self.assertEqual(meta["source"], "llm")
                self.assertEqual(self.signature(llm_constraints),
                                 self.signature(rule_constraints),
                                 "LLM 草稿经校验后必须与规则抽取一致")

        for question in ("300升左右的冰箱", "5000左右75寸电视",
                         "冰箱和洗衣机哪个好", "空调故障代码 E5 怎么处理"):
            llm_result = guide.guide(question, extractor="replay")
            rule_result = guide.guide(question, extractor="rule")
            with self.subTest(q=question):
                self.assertEqual(llm_result["extractor"]["source"], "llm")
                self.assertFalse(llm_result["extractor"]["fallback"])
                self.assertEqual(llm_result["refused"], rule_result["refused"])
                self.assertEqual([c["model"] for c in llm_result["candidates"]],
                                 [c["model"] for c in rule_result["candidates"]])
                self.assertEqual(self.semantic(llm_result["constraints"]),
                                 self.semantic(rule_result["constraints"]))

    def test_18_llm_failure_falls_back_to_rules(self):
        question = "300升左右的冰箱"
        with patch.object(extractor, "live_draft",
                          side_effect=extractor.ExtractionError("模拟网络失败")):
            constraints, meta = extractor.extract_or_fallback(question)
        self.assertEqual(meta["source"], "rule")
        self.assertTrue(meta["fallback"])
        self.assertIn("模拟网络失败", meta["reason"])
        self.assertEqual(self.signature(constraints),
                         self.signature(guide.parse_constraints(question)))

        with patch.object(extractor, "live_draft",
                          side_effect=extractor.ExtractionError("模拟网络失败")):
            result = guide.guide(question, extractor="llm")
        self.assertTrue(result["extractor"]["fallback"])
        self.assertFalse(result["refused"])
        self.assertEqual(len(result["candidates"]), 3)

        with patch.object(extractor.llm, "chat", return_value="这不是 JSON"):
            with self.assertRaises(extractor.ExtractionError):
                extractor.live_draft(question)

        with patch.object(extractor.llm, "chat",
                          return_value='{"category": "phone"}'):
            with self.assertRaises(extractor.ExtractionError):
                extractor.live_draft(question)

        with patch.object(extractor.llm, "chat",
                          return_value='{"category": "tv", "budget_min": 5000, '
                                       '"budget_max": 1000}'):
            with self.assertRaises(extractor.ExtractionError):
                extractor.live_draft(question)

        with self.assertRaises(ValueError):
            guide.guide(question, extractor="magic")

    @unittest.skipUnless(os.environ.get("SHOP_LLM_LIVE") == "1",
                         "设置 SHOP_LLM_LIVE=1 才调用真实模型")
    def test_19_live_llm_extraction(self):
        for question in ("7000左右75寸电视", "300升左右的冰箱",
                         "洗衣机不脱水怎么办"):
            constraints, meta = extractor.extract_constraints(question, mode="llm")
            with self.subTest(q=question):
                self.assertEqual(meta["source"], "llm")
                self.assertEqual(self.signature(constraints),
                                 self.signature(guide.parse_constraints(question)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
