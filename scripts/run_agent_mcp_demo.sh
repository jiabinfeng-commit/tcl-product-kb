#!/usr/bin/env bash
# M3 验收入口：在隔离 venv 里跑 MCP 客户端演示。
#
# 为什么要单独一个 venv：
#   项目锁定 mcp==2.3.0（2.x 把 FastMCP 改名 MCPServer），
#   而 langchain-mcp-adapters 0.3.2 要求 mcp<2.0.0 —— 同一环境装不下。
#   所以客户端放 .venv-mcp-demo（mcp 1.x），server 子进程仍由
#   agent_mcp_demo.py 探测到的项目解释器启动（mcp 2.x）。
#   两边只通过 stdio 协议通信，依赖互不干扰。
#
# 退出码：0 通过 / 1 失败 / 2 跳过。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="$ROOT/.venv-mcp-demo"
REQ="$ROOT/requirements-mcp-client.txt"

# 首次运行自动建环境；之后直接复用，避免每次验收都装一遍包。
if [[ ! -x "$VENV/bin/python" ]]; then
  echo "== 创建隔离 venv：$VENV"
  python3 -m venv "$VENV"
  "$VENV/bin/pip" install -q --upgrade pip
fi
# 依赖变化靠 requirements 文件判断，这里每次都幂等安装一次（命中缓存很快）。
"$VENV/bin/pip" install -q -r "$REQ"

exec "$VENV/bin/python" "$ROOT/scripts/agent_mcp_demo.py" "$@"
