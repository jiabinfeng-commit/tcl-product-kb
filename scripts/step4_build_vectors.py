#!/usr/bin/env python3
"""Build configured cloud embeddings with persistent, resumable per-text cache."""
from __future__ import annotations
import argparse
import hashlib
import json
import os
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--batch-size", type=int, default=None)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--output-dir", type=Path, help="默认 data/index；不会写入原始资料")
    args = ap.parse_args()
    if not 1 <= args.workers <= 8:
        ap.error("workers must be between 1 and 8")
    import numpy as np
    from tclkb.retrieve.bm25 import BM25Index
    from tclkb.retrieve.embedding import CloudEmbedding, file_sha256
    from tclkb.retrieve.hybrid import (VECTOR_PATH, METADATA_PATH, SCHEMA_VERSION,
                                      PREPROCESSING, corpus_checksum, passage_text)
    output = args.output_dir or VECTOR_PATH.parent
    output.mkdir(parents=True, exist_ok=True)
    vector_path, metadata_path = output / VECTOR_PATH.name, output / METADATA_PATH.name
    index = BM25Index.load(ROOT / "data/index/bm25.json")
    if not index.chunks:
        raise RuntimeError("BM25索引为空，不能构建向量")
    embedder = CloudEmbedding()
    batch_size = args.batch_size or embedder.batch_size
    if not 1 <= batch_size <= embedder.batch_size:
        ap.error("batch-size must be positive and no larger than configured service limit")
    texts = [passage_text(c) for c in index.chunks]
    hashes = [hashlib.sha256(text.encode()).hexdigest() for text in texts]
    by_hash = dict(zip(hashes, texts))
    config_hash = embedder.fingerprint()
    cache_path = output / "cloud_embedding_cache.sqlite"
    started = time.monotonic()
    with sqlite3.connect(cache_path) as cache:
        cache.execute("CREATE TABLE IF NOT EXISTS embeddings "
                      "(config_hash TEXT, text_hash TEXT, vector BLOB, "
                      "PRIMARY KEY(config_hash,text_hash))")
        found = {key: np.frombuffer(value,dtype=np.float32).copy()
                 for key,value in cache.execute(
                     "SELECT text_hash,vector FROM embeddings WHERE config_hash=?",(config_hash,))
                 if key in by_hash}
        if any(v.shape != (embedder.dimension,) or not np.isfinite(v).all()
               or not np.isclose(np.linalg.norm(v),1,atol=1e-4) for v in found.values()):
            raise ValueError("断点缓存无效，请移走 cloud_embedding_cache.sqlite 后重试")
        pending = [key for key in by_hash if key not in found]
        print(json.dumps({"provider":"cloud", "model":embedder.model_id,
            "chunks":len(texts), "unique_texts":len(by_hash), "cached":len(found),
            "pending":len(pending), "batch_size":batch_size,"workers":args.workers}),flush=True)
        batches = [pending[n:n+batch_size] for n in range(0,len(pending),batch_size)]
        # SQLite writes happen in the main thread, committed after every response.
        # A failed run retains successful batches; ambiguous network failures may
        # still have incurred provider charges before a retry.
        failures = []
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            futures = {pool.submit(embedder.encode,[by_hash[k] for k in group],batch_size):group
                       for group in batches}
            for number,future in enumerate(as_completed(futures),1):
                group = futures[future]
                try:
                    values = future.result()
                except Exception as exc:
                    # Collect every in-flight success, so completed paid API
                    # responses are committed even when another batch fails.
                    failures.append(type(exc).__name__+": "+str(exc))
                    continue
                cache.executemany("INSERT OR REPLACE INTO embeddings VALUES (?,?,?)",
                    [(config_hash,key,value.astype(np.float32).tobytes())
                     for key,value in zip(group,values)])
                cache.commit()
                found.update(zip(group,values))
                if number == 1 or number % 10 == 0 or number == len(batches):
                    print(f"云端向量 {len(found)}/{len(by_hash)}，耗时 {time.monotonic()-started:.1f}s",flush=True)
        if failures:
            raise RuntimeError(f"{len(failures)} 批请求失败；成功批次已保存供断点重试。"+failures[0])
    vectors = np.stack([found[key] for key in hashes]).astype(np.float32)
    if not np.isfinite(vectors).all() or not np.allclose(np.linalg.norm(vectors,axis=1),1,atol=1e-4):
        raise ValueError("构建结果包含无效向量")
    temp = vector_path.with_suffix(".npy.tmp")
    with temp.open("wb") as f:
        np.save(f,vectors,allow_pickle=False)
    meta = {"schema_version":SCHEMA_VERSION,
        "created_at":datetime.now(timezone.utc).isoformat(),
        "chunks":len(index.chunks),"corpus_sha256":corpus_checksum(index.chunks),
        "preprocessing":PREPROCESSING,"vectors_sha256":file_sha256(temp),
        "embedding_config_sha256":config_hash,**embedder.metadata()}
    meta_temp = metadata_path.with_suffix(".json.tmp")
    meta_temp.write_text(json.dumps(meta,ensure_ascii=False,indent=2),encoding="utf-8")
    os.replace(temp,vector_path)
    os.replace(meta_temp,metadata_path)
    print(json.dumps({"vectors":str(vector_path),"shape":list(vectors.shape),
        "bytes":vector_path.stat().st_size,"elapsed_seconds":round(time.monotonic()-started,2)},ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
