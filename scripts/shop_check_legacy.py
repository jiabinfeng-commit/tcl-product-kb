#!/usr/bin/env python3
"""兼容层开关回归：生产关闭后旧接口必须 410，商品与 Agent 接口不受影响。

跑法：
    PYTHONPATH=src python3 scripts/shop_check_legacy.py

为什么单开一个脚本：这个开关只在容器部署里为 false，本地开发一直是 true，
最容易在重构中被悄悄改坏。用子进程级别的环境变量验证，不依赖 settings.yaml
的当前值。
"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

# 必须在 create_app / load_settings 之前设置；loader 有 lru_cache。
os.environ["TCLKB_LEGACY_API"] = "false"


class LegacySwitchChecks(unittest.TestCase):
    """旧接口返回 410，核心接口保持可用。"""

    @classmethod
    def setUpClass(cls) -> None:
        from fastapi.testclient import TestClient

        from tclkb.serve.app import create_app

        # 不进入 with：不触发 startup（索引加载），只验证路由与依赖。
        cls.client = TestClient(create_app())

    def test_legacy_endpoints_gone(self) -> None:
        """旧编排接口统一 410，而不是 404 或 500。"""
        cases = [
            ("post", "/api/shop/guide", {"query": "4000 以内的 55 寸电视"}),
            ("post", "/api/shop/knowledge", {"query": "E3 报错"}),
            ("post", "/api/shop/sessions", None),
            ("get", "/api/shop/route", None),
            ("post", "/api/shop/aftersales/sessions", None),
            ("post", "/api/ask", {"question": "55T7E 屏幕尺寸"}),
        ]
        for method, path, body in cases:
            with self.subTest(path=path):
                kwargs = ({"params": {"q": "冰箱不制冷"}} if method == "get"
                          else {"json": body})
                response = getattr(self.client, method)(path, **kwargs)
                self.assertEqual(response.status_code, 410, response.text)
                self.assertIn("已下线", response.json()["detail"])

    def test_core_endpoints_available(self) -> None:
        """商品列表与 Agent 会话创建不走兼容层，必须正常。"""
        self.assertEqual(self.client.get("/api/shop/categories").status_code, 200)
        created = self.client.post("/api/shop/agent/sessions")
        self.assertEqual(created.status_code, 201, created.text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
