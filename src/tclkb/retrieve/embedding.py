"""Configured cloud embeddings only. Never load or download local model weights."""
from __future__ import annotations
import hashlib
import json
import os
import sqlite3
import time
import urllib.error
import urllib.request
from functools import lru_cache
from pathlib import Path
from .budget import BudgetExceeded, BudgetLedger, DEFAULT_LIMIT, estimate_tokens

QUERY_PREPROCESSING = "plain_query_v1"


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never forward a configured credential to any redirected endpoint."""
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        return None


class CloudEmbedding:
    """OpenAI-compatible HTTPS embeddings, L2-normalized for cosine retrieval."""
    def __init__(self, config=None, *, budget_ledger: Path | BudgetLedger | None = None) -> None:
        if config is None:
            from ..config.loader import load_settings
            config = load_settings().models.embedding
        if config.provider != "cloud":
            raise ValueError("embedding 必须配置 provider: cloud；不会启用本地模型")
        self.model_id = config.name
        self.base_url = config.base_url.rstrip("/")
        if not self.base_url.startswith("https://"):
            raise ValueError("云端 embedding base_url 必须使用 HTTPS")
        self.dimension = config.dimensions
        self.batch_size = config.batch_size
        self.timeout = config.timeout
        self.api_key_env = config.api_key_env
        self.token_budget = getattr(config, "token_budget", DEFAULT_LIMIT)
        if (self.token_budget is not None and (isinstance(self.token_budget, bool)
                or not isinstance(self.token_budget, int) or not 0 <= self.token_budget < 2**63)):
            raise ValueError("向量token_budget必须是非负整数或null")
        configured_scope = getattr(config, "budget_scope", None)
        if configured_scope is not None and not isinstance(configured_scope, str):
            raise ValueError("向量budget_scope必须为文本或null")
        configured_scope = (configured_scope or "").strip()
        self.budget_scope = configured_scope or hashlib.sha256(
            json.dumps([self.base_url, self.api_key_env, self.model_id],
                       separators=(",", ":")).encode()).hexdigest()
        ledger = budget_ledger if budget_ledger is not None else getattr(config, "budget_ledger", None)
        self.ledger = ledger if isinstance(ledger, BudgetLedger) else (
            BudgetLedger(ledger) if ledger else BudgetLedger())

    def _ledger_call(self, method: str, *args):
        try:
            return getattr(self.ledger, method)(*args)
        except (sqlite3.Error, OSError):
            # No unmetered request if the durable ledger is unavailable.
            raise RuntimeError("无法读取或保存向量用量，本次云调用已停止；可继续使用基本查询") from None

    def budget_usage(self) -> dict:
        return self._ledger_call("usage", self.budget_scope, self.token_budget)

    def budget_status(self) -> dict:
        current = self.budget_usage()
        return {**current, "used_tokens": current["used"],
                "reserved_tokens": current["reserved"],
                "remaining_tokens": current["remaining"],
                "reason": current["pause_reason"]}

    def resume_budget(self):
        self._ledger_call("resume", self.budget_scope)

    @staticmethod
    def _actual_usage(raw, estimated: int) -> int:
        usage = raw.get("usage") if isinstance(raw, dict) else None
        if isinstance(usage, dict):
            for name in ("total_tokens", "prompt_tokens"):
                value = usage.get(name)
                if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 2**63:
                    return value
        return estimated

    def metadata(self) -> dict:
        return {"provider": "cloud", "model_id": self.model_id,
                "base_url": self.base_url, "dimension": self.dimension,
                "normalization": "l2", "query_preprocessing": QUERY_PREPROCESSING}

    def fingerprint(self) -> str:
        return hashlib.sha256(json.dumps(self.metadata(), sort_keys=True,
                                        separators=(",", ":")).encode()).hexdigest()

    def encode(self, texts: list[str], batch_size: int | None = None):
        import numpy as np
        size = batch_size or self.batch_size
        if not 1 <= size <= self.batch_size:
            raise ValueError("请求 batch_size 超出配置范围")
        if not texts:
            return np.empty((0, self.dimension), dtype=np.float32)
        from ..storage.pg import load_env
        load_env()
        key = os.environ.get(self.api_key_env, "")
        if not key:
            raise RuntimeError(f"未设置云端 embedding 凭据环境变量 {self.api_key_env}")
        result = []
        for start in range(0, len(texts), size):
            batch = texts[start:start+size]
            estimated = estimate_tokens(batch)
            payload = json.dumps({"model": self.model_id, "input": batch,
                "dimensions": self.dimension, "encoding_format": "float"}).encode()
            request = urllib.request.Request(self.base_url + "/embeddings", data=payload,
                headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
            for attempt in range(3):
                # Every HTTP attempt reserves separately; a timeout is not free.
                reservation = self._ledger_call("reserve", self.budget_scope,
                                                self.token_budget, estimated)
                try:
                    with urllib.request.build_opener(NoRedirect()).open(request, timeout=self.timeout) as response:
                        try:
                            raw = json.load(response)
                        except (ValueError, UnicodeError):
                            self._ledger_call("settle", reservation, estimated)
                            raise ValueError("云端 embedding 返回非法JSON") from None
                    # A paid response is accounted even if vector validation fails below.
                    self._ledger_call("settle", reservation, self._actual_usage(raw, estimated))
                    break
                except urllib.error.HTTPError as exc:
                    if 400 <= exc.code < 500 and exc.code != 429:
                        self._ledger_call("release", reservation)
                    if exc.code in (401, 402, 403, 429):
                        self._ledger_call("pause", self.budget_scope, f"http_{exc.code}")
                        raise BudgetExceeded(
                            f"云端向量调用已暂停（HTTP {exc.code}），请检查配额或凭据后手动恢复；可继续基本查询"
                        ) from None
                    if exc.code in (429, 500, 502, 503, 504) and attempt < 2:
                        time.sleep(2**attempt)
                        continue
                    raise RuntimeError(f"云端 embedding 请求失败（HTTP {exc.code}）") from None
                except (urllib.error.URLError, TimeoutError, OSError):
                    if attempt < 2:
                        time.sleep(2**attempt)
                        continue
                    raise RuntimeError("云端 embedding 请求连接失败或超时") from None
            data = raw.get("data", []) if isinstance(raw,dict) else []
            if (not isinstance(data,list) or len(data) != len(batch)
                    or not all(isinstance(d,dict) and isinstance(d.get("index"),int)
                               and isinstance(d.get("embedding"),list) for d in data)
                    or sorted(d["index"] for d in data) != list(range(len(batch)))):
                raise ValueError("云端 embedding 返回数量或顺序异常")
            vectors = np.asarray([d["embedding"] for d in sorted(data, key=lambda d:d["index"])],
                                 dtype=np.float32)
            if vectors.shape != (len(batch), self.dimension) or not np.isfinite(vectors).all():
                raise ValueError("云端 embedding 返回维度或数值异常")
            with np.errstate(over="ignore",invalid="ignore"):
                norms = np.linalg.norm(vectors, axis=1, keepdims=True)
            if not np.isfinite(norms).all() or (norms <= 0).any():
                raise ValueError("云端 embedding 返回无效范数或零向量")
            result.append(vectors / norms)
        return np.concatenate(result)

    @lru_cache(maxsize=256)
    def query(self, text: str):
        # The configured service accepts plain questions; no local BGE instruction.
        return self.encode([text])[0]
