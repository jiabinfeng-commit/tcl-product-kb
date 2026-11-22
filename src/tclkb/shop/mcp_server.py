"""把导购工具暴露成 MCP Server（P3-B3）。

定位：**适配器，不是主链路**。
    · 工具实现只有一份，在 ``toolkit.py``；
    · HTTP 导购直接进程内调用，少一次序列化；
    · MCP 让 Claude Desktop / Claude Code 等客户端直接查这座知识库，
      展示的是互操作能力，不承担线上主路径。

传输：stdio（本地子进程），不监听端口、不写库、不暴露任意 SQL。
启动：
    PYTHONPATH=src python3 scripts/shop_mcp_server.py

四个工具的参数和返回结构与 ``toolkit`` 完全一致：这里的函数只负责把
MCP 入参整理成 dict，再交给 ``toolkit.run_tool``，不写任何业务逻辑，
避免出现「MCP 一套、HTTP 另一套」的漂移。
"""

from __future__ import annotations

import hmac
import json
import threading
import time
from typing import Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import ValidationError

from . import toolkit
from .toolkit import CategoryId, SlotIn


def _run(name: str, payload: dict) -> dict:
    """统一把入参问题翻成模型看得懂的 ToolError。

    MCPServer 会把未预期的异常吞成「Error executing tool xxx」，
    模型拿不到原因；预期内的校验失败要显式抛 ToolError。

    两类异常分别处理：
        · ValidationError → 拼出「字段路径: 原因」的清单，告诉模型哪里填错、怎么改；
        · KeyError        → 工具名不存在。
    其余异常不拦截，交给 MCP 框架按未知错误处理。
    """
    try:
        return toolkit.run_tool(name, payload)
    except ValidationError as exc:
        # loc 是字段路径元组，拼成 a.b.c 便于模型定位
        details = "; ".join(
            f"{'.'.join(str(part) for part in err['loc'])}: {err['msg']}"
            for err in exc.errors()
        )
        raise ToolError(f"参数不合法：{details}") from exc
    except KeyError as exc:
        raise ToolError(f"未知工具：{exc}") from exc

# MCP 服务声明：
#   instructions 会作为整体说明发给客户端，强调「演示数据」和
#   「暂未收录不代表不支持」，避免模型自行补值。
server = MCPServer(
    name="tcl-shop",
    title="TCL 商城知识库",
    version="0.1.0",
    instructions=(
        "TCL 家电商城演示库的只读工具。价格与库存是演示数据（is_mock=true），"
        "参数来自产品说明书并带页码；查不到时会返回「暂未收录」，不要自行补值。"
    ),
)


@server.tool(
    name="search_products",
    description=(
        "按品类、预算、库存、尺寸/容量/匹数/公斤、能效筛选在售商品。"
        "返回候选及参数出处；没有候选时附带放宽建议。"
    ),
)
def search_products(
    category_id: CategoryId,
    budget_min: float | None = None,
    budget_max: float | None = None,
    in_stock: bool = False,
    slots: list[SlotIn] | None = None,
    energy_level: Literal["一级", "二级", "三级"] | None = None,
    limit: int = 3,
) -> dict:
    """结构化筛选工具：把 MCP 入参收拢成 toolkit 的 payload 再执行。

    可选参数只在有值时才放进 payload，保持与 HTTP/MCP 两端的语义一致；
    slots 是 SlotIn 模型，需要 model_dump() 转成普通 dict。
    """
    payload: dict = {
        "category_id": category_id,
        "in_stock": in_stock,
        "limit": limit,
    }
    if budget_min is not None:
        payload["budget_min"] = budget_min
    if budget_max is not None:
        payload["budget_max"] = budget_max
    if slots:
        payload["slots"] = [slot.model_dump() for slot in slots]
    if energy_level:
        payload["energy_level"] = energy_level
    return _run("search_products", payload)


@server.tool(
    name="get_product",
    description="读取单个商品的演示价、库存、促销与全部参数（含文档页码和链接）。",
)
def get_product(product_id: int) -> dict:
    """单商品详情：价格/库存/促销 + 全部参数及出处；不存在返回 found=False。"""
    return _run("get_product", {"product_id": product_id})


@server.tool(
    name="compare_products",
    description=(
        "同品类 2–4 个型号逐项对比。差异项和「暂未收录」都会显式标注，并保留出处。"
    ),
)
def compare_products(product_ids: list[int]) -> dict:
    """同品类 2–4 个型号逐项对比；跨品类或商品不存在时结构化拒绝。"""
    return _run("compare_products", {"product_ids": product_ids})


