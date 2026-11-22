#!/usr/bin/env python3
"""客户端断连回归：图不再推进、不再推事件，但本轮结果照常投影。

跑法：
    PYTHONPATH=src python3 scripts/agent_check_cancel.py

验证三件事：
    1. 取消信号已置位时，模型一次都不调用（图在下个节点边界停下）；
    2. 不产生 answer.final / answer.delta（客户端已经没人接收）；
    3. conv_message 里仍有这一轮的用户消息与兜底回复，刷新页面看得到。

为什么只传「已置位」的信号：真实断连发生在任意时刻，但取消只可能生效在
节点边界；用已置位信号等价于「断连发生在图开始前」，是这条路径的最坏情况。
"""

from __future__ import annotations

import sys
import threading
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
for extra in (PROJECT_ROOT / "src", PROJECT_ROOT / "scripts"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from agent_fixtures import (  # noqa: E402
    USER, answer, build_runtime, final, payload_of, router, scripted,
)

from tclkb.agent import events  # noqa: E402


class CancelChecks(unittest.TestCase):
    """断连后不推送事件，但投影完整。"""

    def test_cancelled_turn_skips_events_and_keeps_projection(self) -> None:
        decide = scripted([router("guide"), final("结论要点")])
        compose = scripted([answer("这段不应该被生成")])
        runtime = build_runtime(decide, compose)
        session_id = runtime.create_session(USER)["session_id"]

        cancel = threading.Event()
        cancel.set()
        items = list(runtime.iter_turn(session_id, "你好", USER, cancelled=cancel))

        self.assertEqual(decide.calls, 0, "取消后不应该再调用决策模型")
        self.assertEqual(compose.calls, 0, "取消后不应该再调用表达模型")
        self.assertFalse(payload_of(items, events.ANSWER_FINAL),
                         "断连后不应该再推送最终回答")
        self.assertFalse(payload_of(items, events.ANSWER_DELTA),
                         "断连后不应该再推送打字机片段")

        stored = runtime.get_session(session_id, USER)
        roles = [message["role"] for message in stored["messages"]]
        self.assertIn("user", roles)
        self.assertIn("assistant", roles, "投影必须照常写入，用户刷新后能看到结果")


if __name__ == "__main__":
    unittest.main(verbosity=2)
