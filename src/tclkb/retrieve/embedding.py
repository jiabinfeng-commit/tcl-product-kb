"""OpenAI-compatible embeddings: cloud over HTTPS, or a loopback HTTP server.

本机跑 bge-m3（Ollama）时不需要密钥、也不产生额度消耗，但**只有 loopback 可以走
明文 HTTP**；任何需要过网络的地址仍然强制 HTTPS，且禁止重定向（见 NoRedirect）。
"""
from __future__ import annotations
import hashlib
import json
import os
import time
import urllib.error
import urllib.request
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from ..config.schemas import is_private_model_host

QUERY_PREPROCESSING = "plain_query_v1"

# 只有这三个主机名算「不出本机」。
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def is_loopback(url: str) -> bool:
    """地址是否指向本机。用于决定能否跳过 HTTPS 与豁免密钥。"""
    try:
        return urlsplit(url).hostname in LOOPBACK_HOSTS
    except ValueError:
        return False


def is_private_endpoint(url: str) -> bool:
    """地址是否只能从本机/容器内网访问（含 loopback、compose 服务名、私有网段）。

    容器部署时 Ollama 的主机名是 compose 服务名（如 `ollama`），既不是
    loopback 也不是局域网 IP；但公网 DNS 解析不了这类单标签名，和 loopback
    一样不存在传输风险。公网地址依旧强制 HTTPS。
    """
    try:
        return is_private_model_host(urlsplit(url).hostname)
    except ValueError:
        return False


def _http_hint(code: int) -> str:
    """把 HTTP 状态码翻成「接下来该查什么」，不让调用方去猜。"""
    return {
        401: "凭据无效，检查 api_key_env 指向的环境变量",
        403: "凭据无权访问该模型",
        404: "地址或模型名不对，检查 base_url 是否少了 /v1、name 是否是服务端已有的模型",
        413: "单批文本过长，调小 batch_size",
        429: "请求过频，稍后重试或调小 batch_size",
    }.get(code, "服务端返回异常，检查 base_url 与模型名")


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
    """OpenAI-compatible embeddings, L2-normalized for cosine retrieval.

    **不限量、不记账、不会因为用量而暂停。** 早先有一套 token 预算账本，
    它把中文按 UTF-8 字节（约 3 倍）高估，导致全量重建在 11% 左右就自我
    叫停，还会把「已暂停」的档案留给检索层做降级判断。现在整段移除：
    调用要么成功，要么按 HTTP 错误码明确失败，不存在中间态。
    """
    def __init__(self, config=None) -> None:
        if config is None:
            from ..config.loader import load_settings
            config = load_settings().models.embedding
        if config.provider not in {"cloud", "local"}:
            raise ValueError("embedding 必须配置 provider: cloud 或 local")
        self.provider = config.provider
        self.model_id = config.name
        self.base_url = config.base_url.rstrip("/")
        # HTTPS 是默认要求。唯一例外：provider=local 且地址在本机/容器内网 —
        # 这种情况下流量不出宿主机，明文没有传输风险。
        scheme = urlsplit(self.base_url).scheme
        if scheme != "https" and not (scheme == "http" and self.provider == "local"
                                      and is_private_endpoint(self.base_url)):
            raise ValueError(
                "embedding base_url 必须使用 HTTPS；仅 provider: local "
                "允许 loopback / 容器内网上的 HTTP"
            )
        self.dimension = config.dimensions
        self.batch_size = config.batch_size
        self.timeout = config.timeout
        self.api_key_env = config.api_key_env
        # loopback 请求绝不能交给代理。build_opener 默认会装上读 HTTP_PROXY 的
        # ProxyHandler，只要系统设了代理而 no_proxy 没写 127.0.0.1，本机请求
        # 就会被发到代理上，报成一句与真实原因无关的 "Connection refused"。
        # 显式传一个空代理表即可抑制默认处理器；云端仍走环境代理（企业出口需要）。
        handlers = [NoRedirect()]
        if self.provider == "local":
            handlers.append(urllib.request.ProxyHandler({}))
        self._opener = urllib.request.build_opener(*handlers)

    def metadata(self) -> dict:
        # provider 参与 fingerprint()，所以「云端切成本地」会得到不同的
        # embedding_config_sha256 —— 旧向量不会被误当作新模型的向量使用。
        return {"provider": self.provider, "model_id": self.model_id,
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
        # 本地服务不校验凭据；只有云端才需要读 .env 并强制非空。
        key = ""
        if self.provider != "local":
            from ..storage.pg import load_env
            load_env()
            key = os.environ.get(self.api_key_env, "")
            if not key:
                raise RuntimeError(f"未设置云端 embedding 凭据环境变量 {self.api_key_env}")
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = "Bearer " + key
        result = []
        for start in range(0, len(texts), size):
            batch = texts[start:start+size]
            payload = json.dumps({"model": self.model_id, "input": batch,
                "dimensions": self.dimension, "encoding_format": "float"}).encode()
            request = urllib.request.Request(self.base_url + "/embeddings", data=payload,
                headers=headers)
            for attempt in range(3):
                try:
                    with self._opener.open(request, timeout=self.timeout) as response:
                        try:
                            raw = json.load(response)
                        except (ValueError, UnicodeError):
                            raise ValueError("embedding 服务返回非法JSON") from None
                    break
                except urllib.error.HTTPError as exc:
                    # 401/403 之类是配置问题，重试没有意义，直接说清是哪一类。
                    if exc.code in (429, 500, 502, 503, 504) and attempt < 2:
                        time.sleep(2**attempt)
                        continue
                    raise RuntimeError(
                        f"embedding 请求失败（HTTP {exc.code}）：{_http_hint(exc.code)}") from None
                except (urllib.error.URLError, TimeoutError, OSError):
                    if attempt < 2:
                        time.sleep(2**attempt)
                        continue
                    raise RuntimeError("embedding 请求连接失败或超时") from None
            data = raw.get("data", []) if isinstance(raw,dict) else []
            if (not isinstance(data,list) or len(data) != len(batch)
                    or not all(isinstance(d,dict) and isinstance(d.get("index"),int)
                               and isinstance(d.get("embedding"),list) for d in data)
                    or sorted(d["index"] for d in data) != list(range(len(batch)))):
                raise ValueError("embedding 服务返回数量或顺序异常")
            vectors = np.asarray([d["embedding"] for d in sorted(data, key=lambda d:d["index"])],
                                 dtype=np.float32)
            if vectors.shape != (len(batch), self.dimension) or not np.isfinite(vectors).all():
                raise ValueError("embedding 服务返回维度或数值异常")
            with np.errstate(over="ignore",invalid="ignore"):
                norms = np.linalg.norm(vectors, axis=1, keepdims=True)
            if not np.isfinite(norms).all() or (norms <= 0).any():
                raise ValueError("embedding 服务返回无效范数或零向量")
            result.append(vectors / norms)
        return np.concatenate(result)

    @lru_cache(maxsize=256)
    def query(self, text: str):
        # The configured service accepts plain questions; no local BGE instruction.
        return self.encode([text])[0]
