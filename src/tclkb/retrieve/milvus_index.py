"""Milvus Lite 向量后端（可选，默认仍用 vectors.npy）。

为什么是「Milvus 存 + 内存打分」而不是「Milvus 直接出 top-k」
-----------------------------------------------------------
检索层的融合逻辑（`hybrid.py`）需要**全库余弦分数**：
  · 查询闸门要对所有 eligible 片段取 max；
  · RRF 融合要给 BM25 命中的任意片段补上余弦值再判定 min_similarity。
实测 10,352 条向量下：
    Milvus search limit=10     ≈ 14 ms
    Milvus search limit=10,352 ≈ 594 ms   ← 每条新查询都付这个代价，不可接受
    Milvus query 全量取回      ≈ 130~500 ms，只在构建/装载时付一次

所以这里把 Milvus 当**存储**用：构建时写入 collection，读取时一次性取回 ndarray，
打分仍走 numpy。好处是检索行为与 npy 完全一致（零语义变化），
代价是进程启动时多 0.5 秒装载，以及 milvus.db 单进程独占。

**对外契约**
  · collection 命名 `chunks_<uuid>`，一代一个，构建完才切换 selection
  · 主键 `row` = 片段在 chunks 列表里的下标，向量字段 `vector` 已 L2 归一化，度量 COSINE
  · 写入后立刻 flush + 计数校验，校验不过就不允许发布
"""

from __future__ import annotations

import hashlib
import threading
from pathlib import Path

import numpy as np

_CLIENTS: dict[str, object] = {}
_LOCK = threading.Lock()


def _client(uri: Path | str):
    """同一进程内复用 client：milvus-lite 独占 db 文件，重复打开会失败。"""
    key = str(Path(uri).expanduser().resolve())
    with _LOCK:
        client = _CLIENTS.get(key)
        if client is None:
            from pymilvus import MilvusClient  # 延迟导入：不装 milvus-lite 也能用 npy 后端

            Path(key).parent.mkdir(parents=True, exist_ok=True)
            client = MilvusClient(uri=key)
            _CLIENTS[key] = client
        return client


def close_all() -> None:
    """释放文件锁（测试/退出时调用；服务进程正常退出由操作系统回收）。"""
    with _LOCK:
        for client in _CLIENTS.values():
            try:
                client.close()
            except Exception:  # noqa: BLE001 - 关闭失败不应影响退出流程
                pass
        _CLIENTS.clear()


def _schema(client, dimension: int):
    from pymilvus import DataType

    schema = client.create_schema(auto_id=False, enable_dynamic_field=False)
    schema.add_field("row", DataType.INT64, is_primary=True)
    schema.add_field("vector", DataType.FLOAT_VECTOR, dim=dimension)
    params = client.prepare_index_params()
    params.add_index(field_name="vector", index_type="AUTOINDEX", metric_type="COSINE")
    return schema, params


def _ensure_loaded(client, name: str) -> None:
    """Milvus 进程重启后 collection 处于 released 状态，query/search 前必须 load。"""
    client.load_collection(name)


def write_collection(uri: Path | str, name: str, rows: list[int],
                     vectors: np.ndarray, dimension: int, batch: int = 2000) -> str:
    """把一代向量写进独立 collection；返回 collection 名。已存在同名先删（幂等重跑）。"""
    vectors = np.ascontiguousarray(vectors, dtype=np.float32)
    if vectors.shape != (len(rows), dimension):
        raise ValueError("向量数量或维度与行列映射不一致")
    if not np.isfinite(vectors).all():
        raise ValueError("向量包含无效数值")
    client = _client(uri)
    if client.has_collection(name):
        client.drop_collection(name)
    schema, params = _schema(client, dimension)
    client.create_collection(name, schema=schema, index_params=params)
    _ensure_loaded(client, name)
    for start in range(0, len(rows), batch):
        chunk_rows = rows[start:start + batch]
        chunk_vectors = vectors[start:start + batch]
        client.insert(name, data=[{"row": int(r), "vector": v.tolist()}
                                  for r, v in zip(chunk_rows, chunk_vectors)])
    client.flush(name)
    count = count_collection(uri, name)
    if count != len(rows):
        raise ValueError(f"Milvus 写入条数不符：期望 {len(rows)}，实际 {count}")
    return name


def count_collection(uri: Path | str, name: str) -> int:
    client = _client(uri)
    _ensure_loaded(client, name)
    result = client.query(collection_name=name, filter="", output_fields=["count(*)"])
    if not result:
        return 0
    item = result[0]
    if isinstance(item, dict):
        return int(item.get("count(*)", 0))
    return int(str(item).split(":")[1].strip(" }") or 0)


def read_collection(uri: Path | str, name: str, rows: list[int],
                    dimension: int) -> np.ndarray:
    """按 rows 顺序取回整代向量；顺序与 rows 严格对齐（打乱则报错，不猜）。"""
    client = _client(uri)
    if not client.has_collection(name):
        raise ValueError(f"缺少向量集合：{name}")
    _ensure_loaded(client, name)
    fetched = client.query(collection_name=name, filter="row >= 0",
                           output_fields=["row", "vector"], limit=max(len(rows), 1))
    if len(fetched) != len(rows):
        raise ValueError(f"向量集合条数不符：期望 {len(rows)}，实际 {len(fetched)}")
    by_row = {int(item["row"]): item["vector"] for item in fetched}
    missing = [r for r in rows if r not in by_row]
    if missing:
        raise ValueError(f"向量集合缺少片段下标：{missing[:5]}")
    matrix = np.asarray([by_row[r] for r in rows], dtype=np.float32)
    if matrix.shape != (len(rows), dimension):
        raise ValueError("向量集合维度与模型不一致")
    return matrix


def drop_collection(uri: Path | str, name: str) -> None:
    client = _client(uri)
    if client.has_collection(name):
        client.drop_collection(name)


def list_collections(uri: Path | str) -> list[str]:
    return sorted(_client(uri).list_collections())


def vectors_digest(vectors: np.ndarray) -> str:
    return hashlib.sha256(np.ascontiguousarray(vectors, dtype=np.float32).tobytes()).hexdigest()
