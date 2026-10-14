"""
合规抓取器。

为什么单独写一个「抓取器」而不是直接 requests.get？
-------------------------------------------------
因为抓取是**有社会成本**的行为，工程上必须处理四件事：

1. **守规矩**：先读 robots.txt，Disallow 的路径不碰。
   这不是「建议」，是底线。企业项目里被抓方投诉一次，
   整个数据管道就得停。

2. **限速**：请求之间加间隔。狂刷 = 事实上的 DDoS，
   轻则被封 IP，重则收律师函。

3. **缓存**：抓过一次就落盘，重跑读缓存。
   ① 对源站友好（不重复骚扰）② 对自己友好（重跑快、可离线开发）

4. **可追溯**：记录抓取时间、状态码、失败原因。
   数据出问题时要能回答「这份数据是什么时候、从哪抓的」。

本模块所有下载都走这里，不允许业务代码自己发请求 ——
否则规矩就守不住了。
"""

from __future__ import annotations

import hashlib
import time
import urllib.robotparser
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

import urllib.error
import urllib.request

# 诚实标识自己：被抓方看到 UA 能知道是谁、来找谁
DEFAULT_UA = (
    "TCLProductKB/0.2 (+learning project; "
    "contact: local-development; respects robots.txt)"
)


# ============================================================
# 结果与错误
# ============================================================

@dataclass(slots=True)
class FetchResult:
    url: str
    ok: bool
    status: int | None = None
    content: bytes = b""
    from_cache: bool = False
    error: str = ""
    fetched_at: datetime | None = None

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", errors="ignore")


class RobotsDenied(Exception):
    """robots.txt 明确禁止抓这个路径。"""


# ============================================================
# 抓取器
# ============================================================

@dataclass
class Fetcher:
    """带限速、缓存、robots 检查的 HTTP 抓取器。"""

    cache_dir: Path
    delay: float = 1.5              # 每次请求间隔（秒）
    timeout: int = 25
    user_agent: str = DEFAULT_UA
    respect_robots: bool = True
    max_retries: int = 2

    _robots: dict[str, urllib.robotparser.RobotFileParser] = field(
        default_factory=dict, init=False, repr=False
    )
    _last_request: float = field(default=0.0, init=False, repr=False)
    stats: dict[str, int] = field(
        default_factory=lambda: {"hit": 0, "fetch": 0, "fail": 0, "denied": 0},
        init=False,
    )

    def __post_init__(self) -> None:
        self.cache_dir = Path(self.cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    # ---------- robots ----------

    def _robots_for(self, url: str) -> urllib.robotparser.RobotFileParser:
        parsed = urlparse(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        if origin not in self._robots:
            rp = urllib.robotparser.RobotFileParser()
            rp.set_url(f"{origin}/robots.txt")
            try:
                with urllib.request.urlopen(
                    urllib.request.Request(
                        f"{origin}/robots.txt", headers={"User-Agent": self.user_agent}
                    ),
                    timeout=self.timeout,
                ) as resp:
                    rp.parse(resp.read().decode("utf-8", errors="ignore").splitlines())
            except Exception:
                # 拿不到 robots.txt：保守处理 —— 认为可以抓，
                # 但真正的礼貌是「拿不到就少抓」，这里靠 delay 兜底。
                rp = urllib.robotparser.RobotFileParser()
                rp.parse([])
            self._robots[origin] = rp
        return self._robots[origin]

    def can_fetch(self, url: str) -> bool:
        if not self.respect_robots:
            return True
        return self._robots_for(url).can_fetch(self.user_agent, url)

    # ---------- 限速 ----------

    def _throttle(self) -> None:
        elapsed = time.monotonic() - self._last_request
        if elapsed < self.delay:
            time.sleep(self.delay - elapsed)
        self._last_request = time.monotonic()

    # ---------- 缓存 ----------

    def _cache_path(self, url: str) -> Path:
        key = hashlib.sha256(url.encode()).hexdigest()[:20]
        # 保留一个可读的文件名片段，便于人工排查
        tail = urlparse(url).path.strip("/").replace("/", "_")[-60:] or "root"
        return self.cache_dir / f"{key}__{tail}"

    # ---------- 主入口 ----------

    def get(self, url: str, use_cache: bool = True) -> FetchResult:
        """抓一个 URL。命中缓存直接返回，不联网。"""

        cached = self._cache_path(url)
        if use_cache and cached.exists() and cached.stat().st_size > 0:
            self.stats["hit"] += 1
            return FetchResult(
                url=url,
                ok=True,
                content=cached.read_bytes(),
                from_cache=True,
                fetched_at=datetime.fromtimestamp(cached.stat().st_mtime),
            )

        if not self.can_fetch(url):
            self.stats["denied"] += 1
            raise RobotsDenied(f"robots.txt 禁止抓取: {url}")

        last_err = ""
        for attempt in range(self.max_retries + 1):
            self._throttle()
            try:
                req = urllib.request.Request(
                    url,
                    headers={
                        "User-Agent": self.user_agent,
                        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                        "Accept-Language": "zh-CN,zh;q=0.9",
                    },
                )
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    body = resp.read()
                    status = resp.status
                cached.write_bytes(body)
                self.stats["fetch"] += 1
                return FetchResult(
                    url=url,
                    ok=True,
                    status=status,
                    content=body,
                    fetched_at=datetime.now(),
                )
            except urllib.error.HTTPError as e:
                last_err = f"HTTP {e.code}"
                # 4xx 不重试：重试也不会变好，纯属骚扰源站
                if 400 <= e.code < 500:
                    break
            except Exception as e:  # noqa: BLE001
                last_err = f"{type(e).__name__}: {e}"
            if attempt < self.max_retries:
                time.sleep(self.delay * (attempt + 1))

        self.stats["fail"] += 1
        return FetchResult(url=url, ok=False, error=last_err, fetched_at=datetime.now())

    def summary(self) -> str:
        s = self.stats
        return (
            f"缓存命中 {s['hit']} | 实际抓取 {s['fetch']} | "
            f"失败 {s['fail']} | robots 拒绝 {s['denied']}"
        )
