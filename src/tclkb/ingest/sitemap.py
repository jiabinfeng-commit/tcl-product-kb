"""
sitemap 驱动的数据源发现 + 真实型号收割。

为什么用 sitemap 而不是「顺着链接爬」？
------------------------------------
1. **完整**：sitemap 是站点自己声明的全量清单，不会漏
2. **规范**：站点主动公开的入口，比顺着页面乱爬更受认可
3. **省事**：一次拿全，不用处理分页/无限滚动

型号收割为什么重要？
------------------
Step 1 里的型号正则是「凭想象写的」，真实数据一看全错。
型号是这个平台的主键，正则错了后面全废。

收割两条路：
  ① **URL slug**（快，不用抓页面）：/tvs/85-inch-c11 → 候选 "C11"
  ② **页面 JSON-LD 面包屑**（准，要抓页面）：
        {"position": 3, "name": "C11"}  ← 站点自己声明的型号

② 是权威来源，① 是快速近似。两者对照才能发现坑。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path


# ============================================================
# sitemap 解析
# ============================================================

@dataclass(slots=True)
class SitemapEntry:
    url: str
    lastmod: str = ""
    section: str = ""       # 一级分区，如 tvs / blog
    sub: str = ""           # 二级分区，如 blog 下的 guides
    slug: str = ""          # 最后一段

    @property
    def path(self) -> str:
        return self.url.split("/cn/zh/", 1)[-1]


def parse_sitemap(xml: str, prefix: str = "/cn/zh/") -> list[SitemapEntry]:
    """解析 urlset 格式的 sitemap。"""
    entries: list[SitemapEntry] = []
    for m in re.finditer(
        r"<url>\s*<loc>([^<]+)</loc>\s*(?:<lastmod>([^<]*)</lastmod>)?", xml
    ):
        url, lastmod = m.group(1), (m.group(2) or "")
        if prefix not in url:
            continue
        rel = url.split(prefix, 1)[-1].strip("/")
        parts = [p for p in rel.split("/") if p]
        entries.append(
            SitemapEntry(
                url=url,
                lastmod=lastmod,
                section=parts[0] if parts else "",
                sub=parts[1] if len(parts) > 1 else "",
                slug=parts[-1] if parts else "",
            )
        )
    return entries


def load_sitemap_file(path: str | Path) -> list[SitemapEntry]:
    return parse_sitemap(Path(path).read_text(encoding="utf-8"))


# ============================================================
# 型号收割
# ============================================================

# 尺寸前缀："85-inch-" / "55-inch-"
SIZE_INCH_RE = re.compile(r"^(\d{2,3})-inch-", re.I)


@dataclass
class ModelCandidate:
    """一个型号候选。"""

    raw: str                    # 原始形态（如 slug 里的）
    normalized: str             # 归一化后（大写、去分隔符）
    section: str
    source: str                 # slug | breadcrumb
    url: str = ""
    size_hint: str = ""         # 尺寸线索（来自 slug 前缀）


def model_from_slug(slug: str, section: str, url: str = "") -> ModelCandidate | None:
    """从 URL slug 猜型号。

    例：
        "85-inch-c11"   → size_hint=85, 型号 C11
        "98x9c"         → 型号 98X9C
        "kfr-35gw-yc7ca-b1" → 型号 KFR-35GW/YC7CA-B1 的 slug 形态
        "q8e-set"       → 型号 Q8E（去掉 -set 这种套装后缀）
    """
    if not slug or slug in {"compare"}:
        return None

    size_hint = ""
    m = SIZE_INCH_RE.match(slug)
    if m:
        size_hint = m.group(1)
        slug = slug[m.end():]

    # 去掉常见营销后缀
    core = re.sub(r"-(set|kit|bundle)$", "", slug, flags=re.I)
    if not core:
        return None

    normalized = re.sub(r"[^0-9A-Za-z]", "", core).upper()
    if len(normalized) < 2:
        return None

    return ModelCandidate(
        raw=core, normalized=normalized, section=section,
        source="slug", url=url, size_hint=size_hint,
    )


def model_from_breadcrumb(html: str, url: str = "", section: str = "") -> ModelCandidate | None:
    """从页面的 JSON-LD BreadcrumbList 里取权威型号。

    结构（实测 TCL 官网）：
        {"@type":"ListItem","position":1,"name":"首页"}
        {"@type":"ListItem","position":2,"name":"智屏"}
        {"@type":"ListItem","position":3,"name":"C11"}   ← 这一层是型号
    """
    for m in re.finditer(
        r'<script type="application/ld\+json">(.*?)</script>', html, re.S
    ):
        try:
            data = json.loads(m.group(1))
        except Exception:  # noqa: BLE001
            continue
        items = data.get("itemListElement") or []
        if not isinstance(items, list) or len(items) < 3:
            continue
        # 取「最后一项」的 name 作为型号
        last = items[-1]
        if not isinstance(last, dict):
            continue
        name = str(last.get("name", "")).strip()
        if not name or name in {"首页", "智屏"}:
            continue
        normalized = re.sub(r"[^0-9A-Za-z]", "", name).upper()
        if len(normalized) < 2:
            continue
        return ModelCandidate(
            raw=name, normalized=normalized, section=section,
            source="breadcrumb", url=url,
        )
    return None


# ============================================================
# URL 分类（→ 品类）
# ============================================================

# 站点分区 → 本平台品类 id
SECTION_TO_CATEGORY: dict[str, str] = {
    "tvs": "tv",
    "commercial-tvs": "tv",
    "refrigerators": "refrigerator",
    "washing-machine": "washer",
    "air-conditioners": "air_conditioner",
    "commercial-air-conditioning": "air_conditioner",
    "central-air-conditioning": "air_conditioner",
    "smart-lock": "smart_lock",
}


def category_of(entry: SitemapEntry) -> str | None:
    return SECTION_TO_CATEGORY.get(entry.section)


# 站点分区 → 文档类型
def doc_type_of(entry: SitemapEntry) -> str:
    if entry.section == "blog":
        return "faq" if entry.sub in ("faq", "tips") else "manual"
    if entry.section == "news":
        return "marketing"
    if entry.section in SECTION_TO_CATEGORY:
        return "spec" if not entry.sub else "manual"
    return "other"
