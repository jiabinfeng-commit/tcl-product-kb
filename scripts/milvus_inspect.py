#!/usr/bin/env python3
"""看一眼 Milvus Lite 里到底存了什么。

为什么需要它：`milvus.db` 单进程独占，服务在跑时直接开会报 Open local milvus failed。
本脚本遇到占用会自动整目录热拷一份快照再用（向量构建完就不再改写，热拷安全），
所以**不需要停服务**。

能看的东西：
  · 有哪些 collection、各多少条、维度
  · 每个 collection 里「行号 → 片段文本」的对应关系（这是它比裸 npy 多出来的可读性）
  · 指定行的向量前几维、范数
  · 拿某一行的向量做一次近邻检索，验证语义是否真的对上了

用法：
    PY=/Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3
    $PY scripts/milvus_inspect.py                      # 概览 + 抽样
    $PY scripts/milvus_inspect.py --row 1234           # 看第 1234 行
    $PY scripts/milvus_inspect.py --search-row 1234    # 用第 1234 行向量找近邻
    $PY scripts/milvus_inspect.py --no-snapshot        # 强制直连（需先停服务）
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

INDEX = PROJECT_ROOT / "data" / "index"
DEFAULT_URI = INDEX / "milvus.db"


def snapshot(uri: Path) -> Path:
    target = Path(tempfile.mkdtemp(prefix="milvus-inspect-")) / "snapshot.db"
    shutil.copytree(uri, target)
    return target


def is_locked(uri: Path) -> bool:
    """先探 LOCK 文件，避免直接打开触发 milvus_lite 打印一大段栈。"""
    import fcntl

    lock = uri / "LOCK"
    if not lock.exists():
        return False
    try:
        with lock.open("r+") as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                return False
            except OSError:
                return True
    except OSError:
        return True


def open_client(uri: Path, allow_snapshot: bool):
    """优先直连；被服务占用时退到快照。"""
    from tclkb.retrieve import milvus_index

    if not is_locked(uri):
        try:
            milvus_index.list_collections(uri)
            return milvus_index, uri, None
        except Exception:  # noqa: BLE001 - 落到快照分支
            pass
    if not allow_snapshot:
        raise SystemExit(f"{uri} 正被其他进程占用（服务在跑？）\n去掉 --no-snapshot 或先停服务")
    snap = snapshot(uri)
    milvus_index.list_collections(snap)
    return milvus_index, snap, f"库被占用，已改用快照 {snap}"


def load_generation_meta() -> tuple[dict | None, dict | None]:
    """读出当前生效代的 meta.json 与 chunks.json（片段文本来自这里）。"""
    profiles = INDEX / "model_store" / "profiles.sqlite"
    if not profiles.exists():
        return None, None
    import sqlite3

    with sqlite3.connect(profiles) as db:
        row = db.execute(
            "SELECT p.generation FROM selection s JOIN profiles p ON p.id = s.profile_id "
            "WHERE s.singleton = 1"
        ).fetchone()
    if not row or not row[0]:
        return None, None
    directory = INDEX / "model_store" / row[0]
    meta = json.loads((directory / "meta.json").read_text())
    chunks = {c["row"] if "row" in c else i: c for i, c in enumerate(
        json.loads((directory / "chunks.json").read_text()))}
    return meta, chunks


def preview(chunk: dict, width: int = 110) -> str:
    title = chunk.get("doc_title") or ""
    heading = chunk.get("heading") or ""
    text = (chunk.get("text") or "").replace("\n", " ")
    head = " / ".join(x for x in (title, heading) if x)
    out = f"{head} :: {text}" if head else text
    return out[:width]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--uri", default=str(DEFAULT_URI))
    ap.add_argument("--collection", default="")
    ap.add_argument("--limit", type=int, default=8, help="抽样条数")
    ap.add_argument("--row", type=int, default=None, help="查看某一行")
    ap.add_argument("--search-row", type=int, default=None, help="用某一行的向量做近邻检索")
    ap.add_argument("--no-snapshot", action="store_true")
    args = ap.parse_args()

    import numpy as np

    uri = Path(args.uri)
    if not uri.exists():
        raise SystemExit(f"找不到 {uri}")

    milvus_index, used_uri, note = open_client(uri, not args.no_snapshot)
    if note:
        print(f"提示：{note}\n")

    meta, chunks = load_generation_meta()
    names = [n for n in milvus_index.list_collections(used_uri) if n.startswith("chunks_")]
    if args.collection:
        names = [n for n in names if n == args.collection]
    print(f"集合 {len(names)} 个：{names}")
    if meta:
        print(f"当前生效代：backend={meta.get('backend')} collection={meta.get('collection')} "
              f"chunks={meta.get('chunks')} embedded={meta.get('embedded')}")
        print(f"模型：{meta.get('model_id')} / 维度 {meta.get('dimension')} / "
              f"归一化 {meta.get('normalization')}")

    client = milvus_index._client(used_uri)  # noqa: SLF001 - 只读查看，复用同一连接
    for name in names:
        count = milvus_index.count_collection(used_uri, name)
        milvus_index._ensure_loaded(client, name)  # noqa: SLF001
        print(f"\n=== {name} ：{count} 条")
        sample = client.query(collection_name=name, filter="row >= 0",
                              output_fields=["row", "vector"], limit=args.limit)
        for item in sample:
            row = int(item["row"])
            vec = np.asarray(item["vector"], dtype=np.float32)
            text = preview(chunks.get(row, {})) if chunks else ""
            print(f"  row {row:5d} | ‖v‖={np.linalg.norm(vec):.6f} | v[:4]={np.round(vec[:4], 4)}")
            if text:
                print(f"          → {text}")

    if args.row is not None and names:
        name = names[0]
        milvus_index._ensure_loaded(client, name)  # noqa: SLF001
        got = client.query(collection_name=name, filter=f"row == {args.row}",
                           output_fields=["row", "vector"], limit=1)
        if not got:
            print(f"\nrow {args.row} 不在 {name} 里")
        else:
            vec = np.asarray(got[0]["vector"], dtype=np.float32)
            print(f"\n=== row {args.row}")
            print(f"  范数 {np.linalg.norm(vec):.6f} / 维度 {vec.shape[0]} / 前 8 维 {np.round(vec[:8], 5)}")
            if chunks and args.row in chunks:
                print(f"  片段：{preview(chunks[args.row], 300)}")

    if args.search_row is not None and names:
        name = names[0]
        milvus_index._ensure_loaded(client, name)  # noqa: SLF001
        got = client.query(collection_name=name, filter=f"row == {args.search_row}",
                           output_fields=["row", "vector"], limit=1)
        if not got:
            raise SystemExit(f"row {args.search_row} 不存在，无法检索")
        query_vec = np.asarray(got[0]["vector"], dtype=np.float32).tolist()
        hits = client.search(collection_name=name, data=[query_vec], limit=5)
        print(f"\n=== 用 row {args.search_row} 的向量找最近邻")
        for hit in hits[0]:
            # pymilvus 3.x 的 Hit 用属性访问；下标访问只在带 output_fields 时才可用
            row = int(hit.id)
            distance = float(hit.distance)
            text = preview(chunks.get(row, {}), 80) if chunks else ""
            print(f"  row {row:5d} 相似度 {distance:.6f} | {text}")

    milvus_index.close_all()
    return 0


if __name__ == "__main__":
    sys.exit(main())
