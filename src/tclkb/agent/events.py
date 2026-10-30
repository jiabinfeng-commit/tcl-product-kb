"""SSE 事件协议（docs/31 §10）。

前端时间线只认这九种事件，事件名与载荷字段都是契约，改动要同步
``frontend/src/components/AgentWidget.vue``。

为什么 answer.delta 是「假流式」：
    verify 要求「校验失败的那一版不发给用户」，所以正文必须先生成完、
    过校验，再按小段推给前端制造打字感。真正的 token 流会被这一条否决
    （docs/31 §10 两条约束）。这里的 chunk 只影响观感，不影响正确性。
"""

from __future__ import annotations

import json

# 事件名常量：写错一个字母前端就静默丢事件，集中定义减少拼写错误。
TURN_START = "turn.start"
PHASE = "phase"
TOOL_CALL = "tool.call"
TOOL_RESULT = "tool.result"
ANSWER_DELTA = "answer.delta"
ANSWER_FINAL = "answer.final"
TURN_END = "turn.end"
ERROR = "error"
PING = "ping"
# M2：写操作需要用户确认时发这条，前端渲染「确认 / 取消」两个按钮。
CONFIRM_REQUEST = "confirm.request"


def encode(event: str, payload: dict, event_id: int | None = None) -> str:
    """把一条事件编码成 SSE 文本（``id:`` / ``event:`` / ``data:`` + 空行）。

    ensure_ascii=False：中文直接传，少一次前端转义；SSE 规范允许 UTF-8。
    data 里换行会被 JSON 转义，不会破坏帧边界。
    """
    lines = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event}")
    lines.append(f"data: {json.dumps(payload, ensure_ascii=False, default=str)}")
    return "\n".join(lines) + "\n\n"


def chunk_text(text: str, size: int = 18) -> list[str]:
    """把正文切成小段用于 answer.delta。

    按固定长度切而不是按句切：中文句子长度差很多，按句会出现「一整段
    一次性砸出来」，失去打字感；按长度切观感更均匀。
    """
    text = text or ""
    return [text[index:index + size] for index in range(0, len(text), size)] or [""]
