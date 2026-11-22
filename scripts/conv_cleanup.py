#!/usr/bin/env python3
"""会话清理入口。

跑法：
    # 只看会删多少，不动数据
    python scripts/conv_cleanup.py --dry-run

    # 真正执行（默认保留 30 天）
    python scripts/conv_cleanup.py

    # 自定义保留期
    python scripts/conv_cleanup.py --days 7
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from tclkb.shop.cleanup import (  # noqa: E402
    DEFAULT_RETENTION_DAYS,
    cleanup_checkpoints,
    cleanup_sessions,
)
from tclkb.storage import pg  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="清理超过保留期的电商会话")
    parser.add_argument("--dry-run", action="store_true", help="只统计，不删除")
    parser.add_argument("--days", type=int, default=DEFAULT_RETENTION_DAYS,
                        help=f"保留天数（默认 {DEFAULT_RETENTION_DAYS}）")
    args = parser.parse_args()
    if args.days <= 0:
        parser.error("--days 必须大于 0")

    pg.load_env()
    report = {"sessions": cleanup_sessions(days=args.days, dry_run=args.dry_run)}
    # 会话删完后检查点才可能出现孤儿，顺序不能反。
    report["checkpoints"] = cleanup_checkpoints(dry_run=args.dry_run)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
