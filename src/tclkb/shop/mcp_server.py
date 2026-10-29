"""把导购工具暴露成 MCP Server（P3-B3）。

定位：**适配器，不是主链路**。
    · 工具实现只有一份，在 ``toolkit.py``；
    · HTTP 导购直接进程内调用，少一次序列化；
    · MCP 让 Claude Desktop / Claude Code 等客户端直接查这座知识库，
      展示的是互操作能力，不承担线上主路径。

传输：stdio（本地子进程），不监听端口、不写库、不暴露任意 SQL。
启动：
    PYTHONPATH=src python3 scripts/shop_mcp_server.py
"""

from __future__ import annotations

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
    """
    try:
        return toolkit.run_tool(name, payload)
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(part) for part in err['loc'])}: {err['msg']}"
            for err in exc.errors()
        )
        raise ToolError(f"参数不合法：{details}") from exc
    except KeyError as exc:
        raise ToolError(f"未知工具：{exc}") from exc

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
    return _run("get_product", {"product_id": product_id})


@server.tool(
    name="compare_products",
    description=(
        "同品类 2–4 个型号逐项对比。差异项和「暂未收录」都会显式标注，并保留出处。"
    ),
)
def compare_products(product_ids: list[int]) -> dict:
    return _run("compare_products", {"product_ids": product_ids})


@server.tool(
    name="search_docs",
    description="在产品说明书里检索故障、操作、保养等原文，返回片段、文档名、页码与链接。",
)
def search_docs(query: str, category_id: str = "", top_k: int = 3) -> dict:
    return _run("search_docs", {
        "query": query,
        "category_id": category_id,
        "top_k": top_k,
    })


def main() -> None:
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
