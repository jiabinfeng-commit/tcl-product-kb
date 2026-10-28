"""BM25 + configured cloud embeddings, RRF, and exact identifier safeguards.

RRF is rank, not relevance: a separate cosine gate admits evidence to the LLM.
"""
from __future__ import annotations
import hashlib
import json
import os
import re
from functools import lru_cache
from pathlib import Path
from .bm25 import BM25Index
from .chunker import Chunk
from .embedding import CloudEmbedding, file_sha256

ROOT = Path(__file__).resolve().parents[3]
VECTOR_PATH = ROOT / "data/index/cloud_vectors.npy"
METADATA_PATH = ROOT / "data/index/cloud_vectors.meta.json"
SCHEMA_VERSION = 2
PREPROCESSING = "title_heading_text_v1"
FAULT_CONTEXT = re.compile(r"故障|报(?:错|警|码)?|错误|显示|出现|代码")
ASCII_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./+()\-]*")
FAULT_CODE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{1,2}[0-9]{1,4})(?![A-Za-z0-9])")


def corpus_checksum(chunks: list[Chunk]) -> str:
    h = hashlib.sha256()
    for c in chunks:
        h.update(json.dumps(c.to_dict(), ensure_ascii=False, sort_keys=True,
                            separators=(",", ":")).encode())
        h.update(b"\n")
    return h.hexdigest()


def passage_text(c: Chunk) -> str:
    return "\n".join(s for s in (c.doc_title, c.heading, c.text) if s)


