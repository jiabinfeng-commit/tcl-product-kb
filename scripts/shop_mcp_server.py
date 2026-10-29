#!/usr/bin/env python3
"""MCP stdio 入口；工具实现在 src/tclkb/shop/toolkit.py。

跑法：
    PYTHONPATH=src python3 scripts/shop_mcp_server.py
客户端配置（Claude Desktop / Claude Code）示例：
    {"mcpServers": {"tcl-shop": {
        "command": "<python>",
        "args": ["scripts/shop_mcp_server.py"],
        "env": {"PYTHONPATH": "src"}
    }}}
"""

from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from tclkb.shop.mcp_server import main  # noqa: E402

if __name__ == "__main__":
    main()
