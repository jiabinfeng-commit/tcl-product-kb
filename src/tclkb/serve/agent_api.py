"""Agent HTTP 接口：建会话、读会话、发消息（SSE）。

挂载点 ``/api/shop/agent/*``，与旧的 ``/api/shop/guide``、``/api/shop/aftersales``
并存：M2 完成前旧接口保持可用，作为对照基线（docs/31 §15）。

三个接口：
    POST /sessions              新建会话
    GET  /sessions/{id}         读投影（刷新页面恢复对话）
    POST /sessions/{id}/messages 发消息，返回 text/event-stream

SSE 的两个细节：
    · 响应头带 ``X-Accel-Buffering: no``，防止反向代理攒包；
    · 每个事件之间由运行时控制节奏，这里不额外 sleep，避免拖慢首字。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ..agent import events as agent_events
from ..agent.runtime import GREETING, get_runtime
from .shop_api import current_user_id

router = APIRouter(prefix="/api/shop/agent", tags=["agent"])


class AgentMessageIn(BaseModel):
    """发消息入参。

    message  用户原话，1–500 字；空白由运行时再校验一次（与前端保持一致）。
    """

    message: str = Field(..., min_length=1, max_length=500)


def _runtime():
    """取运行时单例；构造失败转成 503，而不是 500 暴露堆栈。"""
    from ..agent.runtime import AgentRuntime

    try:
        runtime = get_runtime()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(503, f"智能客服暂不可用：{type(exc).__name__}") from exc
    if isinstance(runtime, AgentRuntime) and not runtime.config.enabled:
        raise HTTPException(503, "智能客服已关闭")
    return runtime


@router.post("/sessions", status_code=201)
def create_agent_session(user_id: str = Depends(current_user_id)) -> dict:
    """新建会话：返回 session_id、thread_id、欢迎语。

    欢迎语是固定模板，不含商品事实，所以不需要出处。
    """
    return _runtime().create_session(user_id)


@router.get("/sessions/{session_id}")
def read_agent_session(session_id: str,
                       user_id: str = Depends(current_user_id)) -> dict:
    """读取会话投影（消息 + 依据）；不属于当前身份一律 404，不泄露存在性。

    一并返回两个「刷新后才需要」的东西：
        greeting  欢迎语：刚建的会话后端还没有消息，前端用它补第一条气泡，
                  否则对话区会是一片空白；
        pending   待确认动作：图停在确认闸门时返回 ``{kind, summary, ask}``，
                  前端据此把「确认 / 取消」按钮重新画出来。没有就返回 null。
                  没有这个字段时，用户刷新后只能靠手打「确认」，看起来像卡住。
    """
    runtime = _runtime()
    found = runtime.get_session(session_id, user_id)
    if found is None:
        raise HTTPException(404, "未找到这个会话")
    return {**found, "greeting": GREETING, "pending": runtime.pending_action(session_id, user_id)}


@router.post("/sessions/{session_id}/messages")
async def send_agent_message(session_id: str, body: AgentMessageIn,
                             user_id: str = Depends(current_user_id),
                             x_cart_token: str | None = Header(None, alias="X-Cart-Token")
                             ) -> StreamingResponse:
    """推进一轮对话，以 SSE 返回。

    先返回一个 ``ping``：代理与浏览器都需要尽快看到第一个字节，
    否则会被判定为「连接没建立」而重试。

    ``X-Cart-Token`` 是浏览器现有的购物车令牌：加购动作必须写进同一辆车，
    否则用户会看到「助手说加好了，但购物车是空的」。
    """
    runtime = _runtime()
    # 先确认会话归属：不存在直接 404，不进入流式响应（否则前端拿到 200 + error 事件）
    if runtime.get_session(session_id, user_id) is None:
        raise HTTPException(404, "未找到这个会话")

    async def stream():
        """把运行时事件编码成 SSE 文本。"""
        counter = 0
        counter += 1
        yield agent_events.encode(agent_events.PING, {}, counter)
        async for event_name, payload in runtime.astream_turn(
                session_id, body.message, user_id, cart_token=x_cart_token or ""):
            counter += 1
            yield agent_events.encode(event_name, payload, counter)

    return StreamingResponse(stream(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",
    })
