#!/usr/bin/env python3
"""录制 LLM 约束抽取的 JSON 响应，供离线回归回放（P3-B2）。

只录制「模型草稿」，不录制最终 Constraints：
草稿仍要经过本地 Pydantic 校验，回放才和线上走同一条路径。

跑法：
    /Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3 scripts/shop_llm_record.py

产物：
    scripts/fixtures/shop_llm_extractions.json
    每条问题一条草稿；重跑会整体覆盖。
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from shop_gold import GOLD  # noqa: E402
from tclkb.serve.llm import LLMConfig  # noqa: E402
from tclkb.shop import extractor  # noqa: E402


def main() -> int:
    items: dict[str, dict] = {}
    failures: list[tuple[str, str]] = []
    for case in GOLD:
        question = case["q"]
        try:
            draft = extractor.live_draft(question)
        except Exception as exc:  # noqa: BLE001 - 录制脚本只负责报告失败
            failures.append((question, f"{type(exc).__name__}: {exc}"))
            print(f"FAIL {question}\n     {type(exc).__name__}: {exc}")
            continue
        items[question] = draft.model_dump()
        shape = draft.model_dump(exclude_none=True, exclude_defaults=True)
        print(f"OK   {question} -> {json.dumps(shape, ensure_ascii=False)}")

    payload = {
        "recorded_at": datetime.now().strftime("%Y-%m-%d"),
        "model": LLMConfig.from_settings().model,
        "notes": "scripts/shop_llm_record.py 录制；草稿仍需本地 Pydantic 校验",
        "items": items,
    }
    extractor.FIXTURE_PATH.parent.mkdir(parents=True, exist_ok=True)
    extractor.FIXTURE_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"\n写入 {extractor.FIXTURE_PATH}：{len(items)}/{len(GOLD)} 条")
    if failures:
        print("失败：")
        for question, reason in failures:
            print(f"  - {question}：{reason}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
