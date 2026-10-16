"""Durable document imports. One writer, resumable stages, immutable originals."""
from __future__ import annotations

import hashlib
import fcntl
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
MAX_FILE_BYTES = 25 * 1024 * 1024
EXTENSIONS = {".pdf", ".docx", ".txt", ".md", ".html", ".csv"}
LABELS = {"queued": "等待整理", "validating": "检查文档", "parsing": "读取原文",
          "extracting": "核对产品信息", "embedding": "整理检索内容", "indexing": "更新知识库",
          "completed": "已加入知识库", "failed": "导入未完成"}


def _extraction_fingerprint(root: Path) -> str:
    """Invalidate parsed candidates when any parsing/association rule changes.

    A hash of this upload entry point alone misses fixes in table geometry,
    normalization and document parsers, allowing stale wrong values on retry.
    """
    files = set()
    for directory in ("ingest", "extract", "normalize"):
        files.update((root / "src/tclkb" / directory).rglob("*.py"))
    files.update(root / relative for relative in (
        "src/tclkb/config/schemas.py", "src/tclkb/serve/llm.py",
        "src/tclkb/retrieve/chunker.py"))
    digest = hashlib.sha256(b"upload-extraction-v3\0")
    for path in sorted(files):
        digest.update(str(path.relative_to(root)).encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def clean_filename(value: str) -> str:
    return re.sub(r"[\x00-\x1f\x7f]", "", value.replace("\\", "/").split("/")[-1])[:180]


class UploadManager:
    def __init__(self, data_dir: Path = ROOT / "data", autostart: bool = False):
        self.data_dir = Path(data_dir)
        self.originals = self.data_dir / "raw/uploads"
        self.originals.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "index/uploads/jobs.sqlite"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._pool = None
        self._futures = {}
        with self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,checksum TEXT UNIQUE NOT NULL,filename TEXT NOT NULL,
                category TEXT NOT NULL,source_path TEXT NOT NULL,status TEXT NOT NULL,
                stage TEXT NOT NULL,progress INTEGER NOT NULL DEFAULT 0,error TEXT,
                warnings TEXT NOT NULL DEFAULT '[]',result TEXT NOT NULL DEFAULT '{}',
                document_id INTEGER,created_at REAL NOT NULL,updated_at REAL NOT NULL)""")
        if autostart:
            self.start()

    @contextmanager
    def _db(self):
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    @staticmethod
    def _public(row) -> dict:
        job = {key: row[key] for key in ("id", "filename", "status", "stage", "progress",
               "error", "document_id", "created_at", "updated_at")}
        job["stage_label"] = LABELS.get(job["stage"], "整理文档")
        job["warnings"] = json.loads(row["warnings"])
        job["result"] = json.loads(row["result"])
        return job

    def _row(self, job_id: str):
        with self._db() as db:
            return db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()

    def get(self, job_id: str) -> dict | None:
        row = self._row(job_id)
        return self._public(row) if row else None

    def list(self) -> list[dict]:
        with self._db() as db:
            return [self._public(row) for row in db.execute(
                "SELECT * FROM jobs ORDER BY created_at DESC LIMIT 100")]

    def _update(self, job_id: str, stage: str, progress: int, **values):
        values.update(stage=stage, progress=progress, updated_at=time.time())
        for key in ("warnings", "result"):
            if key in values:
                values[key] = json.dumps(values[key], ensure_ascii=False)
        allowed = {"stage", "progress", "updated_at", "status", "error", "warnings", "result", "document_id"}
        if not set(values) <= allowed:
            raise ValueError("无效的任务更新")
        with self._db() as db:
            db.execute("UPDATE jobs SET " + ",".join(f"{key}=?" for key in values) + " WHERE id=?",
                       [*values.values(), job_id])

    def enqueue(self, temp: Path, filename: str, category: str = "") -> tuple[dict, bool]:
        filename = clean_filename(filename)
        suffix = Path(filename).suffix.lower()
        if suffix not in EXTENSIONS:
            raise ValueError("请选择 PDF、DOCX、TXT、MD、HTML 或 CSV 文档")
        if not temp.is_file() or not 0 < temp.stat().st_size <= MAX_FILE_BYTES:
            raise ValueError("文档为空或超过 25 MB，请拆分后上传")
        if category:
            from ..config.loader import get_registry
            if category not in {c.id for c in get_registry().all()}:
                raise ValueError("请选择已有产品品类，或使用自动识别")
        checksum = hashlib.sha256(temp.read_bytes()).hexdigest()
        with self._lock, self._db() as db:
            # Serialize the read-before-insert across separate server processes.
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute("SELECT * FROM jobs WHERE checksum=?", (checksum,)).fetchone()
            if prior:
                return self._public(prior), True
            target = self.originals / (checksum + suffix)
            if not target.exists():
                os.replace(temp, target)
            job_id, now = uuid.uuid4().hex, time.time()
            db.execute("""INSERT INTO jobs(id,checksum,filename,category,source_path,status,stage,
                       created_at,updated_at) VALUES(?,?,?,?,?,'queued','queued',?,?)""",
                       (job_id, checksum, filename, category, str(target), now, now))
            db.commit()
        self._schedule(job_id)
        return self.get(job_id), False

    def start(self):
        with self._lock:
            if self._pool is not None:
                return
            self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="document-import")
            with self._db() as db:
                # In-flight stages are idempotent; committed extraction and cloud
                # responses are reused instead of starting from zero after restart.
                db.execute("UPDATE jobs SET status='queued',stage='queued',error=NULL "
                           "WHERE status='processing'")
                pending = [row[0] for row in db.execute("SELECT id FROM jobs WHERE status='queued'")]
            for job_id in pending:
                self._schedule(job_id)

    def _schedule(self, job_id: str):
        with self._lock:
            if self._pool is None or job_id in self._futures:
                return
            future = self._pool.submit(self._run, job_id)
            self._futures[job_id] = future
            future.add_done_callback(lambda _: self._forget(job_id))

    def _forget(self, job_id):
        with self._lock:
            self._futures.pop(job_id, None)
            job = self.get(job_id)
            if job and job["status"] == "queued":
                self._schedule(job_id)

    def retry(self, job_id: str) -> dict:
        with self._lock:
            job = self.get(job_id)
            if not job:
                raise KeyError(job_id)
            if job["status"] == "failed":
                self._update(job_id, "queued", 0, status="queued", error=None)
                self._schedule(job_id)
            return self.get(job_id)

    def stop(self):
        with self._lock:
            if self._pool:
                self._pool.shutdown(wait=False, cancel_futures=True)
                self._pool = None

    def _canonical_source(self, path: Path, checksum: str, base) -> str | None:
        """Identical originals already in the baseline get no duplicate vectors."""
        if base is None:
            return None
        for value in {c.source_path for c in base.chunks if c.source_path}:
            candidate = (ROOT / value).resolve()
            if not candidate.is_relative_to((ROOT / "data/raw").resolve()):
                continue
            if (candidate.is_file() and candidate.stat().st_size == path.stat().st_size
                    and hashlib.sha256(candidate.read_bytes()).hexdigest() == checksum):
                return str(candidate.relative_to(ROOT))
        return None

    def _run(self, job_id: str):
        with (self.db_path.parent / "writer.lock").open("a") as lockfile:
            fcntl.flock(lockfile.fileno(), fcntl.LOCK_EX)
            try:
                self._run_locked(job_id)
            finally:
                fcntl.flock(lockfile.fileno(), fcntl.LOCK_UN)

    def _run_locked(self, job_id: str):
        row = self._row(job_id)
        if not row or row["status"] != "queued":
            return
        self._update(job_id, "validating", 3, status="processing", error=None)
        try:
            self._process(job_id, row)
        except Exception as exc:
            if isinstance(exc, ValueError):
                message = str(exc)[:600]
            elif isinstance(exc, FileNotFoundError):
                message = "原文未找到，请重新上传这份文档"
            else:
                message = "整理服务暂时未能完成处理，原文已保存，可稍后重试。"
            # Never return provider responses, credentials, tracebacks or local paths.
            print(f"[document-import] {job_id}: {type(exc).__name__}", flush=True)
            self._update(job_id, "failed", self.get(job_id)["progress"],
                         status="failed", error=message)

    def _process(self, job_id: str, row):
        from ..ingest.uploads import parse_upload, extract_upload, persist_upload
        from ..ingest.uif import ParsedDoc
        from ..extract.params import ParamRecord
        from ..retrieve.live import publish_text_document, _atomic_json
        from ..storage import pg
        from .pipeline import get_pipeline, refresh_live_index

        path = Path(row["source_path"]).resolve()
        if not path.is_relative_to(self.originals.resolve()):
            raise ValueError("原文存储位置无效，请重新上传")
        if hashlib.sha256(path.read_bytes()).hexdigest() != row["checksum"]:
            raise ValueError("原文内容校验失败，请重新上传")
        pipeline = get_pipeline()
        base = pipeline.get("base_index")
        if base is None:
            raise ValueError("原有资料索引尚未就绪，请恢复服务后重试导入")
        cache = self.data_dir / "parsed/uploads" / (job_id + ".json")
        extractor_sha = _extraction_fingerprint(ROOT)
        from ..config.loader import load_settings
        generator = load_settings().models.generator
        config_sha = hashlib.sha256((extractor_sha + generator.name + generator.base_url
            + "".join(p.read_text() for p in sorted((ROOT / "config/categories").glob("*.yaml"))))
            .encode()).hexdigest()
        saved = json.loads(cache.read_text()) if cache.exists() else None
        if saved and saved.get("config_sha") == config_sha:
            doc = ParsedDoc.from_dict(saved["document"])
            records = [ParamRecord(**record) for record in saved["records"]]
        else:
            self._update(job_id, "parsing", 12)
            doc = parse_upload(path, row["filename"], row["category"] or None)
            self._update(job_id, "extracting", 35)
            records = extract_upload(doc, path, row["category"] or None)
            _atomic_json(cache, {"config_sha": config_sha, "document": doc.to_dict(),
                                 "records": [asdict(record) for record in records]})
        canonical = self._canonical_source(path, row["checksum"], base)
        if canonical:
            doc.meta.setdefault("upload", {})["canonical_source_path"] = canonical
        self._update(job_id, "extracting", 55)
        result = persist_upload(doc, records, row["checksum"], row["filename"], job_id)
        chunks = result.pop("chunks")
        prior_result = json.loads(row["result"])
        summary = {key: value for key, value in result.items()
                   if key in {"products", "parameters", "conflicts"}}
        for key in ("products", "parameters"):
            summary[key] = max(prior_result.get(key, 0), summary.get(key, 0))
        if not summary.get("conflicts"):
            summary["conflicts"] = prior_result.get("conflicts", [])
        summary["chunks"] = len(chunks)
        warnings = list(dict.fromkeys(result.get("warnings", []) + (
            ["这份原文已在资料库中，复用已有检索内容，已核对可提取的参数。"] if canonical else [])))
        self._update(job_id, "embedding", 62, document_id=result["document_id"],
                     result=summary, warnings=warnings)
        if not canonical:
            publish_text_document(chunks, result["document_id"],
                                  store=self.data_dir / "index/uploads")
            self._update(job_id, "indexing", 94)
            refresh_live_index()
            warnings.append("原文已可按关键词检索；如需语义检索，可在检索设置中按预算准备，已缓存的内容会复用。")
            self._update(job_id, "indexing", 94, warnings=list(dict.fromkeys(warnings)))
        else:
            self._update(job_id, "indexing", 94)
        with pg.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE documents SET status='indexed',updated_at=now() WHERE id=%s",
                        (result["document_id"],))
        self._update(job_id, "completed", 100, status="completed", error=None)


_MANAGER = None
_MANAGER_LOCK = threading.Lock()


def get_manager() -> UploadManager:
    global _MANAGER
    with _MANAGER_LOCK:
        if _MANAGER is None:
            _MANAGER = UploadManager()
        return _MANAGER
