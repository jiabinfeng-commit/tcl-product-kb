"""
端到端 Pipeline —— 一个问题进来，一个带出处的答案出去。

流程
----
    用户问题
      ↓
    ① 意图路由（router.py）
      ├─ param_query ──► ②a 型号归一化 → SQL 查 product_parameters
      │                    → 组装答案（含"查不到≠不支持"处理）
      └─ doc_qa ───────► ②b BM25 检索 top-k → 拼 prompt → LLM 生成
      ↓
    ③ 答案 + 出处 + 置信度

三条铁律（违反了就是幻觉）
------------------------
1. **查不到 ≠ 不支持**。参数没抽到不能说"不支持"，
   必须区分「未命中」和「命中且为否」。
2. **必须带出处**。每个答案都要能指回原文（页码 + 文档名）。
3. **检索不到就拒答**。不许让模型"凭常识"编一个答案。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from ..config.loader import get_registry
from ..normalize.model import resolve
from ..retrieve.bm25 import BM25Index
from ..retrieve.hybrid import HybridIndex
from .embedding import get_model_store
from . import llm as llm_mod
from .llm import LLMConfig
from .router import RouteResult, route

PROJECT_ROOT = Path(__file__).resolve().parents[3]
INDEX_PATH = PROJECT_ROOT / "data" / "index" / "bm25.json"


@dataclass(slots=True)
class Answer:
    question: str
    intent: str
    text: str = ""          # 有默认值：很多分支是先建对象后填答案
    sources: list[dict] = field(default_factory=list)
    confidence: float = 0.0
    route: dict = field(default_factory=dict)
    sql_used: str = ""
    warnings: list[str] = field(default_factory=list)
    refused: bool = False            # True = 明确拒答（不是没答上）

    def to_dict(self) -> dict:
        return {
            "question": self.question,
            "intent": self.intent,
            "text": self.text,
            "sources": self.sources,
            "confidence": round(self.confidence, 3),
            "route": self.route,
            "sql_used": self.sql_used,
            "warnings": self.warnings,
            "refused": self.refused,
        }


# ============================================================
# ②a 参数查询
# ============================================================

def _query_params(models, param_keys, category_id) -> tuple[list[dict], str, list[str]]:
    """查结构化参数。返回 (记录, SQL, 警告)。

    ⚠️ 关键：返回的记录要能区分「未命中」和「命中且为否」，
       所以空结果也带信息回来，不让调用方自己猜。
    """
    if not models or not param_keys:
        return [], "", ["缺少型号或参数名，无法查询"]

    from ..storage import pg
    pg.load_env()
    reg = get_registry()

    out: list[dict] = []
    warns: list[str] = []
    # ⚠️ 用**路由层定的品类**，不是 ModelRef 自带的 category_id（实测踩的坑）：
    #    `55T7E` 是 tv/monitor 同形歧义，ModelRef.category_id 按"无证据不猜"
    #    设计返回**空串**。若用它拼 SQL（`p.category_id = ''`），
    #    明明库里有数据也查不出来，还会误报"参数表里没这个字段"。
    #    路由层已经用「型号品类 > 参数匹配品类」定过优先级，用它。
    use_cat = category_id or (models[0].category_id if models else "")
    for m in models[:3]:
        cat_for_sql = use_cat or m.category_id
        # ⚠️ 字段以 DDL 为准，别凭印象写（实测踩过：表里没有 unit 列，
        #    单位已经并进 value_text）。改 DDL 后要同步回来。
        sql = """
            SELECT pp.parameter_key, pp.value_text, pp.value_num, pp.value_raw,
                   pp.source_page, pp.value_source, pp.confidence,
                   d.id, d.title, d.source_url, pp.source_excerpt,
                   pd.name, pd.unit, p.model
            FROM products p JOIN product_parameters pp ON pp.product_id=p.id
            LEFT JOIN documents d ON d.id=pp.source_doc_id
            LEFT JOIN parameters pd ON pd.category_id=p.category_id
                                  AND pd.key=pp.parameter_key
            WHERE p.model_normalized=%s AND p.category_id=%s
                  AND pp.parameter_key=ANY(%s)
        """
        with pg.connect() as conn, conn.cursor() as cur:
            cur.execute(sql, (m.normalized, cat_for_sql, list(param_keys)))
            rows = cur.fetchall()

            # ⚠️ 查不到时，若型号是**跨品类同形**，换品类再试（实测踩的坑）：
            #    `55T7E` 同时匹配 tv 和 monitor 两条正则，路由层靠
            #    "屏幕尺寸"这个参数名把它判成了 monitor —— 但它实际是电视。
            #    结果 SQL 用 category_id='monitor' 查，明明库里有 tv 的数据也查不出。
            #
            #    务实修法：**库里有真相**。给定品类查不到，就把该型号可能属于的
            #    其它品类都试一遍。（比继续调消歧权重可靠——权重怎么调都有反例。）
            if not rows:
                from ..config.loader import get_registry as _gr
                for c in _gr().all():
                    if c.id == cat_for_sql:
                        continue
                    cur.execute(sql, (m.normalized, c.id, list(param_keys)))
                    rows = cur.fetchall()
                    if rows:
                        warns.append(
                            f"品类从 {cat_for_sql} 修正为 {c.id}（按库内实际归属）")
                        break

        if not rows:
            warns.append(f"型号 {m.normalized} 的参数表里没有这些字段")
            continue
        for (key, vtext, vnum, vraw, page, vsrc, conf, doc_id, title, url,
             excerpt, name, unit, model_raw) in rows:
            out.append({
                "model": m.normalized, "series": m.series,
                "param_key": key, "value_text": vtext,
                "value_num": vnum, "value_raw": vraw, "unit": unit or "",
                "page": page, "value_source": vsrc,
                "confidence": conf,
                "param_name": name or key, "model_raw": model_raw,
                "document_id": doc_id, "doc_title": title,
                "source_url": url, "text": excerpt,
            })
    return out, sql, warns


def _answer_param(r: RouteResult, question: str) -> Answer:
    """参数查询分支。"""
    a = Answer(question=question, intent="param_query", route=r.to_dict())

    if not r.models:
        a.text = ("我没能识别出你问的是哪个型号。\n"
                  "请把型号写清楚，例如「55C11 支持 HDMI 2.1 吗」。")
        a.confidence = 0.3
        a.warnings.append("未识别到型号")
        return a

    if not r.param_keys:
        a.text = (f"我识别出型号是 {r.models[0].normalized}，"
                  "但没听出你想问哪个参数。\n"
                  "可以试试「支持 HDMI 2.1 吗」「刷新率是多少」这类问法。")
        a.confidence = 0.4
        a.warnings.append("未识别到参数名")
        return a

    rows, sql, warns = _query_params(r.models, r.param_keys, r.category_id)
    a.sql_used = sql
    a.warnings.extend(warns)

    if not rows:
        # 🔴 铁律 1：查不到 ≠ 不支持
        # ⚠️ 文案里**不要出现"不支持"三个字**（实测踩的坑）：
        #    原文案写"不代表产品不支持"，语义是对的，但字面含"不支持"，
        #    ① 用户扫一眼会误读成"不支持"
        #    ② 自动化的"无错误否定"检测会误判（把正确的拒答当成错误否定）
        #    改成"不具备该功能"这类不会误读的表达。
        a.text = (f"型号 {r.models[0].normalized} 的参数表里"
                  f"没有「{r.param_raws[0]}」这个字段。\n\n"
                  "**这只说明我们的资料没收录这个参数，不代表产品不具备该功能。**\n"
                  "想确认的话可以看产品说明书原文，或换一个参数再问。")
        a.confidence = 0.35
        a.refused = True
        return a

    # 有数据 → 组装答案
    lines = []
    for row in rows:
        val = row["value_text"] or (
            f"{row['value_num']}{row['unit'] or ''}"
            if row["value_num"] is not None else "")
        loc = f"（第 {row['page']} 页）" if row["page"] else ""
        lines.append(f"- {row['model_raw']} · {row['param_name']}：**{val}**{loc}")
        a.sources.append({
            "type": "database", "model": row["model"],
            "param_key": row["param_key"], "page": row["page"],
            "value_source": row["value_source"],
            "confidence": row["confidence"],
            "param_name": row["param_name"], "document_id": row["document_id"],
            "doc_title": row["doc_title"], "source_url": row["source_url"],
            "text": row["text"],
        })
    a.text = "\n".join(lines)
    a.confidence = min(0.95, rows[0]["confidence"] or 0.8)
    return a


# ============================================================
# ②b 文档问答
# ============================================================

_SYS_PROMPT = """你是 TCL 产品知识库的问答助手。规则：

