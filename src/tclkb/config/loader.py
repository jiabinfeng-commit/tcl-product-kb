"""
配置加载与注册中心。

设计要点
--------
1. **懒加载 + 缓存**：品类配置只在首次使用时解析一次，避免每次调用都读盘。
2. **单一入口**：全项目只通过 `get_registry()` 拿品类，不允许各模块自己读 YAML
   —— 否则配置散落各处，改一处漏一处。
3. **启动即校验**：加载失败直接抛异常，不吞错。
4. **跨品类全局检查**：单份配置自己合法，不代表一组配置之间不冲突
   （比如两个品类都叫「显示器」、参数 key 拼写不一致导致对比失效）。
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

import yaml
from pydantic import ValidationError

from .schemas import CategoryDef, Settings

# 项目根：src/tclkb/config/loader.py → 上溯 3 层
PROJECT_ROOT = Path(__file__).resolve().parents[3]


# ============================================================
# 异常
# ============================================================

class ConfigError(Exception):
    """配置错误。带上文件名，方便直接定位。"""


# ============================================================
# 环境变量覆盖
# ============================================================

# 容器化部署时 settings.yaml 是同一份，但数据库主机名、模型服务地址随环境变化。
# 这里只允许覆盖「地址类」字段与部署开关，其余配置仍以 YAML 为准，
# 避免出现两套真相源。
# 覆盖在第一次 load_settings() 时生效（函数有 lru_cache，改环境变量需重启进程）。
_ENV_OVERRIDES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("storage", "postgres", "host"), "TCLKB_PG_HOST"),
    (("storage", "postgres", "port"), "TCLKB_PG_PORT"),
    (("storage", "postgres", "database"), "TCLKB_PG_DATABASE"),
    (("storage", "postgres", "user"), "TCLKB_PG_USER"),
    (("models", "embedding", "provider"), "TCLKB_EMBEDDING_PROVIDER"),
    (("models", "embedding", "name"), "TCLKB_EMBEDDING_MODEL"),
    (("models", "embedding", "base_url"), "TCLKB_EMBEDDING_BASE_URL"),
    (("models", "generator", "name"), "TCLKB_GENERATOR_MODEL"),
    (("models", "generator", "base_url"), "TCLKB_GENERATOR_BASE_URL"),
    (("legacy_api_enabled",), "TCLKB_LEGACY_API"),
)


def _apply_env_overrides(raw: dict) -> None:
    """把环境变量按 _ENV_OVERRIDES 写进配置字典（原地修改）。

    只处理非空值：容器里没设置某个变量时，继续用 YAML 里的默认值。
    """
    for keys, env_name in _ENV_OVERRIDES:
        value = os.environ.get(env_name)
        if value is None or value == "":
            continue
        node = raw
        for key in keys[:-1]:
            child = node.get(key)
            if not isinstance(child, dict):
                child = {}
                node[key] = child
            node = child
        node[keys[-1]] = value


# ============================================================
# 全局设置
# ============================================================

@lru_cache(maxsize=4)
def load_settings(path: str | Path | None = None) -> Settings:
    """读全局配置。

    ⚠️ 修补：加了 lru_cache。初版没有缓存，而 pg.py 每次 connect()
       都会调 load_settings()（pg_info / _password 各一次）——
       一次入库跑几百个 PDF = 重读几百次 YAML。
       缓存行为与 get_registry() 一致：改了 settings.yaml 需要重启进程
       才生效（reload_registry() 不会清这个缓存，极端场景用
       load_settings.cache_clear()）。
    """
    p = Path(path) if path else PROJECT_ROOT / "config" / "settings.yaml"
    if not p.exists():
        raise ConfigError(f"找不到全局配置: {p}")
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    _apply_env_overrides(raw)
    try:
        return Settings(**raw)
    except ValidationError as e:
        raise ConfigError(f"全局配置校验失败 ({p.name}):\n{e}") from e


# ============================================================
# 品类注册中心
# ============================================================

class CategoryRegistry:
    """所有品类的统一入口。

    对外只暴露「按 id 取品类」和「遍历所有品类」，
    调用方不需要知道配置存在哪、叫什么文件名。
    """

    def __init__(self, categories: dict[str, CategoryDef]) -> None:
        self._categories = categories
        self._by_alias: dict[str, str] = {}
        for cid, c in categories.items():
            for n in c.all_names:
                if n in self._by_alias and self._by_alias[n] != cid:
                    # 别名撞车会让「品类判定」产生歧义，必须拦下
                    raise ConfigError(
                        f"别名冲突：「{n}」同时属于 "
                        f"{self._by_alias[n]} 和 {cid}"
                    )
                self._by_alias[n] = cid

    # ---------- 访问 ----------

    def __len__(self) -> int:
        return len(self._categories)

    def get(self, category_id: str) -> CategoryDef:
        if category_id not in self._categories:
            raise KeyError(
                f"未知品类 {category_id!r}，可用: {sorted(self._categories)}"
            )
        return self._categories[category_id]

    def all(self) -> list[CategoryDef]:
        return list(self._categories.values())

    @property
    def ids(self) -> list[str]:
        return sorted(self._categories)

    def match_text(self, text: str) -> str | None:
        """从一段文本里判断品类（最长别名优先）。

        这是「品类无关」的第一道关卡：不写死任何品类名，
        全靠配置里的 name/aliases 来匹配。
        """
        hits: list[tuple[int, str]] = []
        for name, cid in self._by_alias.items():
            if name in text:
                hits.append((len(name), cid))
        if not hits:
            return None
        hits.sort(reverse=True)
        return hits[0][1]

    # ---------- 跨品类检查 ----------

    def validate_cross_category(self) -> list[str]:
        """返回跨品类的警告（不抛异常，供自检脚本展示）。

        这类问题单看一份 YAML 发现不了，必须全局看。
        """
        warnings: list[str] = []

        # 1. 同名参数在不同品类里 key 不同 —— 会让「同组对比」对不上
        groups: dict[str, dict[str, set[str]]] = {}
        for c in self.all():
            if not c.compare_group:
                continue
            g = groups.setdefault(c.compare_group, {})
            for p in c.parameters:
                if p.comparable:
                    g.setdefault(p.name, set()).add(p.key)

        for gname, rows in groups.items():
            inconsistent = {n: ks for n, ks in rows.items() if len(ks) > 1}
            if inconsistent:
                for pname, keys in inconsistent.items():
                    warnings.append(
                        f"[对比组 {gname}] 参数「{pname}」在不同品类里 key 不一致: "
                        f"{sorted(keys)} —— 跨品类对比会漏字段"
                    )

        # 2. 有对比组但可比参数太少
        for c in self.all():
            if c.compare_group and len(c.comparable_keys) < 2:
                warnings.append(
                    f"品类 {c.id} 属于对比组 {c.compare_group}，"
                    f"但可比参数只有 {len(c.comparable_keys)} 个"
                )

        # 3. 型号正则为空 —— 这个品类将无法识别型号
        for c in self.all():
            if not c.model_patterns:
                warnings.append(f"品类 {c.id} 没有定义 model_patterns，无法识别型号")

        return warnings


# ============================================================
# 加载入口
# ============================================================

def load_categories(dir_path: str | Path | None = None) -> CategoryRegistry:
    settings = load_settings()
    d = Path(dir_path) if dir_path else PROJECT_ROOT / settings.categories_dir
    if not d.is_dir():
        raise ConfigError(f"品类配置目录不存在: {d}")

    files = sorted(p for p in d.glob("*.yaml") if not p.name.startswith("_"))
    if not files:
        raise ConfigError(f"{d} 里没有品类配置（*.yaml）")

    categories: dict[str, CategoryDef] = {}
    for f in files:
        raw = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
        raw.setdefault("display_name", raw.get("name", ""))
        try:
            cat = CategoryDef(**raw)
        except ValidationError as e:
            raise ConfigError(f"品类配置校验失败 ({f.name}):\n{e}") from e
        if cat.id in categories:
            raise ConfigError(f"品类 id 重复: {cat.id}（出现在 {f.name}）")
        categories[cat.id] = cat

    return CategoryRegistry(categories)


@lru_cache(maxsize=1)
def get_registry() -> CategoryRegistry:
    """进程内单例。全项目统一从这里拿品类。"""
    return load_categories()


def reload_registry() -> CategoryRegistry:
    """开发时改完 YAML 想立刻生效，调这个（不用重启进程）。"""
    get_registry.cache_clear()
    return get_registry()