def normalize_identifier(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", value).upper()


def code_tokens(text: str) -> list[str]:
    """Shared document/query token semantics: E5/E6 is a list, not KFR.../E5.

    ASCII decimal suffixes (E5.1), longer codes (E50), and product model
    components must never become an exact match for E5. Chinese adjacency is
    valid; Python word boundaries would incorrectly reject it.
    """
    result = []
    for match in ASCII_TOKEN.finditer(text):
        parts = match.group(0).rstrip(".").split("/")
        if all(re.fullmatch(r"[A-Za-z]{1,2}[0-9]{1,4}",p) for p in parts):
            result.extend(p.upper() for p in parts)
    return list(dict.fromkeys(result))


def fault_codes(question: str) -> list[str]:
    # Attach context locally to a COMPLETE token. Preserve the existing
    # trigger+gap path (C11 显示 E5), and accept explicit code-first phrases
    # (E0故障码 / E5是什么故障 / E5错误怎么办). Require a classification
    # or handling question, not a bare following 故障/显示/代码 or possessive
    # 的: C11的故障 / C11故障维修 / C11代码是什么 keep their product identity.
    # Explicit product prefixes protect only the new handling/meaning forms;
    # an unqualified short identifier remains linguistically ambiguous.
    def product_prefix(prefix: str, raw: str) -> bool:
        if re.search(r"(?:产品型号|型号|这款|这台)\s*[:：]?\s*$", prefix):
            return True
        from ..config.loader import get_registry
        for cat in get_registry().all():
            if (raw.upper() in {value.upper() for value in cat.model_excludes}
                    or not any(re.fullmatch(pattern.regex, raw, re.I)
                               for pattern in cat.model_patterns)):
                continue
            for name in (cat.name, cat.display_name, *cat.aliases, *cat.context_hints):
                if not name:
                    continue
                boundary = r"(?<![A-Za-z0-9])" if name[0].isascii() and name[0].isalnum() else ""
                if re.search(boundary + re.escape(name) + r"\s*(?:型号\s*)?[:：]?\s*$",
                             prefix, re.I):
                    return True
        return False

    result = []
    for token in ASCII_TOKEN.finditer(question):
        codes = code_tokens(token.group(0))
        if not codes:
            continue  # Do not split E5.1 or KFR-35GW/E5 into an E5 code.
        triggers = list(FAULT_CONTEXT.finditer(question[:token.start()]))
        preceding = False
        if triggers:
            gap = question[triggers[-1].end():token.start()]
            preceding = bool(re.fullmatch(
                r"[\s:：,，、]*(?:(?:故障|错误|代码|故障码|为|了|出|是)[\s:：,，、]*)*",gap))
        following = re.match(
            r"[\s:：,，、]*(?:(?:故障|错误)(?:代码|码)|"
            r"(?:是|为|表示|代表|意味着)\s*(?:什么|哪(?:一)?(?:种|类)|何种)\s*(?:故障|错误))",
            question[token.end():])
        handling = re.match(
            r"[\s:：,，、]*(?:(?:故障|错误)\s*(?:怎么办|怎么(?:处理|解决|排查)|如何(?:处理|解决|排查))|"
            r"代码\s*(?:是\s*什么\s*意思|(?:表示|代表|意味着)\s*什么))",
            question[token.end():])
        if preceding or following or (handling and not product_prefix(
                question[:token.start()], token.group(0))):
            result.extend(codes)
    return list(dict.fromkeys(result))


def is_fault_model(raw: str, codes: list[str]) -> bool:
    tokens = code_tokens(raw)
    return bool(codes and tokens) and all(t in codes for t in tokens) and (
        normalize_identifier(raw) == "".join(tokens))


def query_identifiers(question: str) -> tuple[list[str], list[str]]:
    from ..normalize.model import resolve
    codes = fault_codes(question)
    models = [m.normalized for m in resolve(question)
              if m.normalized not in codes and not is_fault_model(m.raw,codes)]
    models = [m for m in dict.fromkeys(models)
              if not any(m != n and m in n for n in models)]
    return models, codes


def has_exact_code(text: str, code: str) -> bool:
    return code.upper() in code_tokens(text)


def identifiers_match(c: Chunk, models: list[str], codes: list[str]) -> bool:
    parts = (c.doc_title, c.heading, c.text)
    def has_model(model: str) -> bool:
        pattern = r"(?<![A-Za-z0-9])" + r"[-_./+()\s]*".join(model) + r"(?![A-Za-z0-9])"
        return any(re.search(pattern,part,re.I) for part in parts)
    return all(has_model(m) for m in models) and all(
        has_exact_code(c.text,code) for code in codes)


class HybridIndex:
    def __init__(self, bm25: BM25Index, vectors=None, metadata: dict | None = None,
                 embedding: CloudEmbedding | None = None,
                 min_similarity: float | None = None, unavailable_reason: str = "",
                 min_query_similarity: float | None = None,
                 vector_chunk_indices=None):
        self.bm25 = bm25
        self.chunks = bm25.chunks
        self.vectors = vectors
        self.vector_chunk_indices = None
        if vector_chunk_indices is not None:
            import numpy as np
            rows = np.asarray(vector_chunk_indices, dtype=np.int64)
            if (vectors is None or rows.ndim != 1 or len(rows) != len(vectors)
                    or len(set(rows.tolist())) != len(rows)
                    or (rows < 0).any() or (rows >= len(self.chunks)).any()):
                raise ValueError("部分向量与资料切片的对应关系无效")
            self.vector_chunk_indices = rows
        self.metadata = metadata or {}
        self._embedding = embedding
        from ..config.loader import load_settings
        cfg = load_settings().retrieval
        self.bm25_top_k = cfg.bm25_top_k
        self.vector_top_k = cfg.vector_top_k
        self.rrf_k = cfg.rrf_k
        self.min_similarity = float(os.environ.get("TCLKB_RETRIEVAL_MIN_SIMILARITY", str(cfg.min_similarity))) \
            if min_similarity is None else min_similarity
        self.min_query_similarity = float(os.environ.get(
            "TCLKB_RETRIEVAL_MIN_QUERY_SIMILARITY", str(cfg.min_query_similarity))) \
            if min_query_similarity is None else min_query_similarity
        if not all(-1 <= x <= 1 for x in (self.min_similarity,self.min_query_similarity)):
            raise ValueError("余弦阈值必须在[-1,1]范围内")
        self.unavailable_reason = unavailable_reason

    @classmethod
    def load(cls, bm25: BM25Index, vector_path: Path = VECTOR_PATH,
             metadata_path: Path = METADATA_PATH, **kwargs) -> "HybridIndex":
        import numpy as np
        embedder = kwargs.pop("embedding", None) or CloudEmbedding()
        try:
            meta = json.loads(metadata_path.read_text())
            if meta.get("schema_version") != SCHEMA_VERSION:
                raise ValueError("向量格式版本不兼容")
            if meta.get("corpus_sha256") != corpus_checksum(bm25.chunks):
                raise ValueError("语料已变化，需要重建向量")
            if (meta.get("embedding_config_sha256") != embedder.fingerprint()
                    or meta.get("preprocessing") != PREPROCESSING
                    or any(meta.get(k) != v for k,v in embedder.metadata().items())):
                raise ValueError("云向量模型或预处理配置不兼容")
            if meta.get("vectors_sha256") != file_sha256(vector_path):
                raise ValueError("向量文件校验失败")
            vectors = np.load(vector_path, mmap_mode="r", allow_pickle=False)
            if vectors.shape != (len(bm25.chunks), embedder.dimension):
                raise ValueError("向量数量或维度与语料不一致")
            if vectors.dtype != np.float32 or not np.isfinite(vectors).all():
                raise ValueError("向量包含无效数据")
            return cls(bm25, vectors, meta, embedding=embedder, **kwargs)
        except (OSError, ValueError, KeyError) as exc:
            return cls(bm25, unavailable_reason=str(exc), embedding=embedder, **kwargs)

    @property
    def embedding(self) -> CloudEmbedding:
        if self._embedding is None:
            self._embedding = CloudEmbedding()
            if self._embedding.fingerprint() != self.metadata.get("embedding_config_sha256"):
                self._embedding = None
                raise ValueError("云端模型配置与向量版本不同，请重建向量")
        return self._embedding

    @lru_cache(maxsize=128)
    def _cosine_scores(self, query: str):
        scores = self.vectors @ self.embedding.query(query)
        if self.vector_chunk_indices is None:
            return scores
        import numpy as np
        complete = np.full(len(self.chunks), -1.0, dtype=np.float32)
        complete[self.vector_chunk_indices] = scores
        return complete

    def search(self, query: str, top_k: int = 5, where: dict | None = None):
        return [(h["chunk"], h["score"]) for h in self.search_details(query, top_k, where)]

    def search_details(self, query: str, top_k: int = 5, where: dict | None = None):
        if not query.strip() or top_k < 1 or not self.chunks:
            return []
        models, codes = query_identifiers(query)
        eligible = [i for i, c in enumerate(self.chunks)
                    if (not where or all(getattr(c, key, None) == value
                                         for key, value in where.items()))
                    and (not (models or codes) or identifiers_match(c, models, codes))]
        if not eligible:
            return []
        lexical_all = self.bm25.search(query, top_k=len(self.chunks), where=where)
        chunk_ids = {id(c): i for i, c in enumerate(self.chunks)}
        allowed = set(eligible)
        lexical = [(chunk_ids[id(c)], s) for c, s in lexical_all
                   if chunk_ids[id(c)] in allowed][:self.bm25_top_k]
        if self.vectors is None:
            return [{"chunk": self.chunks[i], "score": s, "bm25_score": s,
                     "cosine": None, "mode": "bm25_fallback"}
                    for i, s in lexical[:top_k]]
        try:
            scores = self._cosine_scores(query)
        except (OSError, ValueError, RuntimeError, ImportError) as exc:
            self.unavailable_reason = str(exc)
            self.vectors = None
            return [{"chunk": self.chunks[i], "score": s, "bm25_score": s,
                     "cosine": None, "mode": "bm25_fallback"}
                    for i, s in lexical[:top_k]]
        # Query gate uses the best eligible cosine BEFORE top-k/RRF. Candidate
        # floor is separate, so a useful lower-ranked paragraph is not erased.
        # Exact fault-code hits are deterministic lexical evidence; they do not
        # depend on embedding distance. Model-only hits never get this bypass.
        covered = set(self.vector_chunk_indices.tolist()) if self.vector_chunk_indices is not None else None
        # Unprepared passages keep their normal keyword path. Their missing
        # vectors are never interpreted as evidence of irrelevance.
        lexical_unprepared = {i for i, _ in lexical if covered is not None and i not in covered}
        if (not codes and not lexical_unprepared
                and max(float(scores[i]) for i in eligible) < self.min_query_similarity):
            return []
        semantic = sorted((i for i in eligible if covered is None or i in covered),
                          key=lambda i: (-float(scores[i]), i))[:self.vector_top_k]
        fused: dict[int, float] = {}
        bm_scores = dict(lexical)
        for ranked in ([i for i, _ in lexical], semantic):
            for rank, i in enumerate(ranked, 1):
                if (float(scores[i]) >= self.min_similarity or (codes and i in bm_scores)
                        or i in lexical_unprepared):
                    fused[i] = fused.get(i, 0.0) + 1.0 / (self.rrf_k + rank)
        ordered = sorted(fused, key=lambda i: (-fused[i], -float(scores[i]), i))
        return [{"chunk": self.chunks[i], "score": fused[i],
                 "bm25_score": bm_scores.get(i, 0.0), "cosine": None if i in lexical_unprepared else float(scores[i]),
                 "mode": "bm25_unprepared" if i in lexical_unprepared else "hybrid_rrf"} for i in ordered[:top_k]]

    def stats(self) -> dict:
        return {**self.bm25.stats(),
                "retrieval_mode": "hybrid_rrf" if self.vectors is not None else "bm25_fallback",
                "embedding_model": self.metadata.get("model_id"),
                "embedding_provider": self.metadata.get("provider"),
                "vector_count": len(self.vectors) if self.vectors is not None else 0,
                "semantic_coverage": {"embedded": len(self.vectors) if self.vectors is not None else 0,
                                      "total": len(self.chunks)},
                "min_similarity": self.min_similarity,
                "min_query_similarity": self.min_query_similarity,
                "retrieval_warning": self.unavailable_reason or None}
