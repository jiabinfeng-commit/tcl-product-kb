#!/usr/bin/env python3
"""M3 演示：用 langchain-mcp-adapters 当 MCP 客户端，把同一套工具接进 Agent。

要证明的一件事：**同一个工具契约，两种接入方式**。
主链路（tclkb.agent.tools）是进程内直接调 toolkit.run_tool；
这里走 MCP stdio 协议，再由适配器转成 LangChain 工具——两条路的返回必须一致。

这个脚本不改变主链路：它只在需要时跑一遍，用来验收「工具契约没有分叉」。
真接进图里的话，每个工具都会多一次进程间往返（实测 ~40ms/次），
对 6 步预算的会话是可感知的延迟，所以默认不挂。

⚠️ 解释器说明（重要）：
    本项目锁定 ``mcp==2.3.0``（2.x 把 FastMCP 改名 MCPServer），
    而 ``langchain-mcp-adapters 0.3.2`` 要求 ``mcp<2.0.0``，**同一环境装不下**。
    所以本脚本分两个进程跑：
      · 客户端（本进程）：需要适配器 → 用 ``scripts/run_agent_mcp_demo.sh``
        建的隔离 venv（``.venv-mcp-demo``）；
      · MCP server 子进程：需要 mcp 2.x + 项目全部依赖 → 用项目解释器
        （``PROJECT_PYTHON``，探测得到，可用环境变量覆盖）。
    进程内的对照结果同样交给项目解释器在子进程里算，避免把项目依赖塞进演示环境。

跑法：
    bash scripts/run_agent_mcp_demo.sh
    # 或已有适配器环境时：
    PYTHONPATH=src python3 scripts/agent_mcp_demo.py
退出码：0 通过 / 1 失败 / 2 跳过（客户端解释器缺适配器，原因会打印出来）。
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

# 顶层导入一定会失败时给出可执行的跳过说明，而不是抛一大段 traceback。
try:
    from langchain_mcp_adapters.client import MultiServerMCPClient
except Exception as exc:  # noqa: BLE001 - 任何导入失败都按「环境不具备」处理
    print(f"⊘ 跳过 MCP 演示：当前解释器装不了 langchain-mcp-adapters（{exc}）")
    print(f"  解释器：{sys.executable}")
    print("  原因：项目锁定 mcp==2.3.0，而适配器 0.3.2 要求 mcp<2.0.0，同一环境不可共存。")
    print("  跑法：bash scripts/run_agent_mcp_demo.sh（自动建隔离 venv）")
    raise SystemExit(2)

# MCP server 入口；它自己会把 src 加进 sys.path，这里仍显式传 PYTHONPATH，
# 免得在别的目录启动时找不到包。
SERVER_SCRIPT = PROJECT_ROOT / "scripts" / "shop_mcp_server.py"
# 只读工具的期望清单（写操作不在 MCP server 里，避免暴露给外部客户端）。
EXPECTED_TOOLS = {"search_products", "get_product", "compare_products", "search_docs"}
# 探测项目解释器时的候选顺序：环境变量优先，其次是常见位置。
PROJECT_PYTHON_CANDIDATES = (
    os.environ.get("TCLKB_PYTHON"),
    "/Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3",
    shutil.which("python3"),
    sys.executable,
)


def project_python() -> str:
    """找出「装了 mcp 2.x + 项目依赖」的解释器，用来跑 MCP server 与进程内对照。

    为什么要探测而不是写死 ``sys.executable``：本脚本经常跑在隔离 venv 里，
    那里的 python 只有适配器和 mcp 1.x，启动 server 会直接 ImportError。
    探测方式是真的去 import 一次 server 需要的两个包，比看版本号可靠。
    """
    probe = "import mcp.server.mcpserver, tclkb.shop.toolkit"
    env = {**os.environ, "PYTHONPATH": str(PROJECT_ROOT / "src")}
    tried: list[str] = []
    for candidate in PROJECT_PYTHON_CANDIDATES:
        if not candidate or candidate in tried:
            continue
        tried.append(candidate)
        done = subprocess.run([candidate, "-c", probe], capture_output=True, text=True, env=env)
        if done.returncode == 0:
            return candidate
    raise SystemExit(f"找不到可用的项目解释器（试过 {tried}），请设置 TCLKB_PYTHON")


# MCP server 用项目解释器启动；客户端（本进程）只负责协议往返。
PROJECT_PY = project_python()
SERVER_CONFIG = {
    "tcl-shop": {
        "command": PROJECT_PY,
        "args": [str(SERVER_SCRIPT)],
        "transport": "stdio",
        "env": {"PYTHONPATH": str(PROJECT_ROOT / "src")},
    },
}
# 在子进程里调进程内工具的代码：把结果 JSON 打到 stdout，失败信息打到 stderr。
LOCAL_RUNNER = (
    "import json, sys\n"
    "from tclkb.shop import toolkit\n"
    "payload = toolkit.run_tool(sys.argv[1], json.loads(sys.argv[2]))\n"
    "print(json.dumps(payload, ensure_ascii=False, default=str))\n"
)


def _as_dict(result) -> dict:
    """把适配器返回值统一成 dict。

    适配器对不同 server 可能返回 str、content block 列表或 dict；
    这里只处理我们自己的 server（返回一段 JSON 文本）。
    """
    if isinstance(result, dict):
        return result
    if isinstance(result, str):
        return json.loads(result)
    if isinstance(result, list) and result:
        first = result[0]
        text = getattr(first, "text", None) or (first.get("text") if isinstance(first, dict) else "")
        return json.loads(text)
    raise AssertionError(f"无法识别的 MCP 返回：{type(result)!r}")


def local_run_tool(name: str, args: dict) -> dict:
    """用项目解释器在子进程里跑进程内工具，作为对照基线。

    走子进程而不是直接 import toolkit：本进程的解释器没有项目依赖
    （psycopg / yaml / 向量库），硬 import 会把演示环境拖成一整套项目环境。
    """
    done = subprocess.run(
        [PROJECT_PY, "-c", LOCAL_RUNNER, name, json.dumps(args, ensure_ascii=False)],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(PROJECT_ROOT / "src")},
    )
    if done.returncode != 0:
        raise AssertionError(f"进程内工具 {name} 执行失败：{done.stderr.strip()[-800:]}")
    return json.loads(done.stdout.strip().splitlines()[-1])


def ids_of(payload: dict) -> list[int]:
    """取候选商品 id 列表，用来比对两条路的结果是否一致。"""
    data = payload.get("data") or payload
    items = data.get("products") or data.get("candidates") or []
    return sorted(int(item["product_id"]) for item in items)


async def main() -> int:
    """跑一遍：列工具 → 调 search_products → 与进程内结果比对。"""
    print(f"MCP server 解释器：{PROJECT_PY}")
    client = MultiServerMCPClient(SERVER_CONFIG)
    tools = await client.get_tools()
    names = {tool.name for tool in tools}
    print(f"MCP 工具清单：{sorted(names)}")

    failures: list[str] = []
    missing = EXPECTED_TOOLS - names
    if missing:
        failures.append(f"缺少工具：{sorted(missing)}")
    if not names:
        print("✘ MCP server 没返回任何工具，后面无法比对")
        return 1

    # 同一个参数，两条路各查一次。
    args = {"category_id": "tv", "budget_min": 3000, "budget_max": 4000, "limit": 5}
    search_tool = next(tool for tool in tools if tool.name == "search_products")
    mcp_result = _as_dict(await search_tool.ainvoke(args))
    local_result = local_run_tool("search_products", args)

    mcp_ids, local_ids = ids_of(mcp_result), ids_of(local_result)
    print(f"MCP 返回 {len(mcp_ids)} 个候选，进程内返回 {len(local_ids)} 个")
    if mcp_ids != local_ids:
        failures.append(f"候选不一致：MCP={mcp_ids} 进程内={local_ids}")

    # 顺便验证一个带出处的工具：get_product 的参数必须带文档页码。
    # 取法说明：载荷是 {"found", "sku", "product"}，参数挂在 product.parameters 下；
    # 字段名早期叫 params，两种都认，免得改契约后脚本悄悄空转。
    detail_tool = next(tool for tool in tools if tool.name == "get_product")
    detail_args = {"product_id": local_ids[0] if local_ids else 1}
    detail = _as_dict(await detail_tool.ainvoke(detail_args))
    detail_local = local_run_tool("get_product", detail_args)
    if detail != detail_local:
        failures.append("get_product 两条路返回不一致")
    detail_data = detail.get("data") or detail
    params = ((detail_data.get("product") or {}).get("parameters")
              or detail_data.get("parameters") or detail_data.get("params") or [])
    with_page = [item for item in params if item.get("page")]
    print(f"get_product：{len(params)} 条参数，其中 {len(with_page)} 条带页码")
    # 一条参数都没有说明契约或数据变了，检验会变成空转，必须当失败处理。
    if not params:
        failures.append("get_product 没返回任何参数，无法验证出处")
    elif not with_page:
        failures.append("get_product 的参数没有页码出处")

    if failures:
        print("✘ MCP 演示失败：")
        for item in failures:
            print(f"  - {item}")
        return 1
    print("✔ MCP 演示通过：同一契约，两种接入方式结果一致")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
