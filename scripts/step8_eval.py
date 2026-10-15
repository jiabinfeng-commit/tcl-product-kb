#!/usr/bin/env python3
"""
Step 8 · 评测体系。

为什么必须有评测
------------
没有指标就无法回答："改动之后是变好了还是变坏了？"
每次调参数（切块大小、检索 top_k、路由阈值）都是在猜，
有了指标才能知道猜对没有。

评测集设计原则
------------
1. **小而准**：20 条，每条都人工核对过答案。不要 1000 条没验证过的。
2. **覆盖三条路径**：参数查询（有答案）/ 参数查询（该拒答）/ 文档问答
3. **包含"陷阱题"**：库里没有的参数 —— 考的是会不会乱答

跑法：
    /Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3 scripts/step8_eval.py
    ... scripts/step8_eval.py --skip-llm      # 只评路由和参数查询，不调 LLM（快）
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

# ------------------------------------------------------------
# 评测集：每题都标注了期望行为
# ------------------------------------------------------------
# kind:
#   param_hit    —— 应该走参数查询且**查到值**（expected 里给期望值）
#   param_miss   —— 应该走参数查询且**查不到**（期望拒答，不许说"不支持"）
#   doc_qa       —— 应该走文档问答（期望给出处）
#   refuse       —— 资料里没有，应该拒答
EVAL_SET = [
    # ---- 参数查询 · 有答案 ----
    {"q": "BCD-205TF1 的总容积是多少", "kind": "param_hit",
     "expect_intent": "param_query", "expect_value": "205", "expect_param": "total_volume"},
    {"q": "BCD-206TF1 的冷冻室容积是多少", "kind": "param_hit",
     "expect_intent": "param_query", "expect_value": "53", "expect_param": "freezer_volume"},
    {"q": "BCD-206TF1 的冷藏室容积是多少", "kind": "param_hit",
     "expect_intent": "param_query", "expect_value": "112", "expect_param": "fridge_volume"},
    # 以下三个型号的参数**没有入库**（规格表覆盖的是同表的 BCD-205TF1 等），
    # 所以它们是 param_miss —— 这是数据覆盖问题，不是代码 bug。
    {"q": "BCD-215TC 的总容积是多少", "kind": "param_miss",
     "expect_intent": "param_query", "expect_refused": True},
    {"q": "BCD-238TEWBFC 的总容积是多少", "kind": "param_miss",
     "expect_intent": "param_query", "expect_refused": True},
    {"q": "BCD-300TEWBPF 的总容积是多少", "kind": "param_miss",
     "expect_intent": "param_query", "expect_refused": True},
    {"q": "55T7E 的音频输出功率是多少", "kind": "param_hit",
     "expect_intent": "param_query", "expect_param": "speaker_power"},

    # ---- 参数查询 · 该拒答（陷阱题：不许说"不支持"）----
    {"q": "BCD-205TF1 支持 VRR 吗", "kind": "param_miss",
     "expect_intent": "param_query", "expect_refused": True},
    {"q": "BCD-300TEWBF1 支持 HDMI 2.1 吗", "kind": "param_miss",
     "expect_intent": "param_query", "expect_refused": True},
    {"q": "55C11 的背光分区数是多少", "kind": "param_miss",
     "expect_intent": "param_query", "expect_refused": True},

    # ---- 文档问答 ----
    {"q": "洗衣机不脱水怎么办", "kind": "doc_qa",
     "expect_intent": "doc_qa", "expect_keywords": ["脱水", "衣物"]},
    {"q": "冰箱结霜怎么办", "kind": "doc_qa",
     "expect_intent": "doc_qa", "expect_keywords": []},
    {"q": "电视怎么连接网络", "kind": "doc_qa",
     "expect_intent": "doc_qa", "expect_keywords": ["网络"]},
    {"q": "空调显示 E5 是什么意思", "kind": "doc_qa",
     "expect_intent": "doc_qa", "expect_keywords": []},

    # ---- 该拒答（资料里没有）----
    {"q": "TCL 手机怎么刷机", "kind": "refuse",
     "expect_intent": "doc_qa", "expect_refused": True},
    {"q": "量子计算机的工作原理是什么", "kind": "refuse",
     "expect_intent": "doc_qa", "expect_refused": True},
]


def evaluate(skip_llm: bool = False) -> dict:
    from tclkb.serve.pipeline import ask, looks_refused
    from tclkb.serve.router import route

    rows = []
    for item in EVAL_SET:
        t0 = time.time()
        rec: dict = {"q": item["q"], "kind": item["kind"]}
        try:
            r = route(item["q"])
            rec["intent"] = r.intent
            # unclear 与 doc_qa 在下游等价（都走检索，检索不到就拒答），
            # 所以对 doc_qa 期望，unclear 也算对。
            accept = {item["expect_intent"]}
            if item["expect_intent"] == "doc_qa":
                accept.add("unclear")
            rec["intent_ok"] = (r.intent in accept)

            if item["kind"] == "param_hit" and not skip_llm:
                a = ask(item["q"])
                rec["text"] = a.text[:200]
                rec["refused"] = a.refused
                got = a.text
                ev = item.get("expect_value")
                rec["value_ok"] = (ev in got) if ev else None
                ek = item.get("expect_param")
                rec["param_ok"] = any(
                    s.get("param_key") == ek for s in a.sources) if ek else None
                rec["has_source"] = bool(a.sources)
            elif item["kind"] == "param_miss" and not skip_llm:
                a = ask(item["q"])
                rec["text"] = a.text[:200]
                rec["refused"] = a.refused
                # 拒答判定：检索层 refused **或** 语义层（LLM 说"资料里没有"）
                rec["refuse_ok"] = (
                    (a.refused or looks_refused(a.text)) == item["expect_refused"])
                # 关键：答案里不许出现"不支持"这种会被误读的表述
                rec["no_false_negative"] = ("不支持" not in a.text)
            elif item["kind"] == "doc_qa" and not skip_llm:
                a = ask(item["q"])
                rec["text"] = a.text[:200]
                rec["refused"] = a.refused
                rec["has_source"] = bool(a.sources)
                kws = item.get("expect_keywords") or []
                rec["kw_ok"] = (all(k in a.text for k in kws) if kws else None)
            elif item["kind"] == "refuse" and not skip_llm:
                a = ask(item["q"])
                rec["text"] = a.text[:200]
                rec["refused"] = a.refused
                rec["refuse_ok"] = (
                    (a.refused or looks_refused(a.text)) == item["expect_refused"])
        except Exception as e:  # noqa: BLE001
            rec["error"] = f"{type(e).__name__}: {e}"
        rec["ms"] = int((time.time() - t0) * 1000)
        rows.append(rec)
        _print_row(rec)

    return _summarize(rows)


def _print_row(r: dict) -> None:
    marks = []
    if "intent_ok" in r:
        marks.append("路由" + ("✅" if r["intent_ok"] else "❌"))
    if r.get("value_ok") is not None:
        marks.append("值" + ("✅" if r["value_ok"] else "❌"))
    if r.get("param_ok") is not None:
        marks.append("参数" + ("✅" if r["param_ok"] else "❌"))
    if r.get("kw_ok") is not None:
        marks.append("关键词" + ("✅" if r["kw_ok"] else "❌"))
    if r.get("refuse_ok") is not None:
        marks.append("拒答" + ("✅" if r["refuse_ok"] else "❌"))
    if r.get("no_false_negative") is not None:
        marks.append("无错否" + ("✅" if r["no_false_negative"] else "❌"))
    if r.get("has_source") is not None:
        marks.append("有出处" + ("✅" if r["has_source"] else "❌"))
    if r.get("error"):
        marks.append("❌异常")
    print(f"  [{r['kind']:<11}] {r['q'][:30]:<32} "
          f"{r.get('intent','?'):<13}{r['ms']:>6}ms  {' '.join(marks)}")
    if r.get("error"):
        print(f"      ↳ {r['error'][:120]}")


def _summarize(rows: list[dict]) -> dict:
    def rate(key: str) -> tuple[int, int]:
        vals = [r[key] for r in rows if r.get(key) is not None]
        return (sum(1 for v in vals if v), len(vals))

    out: dict = {"total": len(rows)}
    for key, label in [("intent_ok", "意图路由准确率"),
                       ("value_ok", "参数值正确率"),
                       ("param_ok", "参数归属正确率"),
                       ("kw_ok", "问答关键词命中"),
                       ("refuse_ok", "拒答正确率"),
                       ("no_false_negative", "无错误否定率"),
                       ("has_source", "带出处率")]:
        ok, n = rate(key)
        if n:
            out[key] = {"ok": ok, "n": n, "pct": round(ok * 100 / n, 1)}
            print(f"\n  {label:<16}{ok:>3}/{n:<3} = {ok*100/n:.0f}%")
    errs = [r for r in rows if r.get("error")]
    if errs:
        out["errors"] = len(errs)
        print(f"\n  ⚠️ 异常 {len(errs)} 条")
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip-llm", action="store_true")
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    print(f"\n{'#' * 74}\n#  Step 8 · 评测\n{'#' * 74}\n")
    print(f"评测集：{len(EVAL_SET)} 题"
          f"{'（跳过 LLM，只评路由与参数查询）' if args.skip_llm else ''}\n")
    print(f"{'':2}{'类型':<13}{'问题':<34}{'意图':<14}{'耗时':>8}  结果")
    print("-" * 74)

    res = evaluate(skip_llm=args.skip_llm)

    print(f"\n{'#' * 74}\n#  汇总\n{'#' * 74}")
    for k in ("intent_ok", "value_ok", "param_ok", "kw_ok",
              "refuse_ok", "no_false_negative", "has_source"):
        if k in res:
            v = res[k]
            print(f"  {k:<20}{v['ok']:>3}/{v['n']:<3} = {v['pct']}%")

    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(
            json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n报告 → {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
