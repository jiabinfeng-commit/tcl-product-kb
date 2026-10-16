#!/usr/bin/env python3
"""Frozen, independently annotated retrieval evaluation; no generation or DB.

Cloud query vectors may be cached once, then reused for dev-only calibration.
A cached timing is not presented as fresh API latency.
"""
from __future__ import annotations
import argparse
import hashlib
import json
import re
import sys
import time
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"src"))
LEGACY_QUESTIONS=["洗衣机不脱水怎么办","冰箱结霜怎么办","电视怎么连接网络","空调显示 E5 是什么意思"]


def compact(text: str) -> str:
    return re.sub(r"\s+","",text).casefold()


def relevant(chunk,case: dict,anchor: bool) -> bool:
    return any(compact(gold["evidence"]) in compact(chunk.text) and
        (not anchor or (chunk.source_url==gold["source_url"] and chunk.page==gold["page"]))
        for gold in case["gold"])


def evaluate(index,cases: list[dict],top_k: int) -> dict:
    import numpy as np
    from tclkb.retrieve.hybrid import identifiers_match
    rows=[]
    for case in cases:
        where={"category_id":case["category_id"]} if case["category_id"] else None
        t0=time.perf_counter()
        hits=index.search(case["question"],top_k,where)
        elapsed=(time.perf_counter()-t0)*1000
        anchors=[n for n,(c,_) in enumerate(hits,1) if relevant(c,case,True)]
        evidence=[n for n,(c,_) in enumerate(hits,1) if relevant(c,case,False)]
        required=case.get("required_identifiers",[])
        codes=[s for s in required if re.fullmatch(r"[A-Z]{1,2}\d{1,4}",s)]
        models=[s for s in required if s not in codes]
        contamination=sum(not identifiers_match(c,models,codes) for c,_ in hits) if required else 0
        rows.append({"id":case["id"],"question":case["question"],"split":case["split"],
            "group":case["group"],"answerable":case["answerable"],"refused":not hits,
            "anchor_rank":min(anchors,default=None),"evidence_rank":min(evidence,default=None),
            "identifier_contaminated_hits":contamination,
            "identifier_total_hits":len(hits) if required else 0,"elapsed_ms":round(elapsed,2),
            "hits":[{"title":c.doc_title,"page":c.page,"source_url":c.source_url,
                "score":round(s,6),"excerpt":c.text[:180]} for c,s in hits]})
    positives=[r for r in rows if r["answerable"]]
    negatives=[r for r in rows if not r["answerable"]]
    def ratio(n,d):return round(n/d,4) if d else None
    identifier_n=sum(r["identifier_total_hits"] for r in rows)
    return {"cases":len(rows),"positive_cases":len(positives),"negative_cases":len(negatives),
        "anchor_recall_at_k":ratio(sum(r["anchor_rank"] is not None for r in positives),len(positives)),
        "evidence_recall_at_k":ratio(sum(r["evidence_rank"] is not None for r in positives),len(positives)),
        "anchor_mrr_at_k":ratio(sum(1/r["anchor_rank"] for r in positives if r["anchor_rank"]),len(positives)),
        "evidence_mrr_at_k":ratio(sum(1/r["evidence_rank"] for r in positives if r["evidence_rank"]),len(positives)),
        "negative_refusal_rate":ratio(sum(r["refused"] for r in negatives),len(negatives)),
        "positive_return_rate":ratio(sum(not r["refused"] for r in positives),len(positives)),
        "identifier_pollution_rate":ratio(sum(r["identifier_contaminated_hits"] for r in rows),identifier_n),
        "latency_p50_ms":round(float(np.percentile([r["elapsed_ms"] for r in rows],50)),2),
        "latency_p95_ms":round(float(np.percentile([r["elapsed_ms"] for r in rows],95)),2),"rows":rows}


class CachedQueries:
    """Strict cache: missing questions cannot silently reach the network."""
    def __init__(self,payload: dict,expected: str):
        if payload.get("embedding_config_sha256") != expected:
            raise ValueError("查询缓存云模型配置不匹配")
        self.payload=payload

    def query(self,text: str):
        import numpy as np
        if text not in self.payload["queries"]:
            raise ValueError("查询不在冻结的云端缓存中；不会自动请求 API")
        return np.asarray(self.payload["queries"][text]["vector"],dtype=np.float32)


