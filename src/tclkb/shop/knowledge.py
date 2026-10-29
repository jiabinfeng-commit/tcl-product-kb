"""导购 Agent 的文档检索工具（RAG）。

只做检索与出处映射，不调用 LLM：
    · 复用现有 HybridIndex（BM25 + 向量，按索引可用性自动降级）；
    · 返回原文片段、文档名、页码与可打开链接；
    · 没有命中就返回空列表，由上层决定拒答，不编造答案。
"""

from __future__ import annotations

from ..serve import catalog


def search_docs(query: str, category_id: str = "", top_k: int = 3) -> list[dict]:
    """在产品说明书索引里检索原文片段，返回带出处的结果列表。

    参数：
        query        用户问题或关键词；空白输入直接返回 []；
        category_id  可选品类过滤，空串表示全库检索；
        top_k        返回片段数，内部夹到 1–8。

    步骤：
        ① 取全局 pipeline 的混合索引（BM25 + 向量，索引不可用则为 None）；
        ② 调 search_details 拿 chunk + 分数，任何检索异常都按「无结果」处理；
        ③ 逐条整理成纯 dict：文档名、页码、源路径/URL、相关度、正文前 600 字；
        ④ 用 catalog.source_links 补 open_url，失败时退回 source_url。

    返回空列表表示「资料里确实没找到」——上层必须据此拒答，不能编造。
    """
    query = (query or "").strip()
    if not query:
        return []
    # 延迟导入：pipeline 会加载索引，避免模块导入期就付出这个成本
    from ..serve.pipeline import get_pipeline
    pipeline = get_pipeline()
    index = pipeline.get("index")
    if index is None:  # 索引还没建好：当作没有资料，而不是报错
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
        # 没有 chunk 或正文为空的行对用户没有价值，直接跳过
        if not chunk or not text:
            continue
        sources.append({
            "type": "chunk",
            "doc_title": getattr(chunk, "doc_title", None),      # 来自哪份文档
            "page": getattr(chunk, "page", None),                # 页码
            "source_path": getattr(chunk, "source_path", None),  # 本地路径
            "source_url": getattr(chunk, "source_url", None),    # 原始 URL
            "score": round(float(hit.get("score") or 0), 3),     # 融合后的相关度
            "cosine": round(float(hit["cosine"]), 3) if hit.get("cosine") is not None else None,
            "text": text[:600],                                  # 截断，避免响应过大
        })
    try:
        catalog.source_links(index, sources)
    except Exception:  # noqa: BLE001 - 链接失败仍保留原文与页码
        for source in sources:
            source.setdefault("open_url", source.get("source_url"))
    return sources


def answer_from_docs(query: str, category_id: str = "", top_k: int = 3) -> dict:
    """无 LLM 的检索式回答：只陈列原文与出处，不做生成式结论。

    返回：
        reply    要么是「原文摘录 + 出处」的固定模板，要么是拒答话术；
        sources  检索到的片段（结构同 search_docs）；
        refused  零命中为 True。

    这里刻意不调用模型：答案必须是资料原文，避免把模型幻觉当成产品事实。
    """
    sources = search_docs(query, category_id, top_k)
    if not sources:
        return {
            "reply": "资料里没有找到和这个问题直接相关的内容。可以换个说法，或缩小到具体型号再问。",
            "sources": [],
            "refused": True,
        }
    first = sources[0]
    page = f"第 {first['page']} 页" if first.get("page") else "页码未标注"
    excerpt = first["text"].replace("\n", " ")[:180]  # 压平换行，摘要更像一句话
    return {
        "reply": (f"在《{first.get('doc_title') or '产品资料'}》{page}找到一段相关原文："
                  f"“{excerpt}…”（共 {len(sources)} 段，均按出处列出，未做推测性总结）"),
        "sources": sources,
        "refused": False,
    }
