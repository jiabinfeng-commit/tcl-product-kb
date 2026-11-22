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
import tempfile
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, File, Form, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

PROJECT_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

STATIC = PROJECT_ROOT / "src" / "tclkb" / "serve" / "static"
SHOP_DIST = PROJECT_ROOT / "frontend" / "dist"


class AskIn(BaseModel):
    question: str = Field(..., min_length=1, max_length=500)
    top_k: int = Field(5, ge=1, le=10)


def create_app() -> FastAPI:
    app = FastAPI(title="TCL 产品知识平台", version="0.5.0")
    from .uploads import get_manager, MAX_FILE_BYTES, EXTENSIONS, clean_filename
    from .embedding import router as embedding_router, get_model_store
    from .shop_api import router as shop_router
    from .shop_store_api import router as shop_store_router
    from .agent_api import router as agent_router
    app.include_router(embedding_router)
    app.include_router(shop_router)
    app.include_router(shop_store_router)
    app.include_router(agent_router)

    class BodyTooLarge(Exception):
        pass

    class UploadBodyLimit:
        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            if scope["type"] != "http" or scope.get("path") != "/api/uploads" or scope.get("method") != "POST":
                return await self.app(scope, receive, send)
            limit = MAX_FILE_BYTES + 1024 * 1024
            headers = dict(scope.get("headers", []))
            try:
                declared = int(headers.get(b"content-length", b"0"))
            except ValueError:
                return await JSONResponse({"detail": "上传请求长度无效"}, 400)(scope, receive, send)
            if declared > limit:
                return await JSONResponse({"detail": "单份文档限 25 MB，请拆分后上传"}, 413)(scope, receive, send)
            received = 0

            async def limited_receive():
                nonlocal received
                message = await receive()
                received += len(message.get("body", b""))
                if received > limit:
                    raise BodyTooLarge()
                return message

            try:
                return await self.app(scope, limited_receive, send)
            except BodyTooLarge:
                return await JSONResponse({"detail": "单份文档限 25 MB，请拆分后上传"}, 413)(scope, receive, send)

    app.add_middleware(UploadBodyLimit)

    @app.on_event("startup")
    def _warm() -> None:
        """启动时预热：校验场景配置、写演示身份、加载索引。

        场景配置校验失败必须**拒绝启动**（docs/23 §4.2）：错误的出处或
        不存在的参数 key 如果被放过去，场景会看起来生效、实际没筛任何东西。
        索引/身份失败只告警，不阻塞服务。
        """
        from ..shop import crm, identity, scenarios
        scenarios.load_all(strict=True)
        try:
            identity.ensure_demo_profiles()
            # 演示设备依赖档案 id，必须在档案之后写入。
            crm.ensure_devices()
            # P9 账户层：让演示身份同时能登录商城（表未迁移时只告警）。
            from ..shop import accounts, demo_orders
            accounts.ensure_demo_users()
            # 演示订单：按设备档案补历史订单，否则助手的「我的订单」对演示身份
            # 永远答「查不到」。必须放在账户之后——它要读账户的默认收货地址。
            demo_orders.ensure_orders()
        except Exception as e:  # noqa: BLE001
            print(f"[warn] 演示身份/设备/订单写入失败：{e}")
        from .pipeline import get_pipeline
        try:
            get_pipeline()
        except Exception as e:  # noqa: BLE001
            print(f"[warn] 预热失败：{e}")
        get_manager().start()
        # 会话收口：启动时清一次过期会话，再挂每日 03:00 的轻量调度。
        # 清理失败只告警，不能阻塞服务启动。
        from ..shop.cleanup import cleanup_checkpoints, cleanup_sessions, start_scheduler
        try:
            cleanup_sessions()
        except Exception as e:  # noqa: BLE001
            print(f"[warn] 会话清理失败：{e}")
        # 会话删完后检查点才可能出现孤儿，顺序与调度线程保持一致。
        try:
            cleanup_checkpoints()
        except Exception as e:  # noqa: BLE001
            print(f"[warn] 检查点清理失败：{e}")
        start_scheduler()
        # P5 订单同样惰性清理：启动时先处理服务停机期间到期的订单。
        # 迁移尚未执行时这里会报列不存在，只告警不阻塞启动。
        from ..shop import order_write
        try:
            order_write.expire_orders()
        except Exception as e:  # noqa: BLE001
            print(f"[warn] 超时订单清理失败（是否已跑 migrate_p5.py？）：{e}")

    @app.on_event("shutdown")
    def _stop_imports() -> None:
        from ..shop.cleanup import stop_scheduler
        stop_scheduler()
        get_manager().stop()
        get_model_store().stop()

    @app.get("/api/health")
    def health() -> dict:
        from .pipeline import get_pipeline
        out: dict = {"ok": True, "index_loaded": False, "db_ok": False}
        try:
            p = get_pipeline()
            if p.get("upload_index_error"):
                out["upload_index_error"] = p["upload_index_error"]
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
        out["ok"] = out["index_loaded"] and out["db_ok"] and not out.get("upload_index_error")
        return out

    @app.get("/api/stats")
    def stats() -> dict:
        from . import catalog
        from .pipeline import get_pipeline
        p = get_pipeline()
        return {**(p["index"].stats() if p["index"] else {}), **catalog.stats(p["index"])}

    @app.get("/api/catalog")
    def catalog_api(category: str = Query("", max_length=60),
                    q: str = Query("", max_length=200),
                    limit: int = Query(12, ge=1, le=100),
                    offset: int = Query(0, ge=0, le=1000000)) -> dict:
        from . import catalog
        from .pipeline import get_pipeline
        return catalog.catalog(get_pipeline()["index"], category, q, limit, offset)

    @app.get("/api/products/{product_id}")
    def product_api(product_id: int) -> dict:
        from . import catalog
        from .pipeline import get_pipeline
        found = catalog.product(get_pipeline()["index"], product_id)
        if found is None:
            raise HTTPException(404, "未找到这个型号")
        return found

    @app.get("/api/documents")
    def documents_api(category: str = Query("", max_length=60),
                      q: str = Query("", max_length=200),
                      limit: int = Query(12, ge=1, le=100),
                      offset: int = Query(0, ge=0, le=1000000)) -> dict:
        from . import catalog
        from .pipeline import get_pipeline
        return catalog.documents(get_pipeline()["index"], category, q, limit, offset)

    @app.post("/api/uploads", status_code=202)
    async def upload_document(file: UploadFile = File(...), category: str = Form("")) -> dict:
        filename = clean_filename(file.filename or "")
        if Path(filename).suffix.lower() not in EXTENSIONS:
            await file.close()
            raise HTTPException(400, "请选择 PDF、DOCX、TXT、MD、HTML 或 CSV 文档")
        manager = get_manager()
        temp_path = None
        try:
            size = 0
            with tempfile.NamedTemporaryFile(dir=manager.originals, suffix=".incoming", delete=False) as stream:
                temp_path = Path(stream.name)
                while block := await file.read(1024 * 1024):
                    size += len(block)
                    if size > MAX_FILE_BYTES:
                        raise HTTPException(413, "单份文档限 25 MB，请拆分后上传")
                    stream.write(block)
            job, duplicate = manager.enqueue(temp_path, filename, category)
            return {"job": job, "duplicate": duplicate}
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        finally:
            await file.close()
            if temp_path:
                temp_path.unlink(missing_ok=True)

    @app.get("/api/uploads")
    def upload_jobs() -> dict:
        return {"jobs": get_manager().list()}

    @app.get("/api/uploads/{job_id}")
    def upload_job(job_id: str) -> dict:
        job = get_manager().get(job_id)
        if job is None:
            raise HTTPException(404, "未找到这次导入记录")
        return {"job": job}

    @app.post("/api/uploads/{job_id}/retry")
    def retry_upload(job_id: str) -> dict:
        try:
            return {"job": get_manager().retry(job_id)}
        except KeyError as exc:
            raise HTTPException(404, "未找到这次导入记录") from exc

    @app.post("/api/ask")
    def ask_api(body: AskIn) -> dict:
        """知识库问答入口（参数查询 / 对比 / 文档问答）。

        已废弃：对话入口已统一到 ``/api/shop/agent``。本接口只作旧前端页面、
        回归脚本与排查演示兼容保留；执行器（SQL / 检索）仍是 Agent 与
        商城共用的零件，不要在这里新增编排逻辑。
        """
        from .legacy import require_legacy

        require_legacy()
        from .pipeline import ask
        t0 = time.time()
        try:
            a = ask(body.question, top_k=body.top_k)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(500, f"处理失败：{type(e).__name__}: {e}") from e
        d = a.to_dict()
        from .catalog import source_links, safe_web_url
        from .pipeline import get_pipeline
        try:
            # SQL answers already carry registered document IDs. Resolving
            # their source links needs the catalog, not embedding state.
            index = None if a.intent in {"param_query", "compare"} else get_pipeline()["index"]
            source_links(index, d["sources"])
        except Exception:  # 出处预览故障不应丢掉已经完成的问答。
            for source in d["sources"]:
                source["open_url"] = safe_web_url(source.get("source_url"))
        d["elapsed_ms"] = int((time.time() - t0) * 1000)
        return d

    @app.get("/api/documents/{document_id}/file")
    def document_file(document_id: str) -> FileResponse:
        """按登记的数据库/索引 ID 打开 PDF，拒绝任意路径。"""
        from .catalog import document_file_info
        from .pipeline import get_pipeline
        info = document_file_info(get_pipeline()["index"], document_id)
        if info is None:
            raise HTTPException(404, "未找到这份原文")
        path, filename = info
        media = "application/pdf" if path.suffix.lower() == ".pdf" else "application/octet-stream"
        return FileResponse(path, media_type=media,
                            content_disposition_type="inline" if media == "application/pdf" else "attachment",
                            filename=filename)

    # ---- 电商前端（Vue 构建产物，SPA 深链接回落到 index.html） ----
    if SHOP_DIST.exists():
        dist_root = SHOP_DIST.resolve()

        @app.get("/shop")
        @app.get("/shop/{path:path}")
        def shop_page(path: str = "") -> FileResponse:
            target = (dist_root / path).resolve()
            if path and target.is_file() and target.is_relative_to(dist_root):
                return FileResponse(str(target))
            return FileResponse(str(dist_root / "index.html"))

    # ---- 前端页面 ----
    if STATIC.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")

        @app.get("/")
        def index() -> FileResponse:
            return FileResponse(str(STATIC / "index.html"))

    return app


app = create_app()
