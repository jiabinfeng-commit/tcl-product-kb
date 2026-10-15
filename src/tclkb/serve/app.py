"""
FastAPI 服务 —— 把 pipeline 暴露成 HTTP 接口 + 一个能用的页面。

跑法：
    /Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3 -m uvicorn tclkb.serve.app:app --host 127.0.0.1 --port 8000

    然后浏览器打开 http://127.0.0.1:8000

接口：
    POST /api/ask      {"question": "..."}  → 答案 + 出处
    GET  /api/health   服务状态
    GET  /api/stats    索引/库内统计

设计取舍
------
  · 用 FastAPI 而不是 Flask：异步 + 自动 OpenAPI 文档（/docs）
  · 索引在启动时懒加载一次（10.8MB，不能每次请求都读）
  · LLM 调用设超时：模型服务挂了不能让前端一直转圈
  · 所有异常都转成结构化错误，不把 traceback 抛给用户
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

PROJECT_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

STATIC = PROJECT_ROOT / "src" / "tclkb" / "serve" / "static"


class AskIn(BaseModel):
    question: str = Field(..., min_length=1, max_length=500)
    top_k: int = Field(5, ge=1, le=10)


def create_app() -> FastAPI:
    app = FastAPI(title="TCL 产品知识平台", version="0.4.0")

    @app.on_event("startup")
    def _warm() -> None:
        """启动时预热：加载索引 + 测 DB 连通。失败不阻塞启动（/api/health 会报）。"""
        from .pipeline import get_pipeline
        try:
            get_pipeline()
        except Exception as e:  # noqa: BLE001
            print(f"[warn] 预热失败：{e}")

    @app.get("/api/health")
    def health() -> dict:
        from .pipeline import get_pipeline
        out: dict = {"ok": True, "index_loaded": False, "db_ok": False}
        try:
            p = get_pipeline()
            out["index_loaded"] = p["index"] is not None
            if p["index"]:
                out["chunks"] = len(p["index"].chunks)
        except Exception as e:  # noqa: BLE001
            out["ok"] = False
            out["error"] = str(e)
        try:
            from ..storage import pg
            h = pg.health()
            out["db_ok"] = True
            out["products"] = h["row_counts"].get("products", 0)
            out["product_parameters"] = h["row_counts"].get("product_parameters", 0)
        except Exception as e:  # noqa: BLE001
            out["db_error"] = str(e)
        return out

    @app.get("/api/stats")
    def stats() -> dict:
        from .pipeline import get_pipeline
        p = get_pipeline()
        if p["index"] is None:
            raise HTTPException(503, "索引未加载")
        return p["index"].stats()

    @app.post("/api/ask")
    def ask_api(body: AskIn) -> dict:
        from .pipeline import ask
        t0 = time.time()
        try:
            a = ask(body.question, top_k=body.top_k)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(500, f"处理失败：{type(e).__name__}: {e}") from e
        d = a.to_dict()
        d["elapsed_ms"] = int((time.time() - t0) * 1000)
        return d

    # ---- 前端页面 ----
    if STATIC.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")

        @app.get("/")
        def index() -> FileResponse:
            return FileResponse(str(STATIC / "index.html"))

    return app


app = create_app()
