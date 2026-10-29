#!/usr/bin/env python3
"""本地开发启动器：PyCharm 直接 Debug 这个文件即可。

用法：
    python scripts/dev_server.py                  # 127.0.0.1:8000，不开自动重载
    python scripts/dev_server.py --port 8010      # 换端口（记得同步 vite 代理）
    python scripts/dev_server.py --reload         # 改代码自动重启；调试时不要开

为什么单独写这个文件：
    · 自动把 src/ 放进 sys.path，不用每次配 PYTHONPATH；
    · 端口、host 用参数改，不把环境写死在命令里；
    · 调试时 uvicorn 只是宿主，断点直接落在 tclkb 的业务代码里；
    · --reload 会起子进程，PyCharm 断点可能绑不上，所以默认关闭。

前端开发请另开终端：cd frontend && npm run dev（5173，/api 代理到 8000）。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC = PROJECT_ROOT / "src"


def main() -> None:
    parser = argparse.ArgumentParser(description="TCL 产品知识平台开发服务器")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--reload", action="store_true",
                        help="代码变更自动重启（调试断点可能失效）")
    parser.add_argument("--log-level", default="info")
    args = parser.parse_args()

    if str(SRC) not in sys.path:
        sys.path.insert(0, str(SRC))

    import uvicorn

    print(f"backend: http://{args.host}:{args.port}  "
          f"(docs: /docs, shop: /shop/)", flush=True)
    uvicorn.run(
        "tclkb.serve.app:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
        app_dir=str(SRC),                # reload 子进程也能 import tclkb
        reload_dirs=[str(SRC)] if args.reload else None,
        log_level=args.log_level,
    )


if __name__ == "__main__":
    #  cd /Users/fengjiabin/PycharmProjects/tcl-product-kb/frontend
    #  npm run dev
    main()
