"""Persistent application-side embedding budget; never an account balance.

The estimate is deliberately conservative: UTF-8 bytes plus 16 per text. It is
not the provider tokenizer or a claim about its console/free-tier remainder.
Uncertain network attempts keep their reservation until explicitly reconciled.
"""
from __future__ import annotations

import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

DEFAULT_LIMIT = 1_000_000
DEFAULT_LEDGER = Path(__file__).resolve().parents[3] / "data/index/embedding_usage.sqlite"


class BudgetExceeded(ValueError):
    """No network request may be sent for this scope until explicitly resolved."""


def estimate_tokens(texts: list[str]) -> int:
    if not all(isinstance(text, str) for text in texts):
        raise ValueError("向量输入必须为文本列表")
    return sum(len(text.encode("utf-8")) + 16 for text in texts)


def _nonnegative(value, name: str, *, nullable: bool = False):
    if value is None and nullable:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < 2**63:
        raise ValueError(f"{name}必须是非负整数")
    return value


class BudgetLedger:
    def __init__(self, path: Path | str = DEFAULT_LEDGER):
        self.path = Path(path)

    @contextmanager
    def _connection(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        try:
            connection.execute("PRAGMA busy_timeout = 30000")
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS embedding_budget_scopes (
                    scope TEXT PRIMARY KEY,
                    paused_reason TEXT,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS embedding_budget_requests (
                    id TEXT PRIMARY KEY,
                    scope TEXT NOT NULL,
                    estimate INTEGER NOT NULL CHECK (estimate >= 0),
                    actual INTEGER CHECK (actual >= 0),
                    status TEXT NOT NULL CHECK (status IN ('reserved','settled','released')),
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS embedding_budget_scope_status
                    ON embedding_budget_requests(scope, status);
            """)
            yield connection
        finally:
            connection.close()

    @staticmethod
    def _scope(scope: str):
        if not isinstance(scope, str) or not scope.strip() or len(scope) > 512:
            raise ValueError("向量预算scope无效")

    @staticmethod
    def _usage(connection, scope: str, limit: int | None) -> dict:
        used, reserved, attempts = connection.execute("""
            SELECT COALESCE(SUM(CASE WHEN status='settled' THEN actual ELSE 0 END),0),
                   COALESCE(SUM(CASE WHEN status='reserved' THEN estimate ELSE 0 END),0),
                   COUNT(*) FROM embedding_budget_requests WHERE scope=?
        """, (scope,)).fetchone()
        row = connection.execute(
            "SELECT paused_reason FROM embedding_budget_scopes WHERE scope=?", (scope,)
        ).fetchone()
        reason = row[0] if row else None
        return {"scope": scope, "used": used, "reserved": reserved,
                "remaining": None if limit is None else max(0, limit - used - reserved),
                "limit": limit, "paused": bool(reason), "pause_reason": reason,
                "attempts": attempts, "is_account_balance": False,
                "estimate_method": "utf8_bytes_plus_16_per_text"}

    def usage(self, scope: str, limit: int | None = DEFAULT_LIMIT) -> dict:
        self._scope(scope)
        _nonnegative(limit, "向量预算", nullable=True)
        with self._connection() as connection:
            # One read transaction keeps aggregate counts and circuit state coherent.
            connection.execute("BEGIN")
            try:
                result = self._usage(connection, scope, limit)
                connection.execute("COMMIT")
                return result
            except BaseException:
                connection.execute("ROLLBACK")
                raise

    def reserve(self, scope: str, limit: int | None, estimated: int) -> str:
        self._scope(scope)
        _nonnegative(limit, "向量预算", nullable=True)
        _nonnegative(estimated, "预估用量")
        with self._connection() as connection:
            # Cross-process check+reserve is a single write transaction.
            connection.execute("BEGIN IMMEDIATE")
            try:
                current = self._usage(connection, scope, limit)
                if current["paused"]:
                    raise BudgetExceeded("云端向量调用已暂停，请查看用量设置并手动恢复；可继续使用基本查询")
                if limit is not None and current["used"] + current["reserved"] + estimated > limit:
                    connection.execute("""INSERT INTO embedding_budget_scopes
                        (scope,paused_reason,updated_at) VALUES (?,?,?)
                        ON CONFLICT(scope) DO UPDATE SET paused_reason=excluded.paused_reason,
                        updated_at=excluded.updated_at""", (scope, "local_budget", time.time()))
                    connection.execute("COMMIT")
                    raise BudgetExceeded("本应用向量预算不足，云端向量调用已暂停；可继续使用基本查询")
                request_id = uuid.uuid4().hex
                now = time.time()
                connection.execute("""INSERT INTO embedding_budget_requests
                    (id,scope,estimate,actual,status,created_at,updated_at)
                    VALUES (?,?,?,NULL,'reserved',?,?)""", (request_id, scope, estimated, now, now))
                connection.execute("COMMIT")
                return request_id
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise

    def settle(self, request_id: str, actual: int):
        _nonnegative(actual, "实际用量")
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT status,actual FROM embedding_budget_requests WHERE id=?", (request_id,)
                ).fetchone()
                if row is None:
                    raise ValueError("向量用量预留记录不存在")
                if row[0] == "released":
                    raise ValueError("已释放的向量用量不能结算")
                if row[0] == "settled" and row[1] != actual:
                    raise ValueError("向量用量已结算，不能修改历史用量")
                if row[0] == "reserved":
                    connection.execute("""UPDATE embedding_budget_requests
                        SET status='settled',actual=?,updated_at=? WHERE id=?""",
                        (actual, time.time(), request_id))
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise

    def release(self, request_id: str):
        with self._connection() as connection:
            # Idempotent release never erases already settled use.
            connection.execute("""UPDATE embedding_budget_requests SET status='released',updated_at=?
                WHERE id=? AND status='reserved'""", (time.time(), request_id))

    def pause(self, scope: str, reason: str = "manual"):
        self._scope(scope)
        # Persist only known states; never persist provider messages or credentials.
        if reason not in {"manual", "local_budget", "http_401", "http_402", "http_403", "http_429"}:
            raise ValueError("向量暂停原因无效")
        with self._connection() as connection:
            connection.execute("""INSERT INTO embedding_budget_scopes
                (scope,paused_reason,updated_at) VALUES (?,?,?)
                ON CONFLICT(scope) DO UPDATE SET paused_reason=excluded.paused_reason,
                updated_at=excluded.updated_at""", (scope, reason, time.time()))

    def resume(self, scope: str):
        """Explicit operator action only; never resets usage or releases uncertain work."""
        self._scope(scope)
        with self._connection() as connection:
            connection.execute("""UPDATE embedding_budget_scopes
                SET paused_reason=NULL,updated_at=? WHERE scope=?""", (time.time(), scope))


def usage(scope: str, limit: int | None = DEFAULT_LIMIT) -> dict:
    return BudgetLedger().usage(scope, limit)


def reserve(scope: str, limit: int | None, estimated: int) -> str:
    return BudgetLedger().reserve(scope, limit, estimated)


def settle(request_id: str, actual: int):
    BudgetLedger().settle(request_id, actual)


def release(request_id: str):
    BudgetLedger().release(request_id)