@server.tool(
    name="search_docs",
    description="在产品说明书里检索故障、操作、保养等原文，返回片段、文档名、页码与链接。",
)
def search_docs(query: str, category_id: str = "", top_k: int = 3) -> dict:
    """说明书原文检索：返回片段 + 文档名 + 页码 + 链接，不做生成式改写。"""
    return _run("search_docs", {
        "query": query,
        "category_id": category_id,
        "top_k": top_k,
    })


# ------------------------------------------------------------
# HTTP 传输：给远程客户端用，需要鉴权与限流
# ------------------------------------------------------------

class _Guard:
    """包在 MCP ASGI 应用外层的最小网关：Bearer 鉴权 + 每 IP 滑动窗口限流。

    为什么不用 Starlette 中间件：``streamable_http_app()`` 返回的 app 已经
    组装好路由与 lifespan，直接包一层 ASGI 调用最不容易受框架小版本影响。
    非 HTTP 作用域（lifespan、websocket）原样透传，不参与鉴权。
    """

    def __init__(self, app, *, token: str, per_minute: int):
        self.app = app
        self.token = token
        self.per_minute = per_minute
        self._hits: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = {key.decode("latin-1").lower(): value.decode("latin-1")
                   for key, value in scope.get("headers") or []}
        if self.token:
            supplied = headers.get("authorization", "")
            expected = f"Bearer {self.token}"
            # 常数时间比较；长度不同时 compare_digest 直接返回 False。
            if not hmac.compare_digest(supplied, expected):
                await self._reject(send, 401, "unauthorized")
                return

        if self.per_minute > 0:
            client = scope.get("client") or ("unknown", 0)
            key = str(client[0])
            now = time.monotonic()
            with self._lock:
                window = [stamp for stamp in self._hits.get(key, [])
                          if now - stamp < 60.0]
                limited = len(window) >= self.per_minute
                if not limited:
                    window.append(now)
                self._hits[key] = window
            if limited:
                await self._reject(send, 429, "rate_limited")
                return

        await self.app(scope, receive, send)

    @staticmethod
    async def _reject(send, status: int, code: str) -> None:
        """返回一行 JSON 错误；不经过 MCP 协议，客户端能直接看到状态码。"""
        body = json.dumps({"error": code}).encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode())],
        })
        await send({"type": "http.response.body", "body": body})


def build_http_app(*, host: str = "127.0.0.1", path: str = "/mcp",
                   per_minute: int = 60, token: str | None = None):
    """构造带鉴权与限流的 streamable-http ASGI 应用。

    token 为空时只应在 loopback 上监听；``main()`` 会拒绝「非 loopback 且无
    token」的组合，避免把只读商品库裸奔在公网上。
    """
    app = server.streamable_http_app(streamable_http_path=path, host=host)
    return _Guard(app, token=token or "", per_minute=per_minute)


def main(argv: list[str] | None = None) -> None:
    """启动 MCP 服务。

    默认 stdio（由客户端拉起子进程）；``--http`` 切到 streamable-http，
    供远程/容器场景使用。HTTP 模式的安全要求：
        · 设置 ``TCLKB_MCP_TOKEN`` 后，所有请求必须带
          ``Authorization: Bearer <token>``；
        · 绑定非 loopback 地址时必须设置 token，否则拒绝启动；
        · 默认每 IP 每分钟 60 次，``--rate-limit 0`` 关闭。
    """
    import argparse
    import os

    parser = argparse.ArgumentParser(description="TCL 商城知识库 MCP 服务")
    parser.add_argument("--http", action="store_true", help="使用 streamable-http 传输")
    parser.add_argument("--host", default="127.0.0.1", help="HTTP 监听地址")
    parser.add_argument("--port", type=int, default=8765, help="HTTP 监听端口")
    parser.add_argument("--path", default="/mcp", help="HTTP 路径")
    parser.add_argument("--rate-limit", type=int, default=60,
                        help="每 IP 每分钟请求数；0 表示关闭")
    args = parser.parse_args(argv)

    if not args.http:
        server.run(transport="stdio")
        return

    token = (os.getenv("TCLKB_MCP_TOKEN") or "").strip()
    loopback = args.host in {"127.0.0.1", "localhost", "::1"}
    if not loopback and not token:
        raise SystemExit("绑定非 loopback 地址时必须设置 TCLKB_MCP_TOKEN，"
                         "否则任何人都能读取整座商品库")

    import uvicorn

    app = build_http_app(host=args.host, path=args.path,
                         per_minute=args.rate_limit, token=token)
    print(f"[mcp] streamable-http 监听 http://{args.host}:{args.port}{args.path}"
          f"（鉴权={'开' if token else '关'}，限流={args.rate_limit}/分钟）")
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
