"""导购 Agent 的文档检索工具（RAG）。

只做检索与出处映射，不调用 LLM：
    · 复用现有 HybridIndex（BM25 + 向量，按索引可用性自动降级）；
    · 返回原文片段、文档名、页码与可打开链接；
    · 没有命中就返回空列表，由上层决定拒答，不编造答案。
"""

from __future__ import annotations

from ..serve import catalog


def search_docs(query: str, category_id: str = "", top_k: int = 3) -> list[dict]:
    query = (query or "").strip()
    if not query:
        return []
    from ..serve.pipeline import get_pipeline
    pipeline = get_pipeline()
    index = pipeline.get("index")
    if index is None:
        return []
    where = {"category_id": category_id} if category_id else None
    try:
        details = index.search_details(query, top_k=max(1, min(top_k, 8)), where=where)
    except Exception:  # noqa: BLE001 - 检索工具失败不应拖垮导购主流程
        return []

    sources: list[dict] = []
    for hit in details:
        chunk = hit.get("chunk")
        text = (getattr(chunk, "text", "") or "").strip()
        if not chunk or not text:
            continue
        sources.append({
            "type": "chunk",
            "doc_title": getattr(chunk, "doc_title", None),
            "page": getattr(chunk, "page", None),
            "source_path": getattr(chunk, "source_path", None),
            "source_url": getattr(chunk, "source_url", None),
            "score": round(float(hit.get("score") or 0), 3),
            "cosine": round(float(hit["cosine"]), 3) if hit.get("cosine") is not None else None,
            "text": text[:600],
        })
    try:
        catalog.source_links(index, sources)
    except Exception:  # noqa: BLE001 - 链接失败仍保留原文与页码
        for source in sources:
            source.setdefault("open_url", source.get("source_url"))
    return sources


def answer_from_docs(query: str, category_id: str = "", top_k: int = 3) -> dict:
    """无 LLM 的检索式回答：只陈列原文与出处，不做生成式结论。"""
    sources = search_docs(query, category_id, top_k)
    if not sources:
        return {
            "reply": "资料里没有找到和这个问题直接相关的内容。可以换个说法，或缩小到具体型号再问。",
            "sources": [],
            "refused": True,
        }
    first = sources[0]
    page = f"第 {first['page']} 页" if first.get("page") else "页码未标注"
    excerpt = first["text"].replace("\n", " ")[:180]
    return {
        "reply": (f"在《{first.get('doc_title') or '产品资料'}》{page}找到一段相关原文："
                  f"“{excerpt}…”（共 {len(sources)} 段，均按出处列出，未做推测性总结）"),
        "sources": sources,
        "refused": False,
    }