1. **只能依据下面给出的资料片段回答**，资料里没有的绝对不许编。
2. 回答必须**标注出处**，格式：（来源：《文档名》第 N 页）
3. 资料不足以回答时，固定回答"资料里没有找到相关内容"，
   **不要用常识推测**。
4. 语言简洁、直接、口语化，不要客套。
5. 如果多个片段说法不一致，把不同说法都列出来并说明来自不同文档。"""


def _answer_qa(r: RouteResult, question: str, index: BM25Index | HybridIndex | None,
               llm_cfg: LLMConfig, top_k: int = 5) -> Answer:
    """文档问答分支。"""
    a = Answer(question=question, intent="doc_qa", route=r.to_dict())

    if index is None:
        raise RuntimeError("检索索引尚未构建，请先运行 scripts/step4_build_index.py")
    where = {"category_id": r.category_id} if r.category_id else None
    if isinstance(index, HybridIndex):
        details = index.search_details(question, top_k=top_k, where=where)
        usable = [(h["chunk"], h["score"]) for h in details]
        similarities = [h["cosine"] for h in details if h["cosine"] is not None]
        # RRF is only rank. Confidence never derives from its numeric scale.
        evidence_confidence = max(similarities, default=0.4)
        if index.vectors is None:
            a.warnings.append("语义检索暂不可用，当前按关键词查找资料；答案仍需原文依据。")
        elif len(index.vectors) < len(index.chunks):
            a.warnings.append("部分资料已具备语义检索，其余资料按关键词查找；答案仍需原文依据。")
    else:
        # Compatibility for explicit BM25 callers and existing evaluation tools.
        hits = index.search(question, top_k=top_k, where=where)
        usable = [(c, s) for c, s in hits if s >= hits[0][1] * 0.35] if hits else []
        evidence_confidence = 0.4
    if not usable:
        a.text = "资料里没有找到和这个问题相关的内容。可以换个说法再问。"
        a.confidence = 0.2
        a.refused = True
        a.warnings.append("没有通过相关性与精确标识符检查的资料")
        return a

    # 拼上下文
    blocks = []
    for i, (c, s) in enumerate(usable, 1):
        title = c.doc_title or Path(c.source_path or "").stem or "未知文档"
        loc = f"第 {c.page} 页" if c.page else "未知页"
        blocks.append(f"【片段{i}】来源：《{title}》{loc}\n{c.text}")
    context = "\n\n".join(blocks)

    user_msg = f"问题：{question}\n\n资料片段：\n{context}"

    try:
        text = llm_mod.chat(_SYS_PROMPT, user_msg, llm_cfg)
    except llm_mod.LLMError as e:
        # LLM 挂了也不能让前端白屏 —— 降级返回检索结果原文
        a.text = ("（模型服务暂时不可用，先返回检索到的原文）\n\n"
                  + "\n\n".join(f"《{c.doc_title or '未知'}》"
                                f"{'第%d页' % c.page if c.page else ''}\n{c.text[:300]}"
                                for c, _ in usable[:3]))
        a.confidence = 0.4
        a.warnings.append(f"LLM 调用失败，已降级：{e}")
        for c, s in usable:
            a.sources.append({
                "type": "chunk", "doc_title": c.doc_title,
                "source_path": c.source_path, "page": c.page,
                "source_url": c.source_url,
                "score": round(s, 2), "text": c.text[:200],
            })
        return a

    a.text = text
    a.confidence = min(0.9, max(0.0, evidence_confidence))
    a.refused = looks_refused(text)
    for c, s in usable:
        a.sources.append({
            "type": "chunk", "doc_title": c.doc_title,
            "source_path": c.source_path, "page": c.page,
            "source_url": c.source_url,
            "score": round(s, 2), "text": c.text[:200],
        })
    return a


# 语义拒答的信号词 —— 用来识别"LLM 在答案里说了没有"
REFUSAL_MARKERS = (
    "资料里没有", "没有找到", "未提及", "资料中未", "没有相关",
    "无法找到", "找不到相关", "资料不足", "没有关于",
)


def looks_refused(text: str) -> bool:
    """答案是否在语义上拒答？

    ⚠️ 为什么需要（实测踩的坑）：
       `refused` 字段只表示**检索层**拒答（BM25 没结果 / 相关性过低）。
       但很多时候检索到了东西，**是 LLM 判断后说"资料里没有"** ——
       这也是拒答，而且是对的行为。

       初版评测只看 `a.refused`，导致两个正确拒答的用例被判失败
       （`TCL 手机怎么刷机` → LLM 答"资料里没有找到相关内容"，但 refused=False）。
    """
    t = text or ""
    return any(m in t for m in REFUSAL_MARKERS)


# ============================================================
# 主入口
# ============================================================

_PIPELINE: dict = {}
from threading import RLock
_PIPELINE_LOCK = RLock()


def get_pipeline(llm_cfg: LLMConfig | None = None) -> dict:
    """Reuse immutable readers until model, corpus or quota state changes."""
    with _PIPELINE_LOCK:
        # Explicit injected pipelines are used by SQL-only callers/tests.
        if _PIPELINE and "model_version" not in _PIPELINE:
            return _PIPELINE
        store = get_model_store()
        version = store.version()  # Capture before reading to detect concurrent publication.
        if not _PIPELINE or version != _PIPELINE.get("model_version"):
            cfg = _PIPELINE.get("llm") or llm_cfg or LLMConfig.from_settings()
            bm25 = _PIPELINE.get("base_bm25")
            if bm25 is None and INDEX_PATH.exists():
                bm25 = BM25Index.load(INDEX_PATH)
            index = store.get_index(bm25=bm25) if bm25 is not None else None
            _PIPELINE.update(index=index, bm25=index.bm25 if index else bm25,
                             base_bm25=bm25,
                             base_index=HybridIndex(bm25) if bm25 else None,
                             llm=cfg, upload_index_error="", model_version=version)
        return _PIPELINE


def refresh_live_index() -> None:
    """Invalidate the reader after publishing text; no embedding HTTP call."""
    with _PIPELINE_LOCK:
        if _PIPELINE:
            _PIPELINE["model_version"] = None
    get_pipeline()


def replace_live_index(index: HybridIndex) -> None:
    """Compatibility for explicit legacy publishers; main readers use ModelStore."""
    with _PIPELINE_LOCK:
        _PIPELINE.update(index=index, bm25=index.bm25, upload_index_error="")


def ask(question: str, llm_cfg: LLMConfig | None = None,
        top_k: int = 5, force_intent: str = "") -> Answer:
    """主入口：问一句，拿一个带出处的答案。"""
    r = route(question)
    if force_intent:
        r = RouteResult(force_intent, r.confidence, r.models,
                        r.category_id, r.param_keys, r.param_raws, "强制指定")

    if r.intent == "param_query":
        return _answer_param(r, question)
    p = get_pipeline(llm_cfg)
    if r.intent == "doc_qa":
        return _answer_qa(r, question, p["index"], p["llm"], top_k)
    # unclear → 默认走文档问答（更安全的默认值：检索不到会拒答）
    r2 = RouteResult("doc_qa", 0.4, r.models, r.category_id,
                     r.param_keys, r.param_raws, "意图不明确，默认文档问答")
    return _answer_qa(r2, question, p["index"], p["llm"], top_k)
