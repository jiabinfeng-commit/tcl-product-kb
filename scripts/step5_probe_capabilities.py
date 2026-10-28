#!/usr/bin/env python3
"""Offline capability probes for repair batch 1.

This is a probe, not an implementation or a synthetic success test.  It runs
the project's router and (for compare) answer path, while replacing only the
SQL product/parameter reads with a small, explicitly labelled snapshot fixture.
No PostgreSQL, HTTP, LLM, or embedding call is allowed.  Unimplemented later
capabilities remain ``PENDING`` and make the all-capability command fail.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
sys.dont_write_bytecode = True

FORMAL_PROJECT = Path("/Users/fengjiabin/PycharmProjects/tcl-product-kb")


def _project_from_arg(value: str | None) -> Path:
    if value:
        return Path(value).expanduser().resolve()
    here_project = Path(__file__).resolve().parents[1]
    return here_project if (here_project / "src").exists() else FORMAL_PROJECT


def _load_fixture(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("fixture_kind") != "historical_parameter_snapshot_mock":
        raise ValueError("能力探针 fixture 必须明确标记为快照模拟数据")
    products = data.get("products")
    rows = data.get("parameter_rows")
    if not isinstance(products, list) or not isinstance(rows, list):
        raise ValueError("能力探针 fixture 结构无效")
    return data


def _row_dict(row: list) -> dict:
    # parameter-baseline.json columns are intentionally named here rather than
    # passed positionally into production SQL code.
    category, model, key, raw, num, text, doc_id, page, excerpt = row
    return {
        "model": model,
        "series": model,
        "param_key": key,
        "value_text": text,
        "value_num": num,
        "value_raw": raw,
        "unit": "l" if key.endswith("volume") or key == "total_volume" else "",
        "page": page,
        "value_source": "historical_snapshot_fixture",
        "confidence": 1.0,
        "param_name": {"total_volume": "总容积", "fridge_volume": "冷藏室容积",
                        "freezer_volume": "冷冻室容积"}.get(key, key),
        "model_raw": model,
        "document_id": doc_id,
        "doc_title": f"snapshot-document-{doc_id}",
        "source_url": "",
        "text": excerpt,
    }


def _source_has_provenance(source: dict) -> bool:
    return (isinstance(source, dict)
            and source.get("document_id") is not None
            and source.get("page") is not None
            and bool(source.get("text")))


def _answer_models(answer: dict) -> set[str]:
    found: set[str] = set()
    for source in answer.get("sources", []):
        if isinstance(source, dict) and source.get("model"):
            found.add(str(source["model"]).upper())
    return found


def _probe_compare(modules: tuple, fixture: dict) -> list[dict]:
    router_mod, pipeline = modules[:2]
    products = fixture["products"]
    rows = [_row_dict(x) for x in fixture["parameter_rows"]]
    by_model = {p.get("model_normalized", p["model"]): p for p in products}

    def fake_products(models, category_id=""):
        wanted = {m.normalized for m in models}
        return [by_model[m] for m in wanted if m in by_model]

    def fake_params(*args, **kwargs):
        # B1's compare reader may receive ModelRefs (old shape) or the
        # candidate dictionaries returned by _compare_products (new shape).
        models = args[0] if args else kwargs.get("products", [])
        wanted = {m.get("model_normalized", m.get("model")) if isinstance(m, dict) else m.normalized
                  for m in models}
        keys = kwargs.get("param_keys")
        if keys is None and len(args) > 1:
            keys = args[1]
        keys = set(keys or [])
        selected = [r.copy() for r in rows
                    if r["model"] in wanted and (not keys or r["param_key"] in keys)]
        return selected, "mock snapshot SQL", []

    cases = [
        {
            "id": "compare-known-same-category",
            "question": "BCD-185WF2 和 BCD-206TFA1 对比",
            "kind": "accepted",
            "models": ["BCD185WF2", "BCD206TFA1"],
            "values": ["185.0l", "206.0l"],
        },
        {
            "id": "compare-three-models",
            "question": "BCD-185WF2、BCD-206TFA1 和 BCD-188WF2 总容积对比",
            "kind": "accepted",
            "models": ["BCD185WF2", "BCD206TFA1", "BCD188WF2"],
            "values": ["185.0l", "206.0l"],
        },
        {
            "id": "compare-missing-one-value",
            "question": "BCD-185WF2 和 BCD-206TFA1 冷藏室容积对比",
            "kind": "partial",
            "models": ["BCD185WF2", "BCD206TFA1"],
            "values": ["124.0l"],
        },
        {
            "id": "compare-unknown-model-refuse",
            "question": "BCD-185WF2 和 BCD-999ZZ 对比",
            "kind": "refuse",
            "models": ["BCD185WF2", "BCD999ZZ"],
        },
        {
            "id": "compare-cross-category-refuse",
            "question": "BCD-185WF2 和 L32A71C 对比",
            "kind": "refuse",
            "models": ["BCD185WF2", "L32A71C"],
        },
        {
            "id": "compare-series-ambiguity-refuse",
            "question": "C11 和 55C11 对比",
            "kind": "refuse",
            "models": ["C11", "55C11"],
        },
    ]
    result = []
    for case in cases:
        item = {"id": case["id"], "question": case["question"],
                "expected": case["kind"]}
        try:
            routed = router_mod.route(case["question"])
            item["route"] = routed.to_dict()
            normalized = [m.normalized for m in routed.models]
            if routed.intent != "compare":
                raise AssertionError(f"intent={routed.intent!r}, expected compare")
            if case["kind"] in {"accepted", "partial"}:
                if normalized != case["models"]:
                    raise AssertionError(f"models={normalized!r}")
            with ExitStack() as stack:
                stack.enter_context(patch.object(
                    pipeline, "_compare_products", side_effect=fake_products,
                    create=True))
                def case_params(*args, **kwargs):
                    selected, sql, warnings = fake_params(*args, **kwargs)
                    if case["kind"] == "partial":
                        # Deliberately omit one snapshot row to exercise a
                        # partial SQL response. This is a simulated gap, not
                        # an assertion that the current database lacks it.
                        selected = [r for r in selected if not (
                            r["model"] == "BCD206TFA1"
                            and r["param_key"] == "fridge_volume")]
                    return selected, sql, warnings
                def case_compare_rows(*args, **kwargs):
                    selected, sql, _warnings = case_params(*args, **kwargs)
                    return selected, sql
                stack.enter_context(patch.object(
                    pipeline, "_query_params", side_effect=case_params))
                stack.enter_context(patch.object(
                    pipeline, "_query_compare_rows", side_effect=case_compare_rows,
                    create=True))
                stack.enter_context(patch.object(
                    pipeline, "get_pipeline",
                    side_effect=AssertionError("compare probe attempted retrieval")))
                answer = pipeline.ask(case["question"])
            item["answer"] = answer.to_dict()
            answer_dict = item["answer"]
            text = answer_dict.get("text", "")
            if "不支持" in text:
                raise AssertionError("拒答文案含禁止的‘不支持’")
            if case["kind"] in {"accepted", "partial"}:
                if answer_dict.get("refused"):
                    raise AssertionError("known comparison was refused")
                if not all(v in text for v in case["values"]):
                    raise AssertionError("known comparison omitted verified values")
                sources = answer_dict.get("sources", [])
                minimum = 1 if case["kind"] == "partial" else len(case["models"])
                if len(sources) < minimum or not all(_source_has_provenance(s) for s in sources):
                    raise AssertionError("comparison lacks page/document/excerpt provenance")
                if case["kind"] == "accepted" and _answer_models(answer_dict) != set(case["models"]):
                    raise AssertionError("comparison sources do not cover precisely the requested models")
                if case["kind"] == "partial":
                    item["simulated_gap"] = "BCD206TFA1 fridge_volume removed from mock rows"
                    if "未收录" not in text:
                        raise AssertionError("partial comparison omitted missing-value marker")
                    if "112" in text:
                        raise AssertionError("partial comparison borrowed a missing value")
            else:
                if not answer_dict.get("refused"):
                    raise AssertionError("unknown/cross-category/series comparison answered")
                if _answer_models(answer_dict):
                    raise AssertionError("refused comparison leaked model sources")
            item["status"] = "PASS"
        except Exception as exc:  # probe reports are evidence, not a test crash
            item["status"] = "FAIL"
            item["error"] = f"{type(exc).__name__}: {exc}"
        result.append(item)
    return result


def _probe_fault(modules: tuple) -> list[dict]:
    router_mod, hybrid = modules[0], modules[2]
    cases = [
        ("fault-e0", "E0故障码是什么问题", "E0", ""),
        ("fault-e5", "E5是什么故障", "E5", ""),
        ("fault-explicit-category", "空调显示 E5 是什么意思", "E5", "air_conditioner"),
        ("fault-list-and-model", "C11显示E5是什么意思", "E5", ""),
    ]
    result = []
    for cid, question, code, category in cases:
        item = {"id": cid, "question": question, "expected_code": code}
        try:
            codes = hybrid.fault_codes(question)
            routed = router_mod.route(question)
            item["codes"] = codes
            item["route"] = routed.to_dict()
            if code not in codes:
                raise AssertionError(f"fault_codes={codes!r}")
            if routed.intent != "doc_qa":
                raise AssertionError(f"intent={routed.intent!r}")
            if category and routed.category_id != category:
                raise AssertionError(f"category={routed.category_id!r}")
            model_names = [m.normalized for m in routed.models]
            if code in model_names:
                raise AssertionError(f"fault code leaked as model: {model_names!r}")
            if cid == "fault-list-and-model" and "C11" not in model_names:
                raise AssertionError("C11 model was lost beside E5")
            item["status"] = "PASS"
        except Exception as exc:
            item["status"] = "FAIL"
            item["error"] = f"{type(exc).__name__}: {exc}"
        result.append(item)
    return result


def _probe_future(name: str, question: str, expected_intent: str, router_mod) -> dict:
    """Probe a future contract without converting its absence into PASS."""
    item = {"id": name, "question": question,
            "expected_intent": expected_intent}
    try:
        routed = router_mod.route(question)
        item["route"] = routed.to_dict()
        if routed.intent == expected_intent:
            item["status"] = "PENDING"
            item["reason"] = "路由信号已出现，但本批未验收完整答案、SQL和出处"
        else:
            item["status"] = "PENDING"
            item["reason"] = f"当前 intent={routed.intent!r}，能力尚未实现"
    except Exception as exc:
        item["status"] = "PENDING"
        item["reason"] = f"能力未实现；路由探针异常 {type(exc).__name__}: {exc}"
    return item


def _run_groups(selected, modules, fixture):
    router, pipeline, hybrid = modules
    groups = {}
    if "compare" in selected:
        groups["compare"] = _probe_compare(modules, fixture)
    if "fault" in selected:
        groups["fault"] = _probe_fault(modules)
    future = {
        "calculate": ("calculate-area", "20平房间买几匹空调", "calculate"),
        "series": ("series-models", "C11系列有哪些型号", "series"),
        "all_params": ("all-params", "55C11有哪些参数", "all_params"),
        "context": ("context-followup", "那它的功耗呢", "context"),
    }
    for key, (cid, question, intent) in future.items():
        if key in selected:
            case = _probe_future(cid, question, intent, router)
            if key == "context":
                case["preceding_question"] = "55C11的刷新率"
                case["preceding_route"] = router.route("55C11的刷新率").to_dict()
                case["reason"] += "；当前公开入口为无会话的单问题 ask"
            groups[key] = [case]
    return groups


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="运行 D1 离线能力探针")
    parser.add_argument("--batch", choices=["1"], help="只运行本批 compare/fault")
    parser.add_argument("--capability", choices=["compare", "fault", "calculate",
                                                    "series", "all_params", "context"])
    parser.add_argument("--project", help="正式项目根目录；默认自动探测")
    parser.add_argument("--fixture", help="历史参数快照模拟 JSON")
    parser.add_argument("--output", help="JSON 报告路径")
    args = parser.parse_args(argv)

    project = _project_from_arg(args.project)
    fixture_path = Path(args.fixture) if args.fixture else (
        Path(__file__).resolve().parents[1] / "tests/fixtures/capability_compare_fixture.json")
    if not fixture_path.exists():
        fixture_path = Path(__file__).resolve().parents[1] / "tests/fixtures/capability_compare_fixture.json"
    if not fixture_path.exists():
        raise SystemExit(f"fixture 不存在: {fixture_path}")
    fixture = _load_fixture(fixture_path)
    src = project / "src"
    if not src.exists():
        raise SystemExit(f"项目缺少 src: {project}")
    sys.path.insert(0, str(src))
    from tclkb.serve import pipeline, router
    from tclkb.retrieve import hybrid

    selected = ([args.capability] if args.capability else
                (["compare", "fault"] if args.batch else
                 ["compare", "fault", "calculate", "series", "all_params", "context"]))
    # Make accidental expansion into paid work or a real database read fail
    # locally. Patches target dependencies only; route and ask stay real.
    with ExitStack() as stack:
        for target in ("socket.socket.connect", "socket.create_connection",
                       "tclkb.storage.pg.connect", "tclkb.storage.pg.load_env",
                       "tclkb.serve.pipeline.get_model_store",
                       "tclkb.serve.pipeline.llm_mod.chat",
                       "tclkb.retrieve.embedding.CloudEmbedding.encode"):
            stack.enter_context(patch(target, side_effect=AssertionError(
                f"External access forbidden in offline capability probe: {target}")))
        groups = _run_groups(selected, (router, pipeline, hybrid), fixture)

    flat = [case for cases in groups.values() for case in cases]
    statuses = {s: sum(c.get("status") == s for c in flat)
                for s in ("PASS", "FAIL", "PENDING")}
    report = {
        "probe": "D1 capability probes",
        "mode": "offline route plus SQL snapshot mock; no PG/HTTP/LLM/embedding",
        "project": str(project),
        "fixture": str(fixture_path),
        "fixture_kind": fixture["fixture_kind"],
        "fixture_sha256": hashlib.sha256(fixture_path.read_bytes()).hexdigest(),
        "source_sha256": {
            str(Path(mod.__file__).resolve().relative_to(project)):
                hashlib.sha256(Path(mod.__file__).read_bytes()).hexdigest()
            for mod in (router, pipeline, hybrid)
        },
        "selected": selected,
        "groups": groups,
        "summary": statuses,
        "exit_policy": "PASS only when selected cases pass; PENDING/FAIL exits 1",
        "python": sys.executable,
    }
    output = Path(args.output) if args.output else None
    if output:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                          encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if statuses["FAIL"] == 0 and statuses["PENDING"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
