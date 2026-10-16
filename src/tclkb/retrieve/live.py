"""Upload index generations: preserve the evaluated base and publish complete deltas.

Only new passages call the configured cloud embedder. A manifest is replaced
after every artifact has been verified; active query objects are never mutated.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import uuid
from pathlib import Path

import numpy as np

from .bm25 import BM25Index
from .chunker import Chunk
from .embedding import CloudEmbedding, file_sha256
from .hybrid import HybridIndex, corpus_checksum, passage_text

ROOT = Path(__file__).resolve().parents[3]
LIVE_ROOT = ROOT / "data/index/uploads"
CACHE_PATH = ROOT / "data/index/cloud_embedding_cache.sqlite"


def _atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    with temp.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, path)


def manifest(store: Path = LIVE_ROOT) -> dict:
    path = store / "manifest.json"
    if not path.exists():
        return {"schema": 1, "documents": {}}
    data = json.loads(path.read_text())
    if data.get("schema") != 1 or not isinstance(data.get("documents"), dict):
        raise ValueError("上传索引目录版本不兼容")
    return data


def _read_delta(store: Path, entry: dict, fingerprint: str):
    directory = (store / entry["directory"]).resolve()
    if not directory.is_relative_to(store.resolve()):
        raise ValueError("上传索引路径无效")
    meta = json.loads((directory / "meta.json").read_text())
    if meta.get("fingerprint") != fingerprint:
        raise ValueError("上传向量模型配置已变化，请重新处理资料")
    raw = json.loads((directory / "chunks.json").read_text())
    chunks = [Chunk(**item) for item in raw]
    if meta.get("corpus_sha256") != corpus_checksum(chunks):
        raise ValueError("上传切片校验失败")
    if meta.get("vectors_sha256") != file_sha256(directory / "vectors.npy"):
        raise ValueError("上传向量校验失败")
    vectors = np.load(directory / "vectors.npy", allow_pickle=False)
    if (vectors.shape != (len(chunks), meta["dimension"]) or vectors.dtype != np.float32
            or not np.isfinite(vectors).all()
            or not np.allclose(np.linalg.norm(vectors, axis=1), 1, atol=1e-4)):
        raise ValueError("上传向量数量或数值无效")
    return chunks, vectors


def combine(base: HybridIndex, entries: dict, store: Path = LIVE_ROOT) -> HybridIndex:
    if not entries:
        return base
    if base.vectors is None:
        raise ValueError("原有云向量索引不可用，请先恢复索引后重试导入")
    fingerprint = base.metadata.get("embedding_config_sha256", "")
    chunks, arrays = list(base.chunks), [base.vectors]
    for document_id in sorted(entries, key=int):
        added, vectors = _read_delta(store, entries[document_id], fingerprint)
        if vectors.shape[1] != base.vectors.shape[1]:
            raise ValueError("上传向量维度与原有索引不同")
        chunks.extend(added)
        arrays.append(vectors)
    bm25 = BM25Index(k1=base.bm25.k1, b=base.bm25.b)
    bm25.build(chunks)
    vectors = np.concatenate(arrays, axis=0)
    vectors.flags.writeable = False
    return HybridIndex(bm25, vectors, dict(base.metadata), embedding=base.embedding)


def load_live(base: HybridIndex, store: Path = LIVE_ROOT) -> HybridIndex:
    return combine(base, manifest(store)["documents"], store)


def publish_text_document(chunks: list[Chunk], document_id: int,
                          store: Path = LIVE_ROOT) -> None:
    """Publish searchable originals without requiring any cloud quota.

    Model-specific vectors are maintained separately by ModelStore. Existing
    matching legacy generations remain intact for cache import and rollback.
    """
    if not chunks:
        raise ValueError("文档没有可检索内容")
    data = manifest(store)
    key = str(document_id)
    if key in data["documents"]:
        directory = (store / data["documents"][key]["directory"]).resolve()
        if not directory.is_relative_to(store.resolve()):
            raise ValueError("上传索引路径无效")
        prior = [Chunk(**item) for item in json.loads((directory / "chunks.json").read_text())]
        if corpus_checksum(prior) == corpus_checksum(chunks):
            return
    directory = store / f"doc-{document_id}-{uuid.uuid4().hex}"
    directory.mkdir(parents=True)
    _atomic_json(directory / "chunks.json", [chunk.to_dict() for chunk in chunks])
    _atomic_json(directory / "meta.json", {"corpus_sha256": corpus_checksum(chunks),
                                           "kind": "text_only"})
    data["documents"][key] = {"directory": directory.name, "kind": "text_only"}
    _atomic_json(store / "manifest.json", data)


def encode_cached(chunks: list[Chunk], embedder: CloudEmbedding,
                  cache_path: Path = CACHE_PATH, progress=None) -> np.ndarray:
    texts = [passage_text(chunk) for chunk in chunks]
    hashes = [hashlib.sha256(text.encode()).hexdigest() for text in texts]
    unique = dict(zip(hashes, texts))
    fingerprint = embedder.fingerprint()
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    found = {}
    with sqlite3.connect(cache_path, timeout=30) as cache:
        cache.execute("CREATE TABLE IF NOT EXISTS embeddings "
                      "(config_hash TEXT,text_hash TEXT,vector BLOB,"
                      "PRIMARY KEY(config_hash,text_hash))")
        keys = list(unique)
        for start in range(0, len(keys), 200):
            part = keys[start:start + 200]
            placeholders = ",".join("?" for _ in part)
            for key, value in cache.execute(
                    f"SELECT text_hash,vector FROM embeddings WHERE config_hash=? "
                    f"AND text_hash IN ({placeholders})", [fingerprint, *part]):
                try:
                    vector = np.frombuffer(value, dtype=np.float32).copy()
                except (ValueError, TypeError):
                    # A corrupt cache entry is a miss; it must not poison retries.
                    continue
                if (vector.shape == (embedder.dimension,) and np.isfinite(vector).all()
                        and np.isclose(np.linalg.norm(vector), 1, atol=1e-4)):
                    found[key] = vector
        pending = [key for key in unique if key not in found]
        for start in range(0, len(pending), embedder.batch_size):
            group = pending[start:start + embedder.batch_size]
            vectors = embedder.encode([unique[key] for key in group])
            cache.executemany("INSERT OR REPLACE INTO embeddings VALUES (?,?,?)",
                              [(fingerprint, key, vector.astype(np.float32).tobytes())
                               for key, vector in zip(group, vectors)])
            cache.commit()
            found.update(zip(group, vectors))
            if progress:
                progress(len(found), len(unique))
    if not texts:
        raise ValueError("文档没有可检索的内容")
    return np.stack([found[key] for key in hashes]).astype(np.float32)


def publish_document(base: HybridIndex, chunks: list[Chunk], document_id: int,
                     store: Path = LIVE_ROOT, cache_path: Path = CACHE_PATH,
                     progress=None) -> HybridIndex:
    """Caller serializes writers; failed publications leave the active manifest intact."""
    data = manifest(store)
    key = str(document_id)
    if key in data["documents"]:
        prior, _ = _read_delta(store, data["documents"][key],
                              base.metadata.get("embedding_config_sha256", ""))
        if corpus_checksum(prior) == corpus_checksum(chunks):
            return combine(base, data["documents"], store)
    embedder = CloudEmbedding()
    if embedder.fingerprint() != base.metadata.get("embedding_config_sha256"):
        raise ValueError("云模型配置与原有向量索引不同，请先重建索引")
    vectors = encode_cached(chunks, embedder, cache_path, progress)
    directory = store / f"doc-{document_id}-{uuid.uuid4().hex}"
    directory.mkdir(parents=True)
    _atomic_json(directory / "chunks.json", [chunk.to_dict() for chunk in chunks])
    with (directory / "vectors.npy").open("wb") as stream:
        np.save(stream, vectors, allow_pickle=False)
        stream.flush()
        os.fsync(stream.fileno())
    _atomic_json(directory / "meta.json", {
        "fingerprint": embedder.fingerprint(), "dimension": embedder.dimension,
        "corpus_sha256": corpus_checksum(chunks),
        "vectors_sha256": file_sha256(directory / "vectors.npy")})
    data["documents"][key] = {"directory": directory.name}
    combined = combine(base, data["documents"], store)
    _atomic_json(store / "manifest.json", data)
    return combined
