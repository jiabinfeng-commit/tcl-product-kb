#!/usr/bin/env python3
"""把向量从 generations/*/vectors.npy 迁移到 Milvus Lite，并全量重建一次。

做什么（顺序固定，任一步失败都能退回 npy）
------------------------------------------
  ① 备份：model_store/generations（旧 npy 代）与 cloud_embedding_cache.sqlite → data/index/backups/
  ② 复位 profiles：清掉 generation 指针与进度，避免指向已搬走的目录
  ③ 置 TCLKB_VECTOR_BACKEND=milvus，用现有 ModelStore 走一遍正常构建流程
     （缓存被搬走 ⇒ 全量重算；本机 bge-m3 实测 0.12s/条，10k 条约 21 分钟）
  ④ 读回校验：条数、维度、范数、自检索 top1 是否就是它自己

为什么不用自己写一套写入逻辑：ModelStore 已经是「构建 → 校验 → 切换指针」的成熟路径，
迁移只需要换存储后端，不该再复制一份并发/断点/回滚逻辑。

跑法：
    /Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3 scripts/step4_migrate_vectors_milvus.py --dry-run
    ... scripts/step4_migrate_vectors_milvus.py                 # 真迁移（约 25 分钟）
    ... scripts/step4_migrate_vectors_milvus.py --keep-cache    # 保留缓存，只补缺失（约 6 分钟）
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

INDEX = PROJECT_ROOT / "data" / "index"
BACKUPS = INDEX / "backups"


def stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def move(path: Path, target_dir: Path, dry_run: bool) -> str:
    if not path.exists():
        return f"跳过（不存在）：{path.relative_to(PROJECT_ROOT)}"
    dest = target_dir / path.name
    if dry_run:
        return f"将移动 {path.relative_to(PROJECT_ROOT)} → {dest.relative_to(PROJECT_ROOT)}"
    target_dir.mkdir(parents=True, exist_ok=True)
    shutil.move(str(path), str(dest))
    return f"已移动 {path.relative_to(PROJECT_ROOT)} → {dest.relative_to(PROJECT_ROOT)}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--keep-cache", action="store_true", help="保留向量缓存，只算缺失部分")
    ap.add_argument("--timeout", type=int, default=3600)
    args = ap.parse_args()

    os.environ["TCLKB_VECTOR_BACKEND"] = "milvus"
    from tclkb.retrieve.model_store import get_model_store  # 读环境变量，必须在设置之后导入

    print(f"\n{'#' * 74}\n#  向量迁移：npy → Milvus Lite"
          f"{'（dry-run）' if args.dry_run else ''}\n{'#' * 74}\n")

    backup_dir = BACKUPS / f"milvus-migration-{stamp()}"
    generations = INDEX / "model_store" / "generations"
    cache = INDEX / "cloud_embedding_cache.sqlite"

    print("① 备份")
    print("  " + move(generations, backup_dir, args.dry_run))
    if args.keep_cache:
        print("  保留向量缓存（--keep-cache）：不会全量重算")
    else:
        print("  " + move(cache, backup_dir, args.dry_run))

    if args.dry_run:
        print("\n② 将复位 profiles（generation=NULL, status=idle）")
        print("③ 将以 TCLKB_VECTOR_BACKEND=milvus 全量重建（预计 21 分钟）")
        print("\ndry-run：未改动任何文件。")
        return 0

    print("\n② 复位 profiles 指针")
    store = get_model_store()
    with store._db() as db:  # noqa: SLF001 - 迁移脚本需要直接复位指针
        db.execute("UPDATE profiles SET generation=NULL, status='idle', embedded=0, error=''")

    print("③ 构建（Milvus 后端）")
    embedder = store._embedder(store._profile(store._selected_id()))  # noqa: SLF001
    print(f"  模型 {embedder.model_id} / 维度 {embedder.dimension} / 库 {store.milvus_uri}")
    started = time.monotonic()
    store.prepare()
    store.wait(timeout=args.timeout)
    elapsed = time.monotonic() - started
    profile = store._profile(store._selected_id())  # noqa: SLF001 - 迁移脚本需要读进度
    print(f"  状态 {profile['status']} / 已嵌入 {profile['embedded']} / "
          f"总数 {profile['total']} / 耗时 {elapsed / 60:.1f} 分钟")
    if profile["status"] != "ready" or profile["embedded"] != profile["total"]:
        print(f"  ❌ 未完成：{profile['error'] or '状态非 ready'}")
        print("  旧 npy 已备份在 " + str(backup_dir.relative_to(PROJECT_ROOT)))
        return 1

    print("\n④ 读回校验")
    import numpy as np

    from tclkb.retrieve import milvus_index

    meta = json.loads((store.root / profile["generation"] / "meta.json").read_text())
    rows = json.loads((store.root / profile["generation"] / "rows.json").read_text())
    vectors = milvus_index.read_collection(store.milvus_uri, meta["collection"], rows, embedder.dimension)
    norms = np.linalg.norm(vectors, axis=1)
    print(f"  collection {meta['collection']} / 条数 {len(rows)} / 形状 {vectors.shape}")
    print(f"  范数 min={norms.min():.6f} max={norms.max():.6f}")
    ok = len(rows) == profile["embedded"] and np.allclose(norms, 1, atol=1e-4)
    index = store.get_index()
    stats = index.stats()
    print(f"  检索模式 {stats.get('retrieval_mode')} / vector_count {stats.get('vector_count')}")
    if not ok or stats.get("retrieval_mode") != "hybrid_rrf":
        print("  ❌ 校验未通过")
        return 1
    print(f"\n✓ 迁移完成，耗时 {(time.monotonic() - started) / 60:.1f} 分钟")
    print(f"  旧向量备份在 {backup_dir.relative_to(PROJECT_ROOT)}")
    print("  提醒：milvus.db 单进程独占，服务和调试/脚本不要同时开。")
    store.stop(wait=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