def main() -> int:
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--gold",type=Path,default=ROOT/"tests/fixtures/retrieval_gold.json")
    ap.add_argument("--split",choices=["dev","test","all"],default="dev")
    ap.add_argument("--top-k",type=int,default=5)
    ap.add_argument("--threshold",type=float,default=None)
    ap.add_argument("--query-threshold",type=float,default=None)
    ap.add_argument("--calibrate",action="store_true",help="仅开发集阈值扫描，绝不评test")
    ap.add_argument("--floors",default="0.0,0.2,0.3,0.4,0.5,0.6,0.7,0.8")
    ap.add_argument("--gates",default="0.0,0.2,0.3,0.4,0.5,0.6,0.7,0.8")
    ap.add_argument("--query-cache",type=Path)
    ap.add_argument("--prepare-query-cache",action="store_true",help="仅请求所选split和旧正例；逐条落盘")
    ap.add_argument("--out",type=Path)
    args=ap.parse_args()
    if args.calibrate and args.split!="dev":
        ap.error("阈值校准只能使用 --split dev")
    from tclkb.retrieve.bm25 import BM25Index
    from tclkb.retrieve.hybrid import HybridIndex
    from tclkb.retrieve.embedding import CloudEmbedding
    fixture_bytes=args.gold.read_bytes(); fixture=json.loads(fixture_bytes)
    selected=[c for c in fixture["cases"] if args.split=="all" or c["split"]==args.split]
    embedder=CloudEmbedding(); fingerprint=embedder.fingerprint()
    cache={"embedding_config_sha256":fingerprint,"model":embedder.metadata(),"queries":{}}
    if args.query_cache and args.query_cache.exists():
        cache=json.loads(args.query_cache.read_text())
        CachedQueries(cache,fingerprint)
    if args.prepare_query_cache:
        if not args.query_cache: ap.error("--prepare-query-cache 需要 --query-cache")
        questions=[c["question"] for c in selected]+LEGACY_QUESTIONS
        for q in dict.fromkeys(questions):
            if q in cache["queries"]:continue
            t0=time.perf_counter();vector=embedder.query(q)
            cache["queries"][q]={"vector":vector.tolist(),"api_latency_ms":round((time.perf_counter()-t0)*1000,2)}
            args.query_cache.parent.mkdir(parents=True,exist_ok=True)
            temporary=args.query_cache.with_suffix(".json.tmp")
            temporary.write_text(json.dumps(cache,ensure_ascii=False),encoding="utf-8")
            temporary.replace(args.query_cache)
            print(f"云端查询缓存 {len(cache['queries'])} 条",flush=True)
        print(json.dumps({"query_cache":str(args.query_cache),"split":args.split,
            "queries":len(cache["queries"]),"model":embedder.model_id},ensure_ascii=False))
        return 0
    bm25=BM25Index.load(ROOT/"data/index/bm25.json")
    hybrid=HybridIndex.load(bm25,min_similarity=args.threshold,min_query_similarity=args.query_threshold)
    if hybrid.vectors is None:raise RuntimeError("评测必须加载真实云向量："+hybrid.unavailable_reason)
    if args.query_cache:
        # Require completeness before searching; no silent fallback on cache miss.
        wanted=[c["question"] for c in selected]+(LEGACY_QUESTIONS if args.calibrate else [])
        if any(q not in cache["queries"] for q in wanted):raise ValueError("查询缓存缺少所选评测问题")
        hybrid._embedding=CachedQueries(cache,fingerprint)
    report={"gold_sha256":hashlib.sha256(fixture_bytes).hexdigest(),"limitations":fixture["limitations"],
        "model":embedder.metadata(),"top_k":args.top_k,"split":args.split,
        "query_vectors_cached":bool(args.query_cache),
        "ranking":{"bm25_top_k":hybrid.bm25_top_k,"vector_top_k":hybrid.vector_top_k,"rrf_k":hybrid.rrf_k},
        "min_similarity":hybrid.min_similarity,
        "min_query_similarity":hybrid.min_query_similarity}
    if args.query_cache:
        import numpy as np
        times=[cache["queries"][c["question"]]["api_latency_ms"] for c in selected]
        report["recorded_cloud_api_p50_ms"]=round(float(np.percentile(times,50)),2)
        report["recorded_cloud_api_p95_ms"]=round(float(np.percentile(times,95)),2)
    if args.calibrate:
        from tclkb.serve.router import route
        report["development_threshold_scan"]=[]
        for gate in map(float,args.gates.split(",")):
            for floor in map(float,args.floors.split(",")):
                hybrid.min_similarity=floor; hybrid.min_query_similarity=gate
                result=evaluate(hybrid,selected,args.top_k);result.pop("rows")
                legacy=[]
                for q in LEGACY_QUESTIONS:
                    r=route(q);hits=hybrid.search(q,args.top_k,{"category_id":r.category_id} if r.category_id else None)
                    legacy.append({"question":q,"has_source":bool(hits)})
                report["development_threshold_scan"].append({"candidate_floor":floor,"query_gate":gate,
                    "legacy_source_checks":legacy,**result})
    else:
        report["bm25"]=evaluate(bm25,selected,args.top_k)
        report["hybrid"]=evaluate(hybrid,selected,args.top_k)
    if args.out:
        args.out.parent.mkdir(parents=True,exist_ok=True)
        args.out.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
    summary={k:({kk:vv for kk,vv in v.items() if kk!="rows"} if isinstance(v,dict) else v)
             for k,v in report.items()}
    print(json.dumps(summary,ensure_ascii=False,indent=2))
    return 0


if __name__=="__main__":raise SystemExit(main())
