"""场景知识库（P4）：把「宝宝」「老人」「租房」「小户型」映射到参数偏好。

设计原则
--------
- **场景不是事实，参数才是事实**：场景只决定「同品类内优先看哪些参数」，
  不凭空断言「某类人必须买某个型号」，也不改变硬筛选条件；
- **每条映射必须带出处**：启动时校验 source_doc 存在、page 有效、
  quote 能在该文档对应页的切片里找到；切片缺失时回退到 PDF 原页文本；
- **配置驱动**：加场景 = 加一个 yaml 文件，不改 Python 代码；
- **校验失败拒绝启动**：不允许「跑起来再说」，否则场景会看起来生效、
  实际没筛任何东西。

配置目录：``config/scenarios/*.yaml``。
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

import yaml

from ..storage import pg

PROJECT_ROOT = Path(__file__).resolve().parents[3]
CONFIG_DIR = PROJECT_ROOT / "config" / "scenarios"
# 参数值里取第一个数字：用于 high/low 偏好排序。
NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")


class ScenarioConfigError(ValueError):
    """场景配置不合法；启动时应直接抛出，阻止服务带病运行。"""


# 运行期缓存：文件只在启动时读一次，请求内不再读盘。
_CACHE: dict[str, dict] | None = None
_CACHE_DIR: Path | None = None
# PDF 页面文本缓存：同一文档的同一页只解析一次。
_PDF_PAGE_CACHE: dict[tuple[str, int], str] = {}


def _normalize(text: str) -> str:
    """去掉所有空白，解决 PDF 抽出的「1 级」「38dB A( )」与 quote 的空格差异。"""
    return re.sub(r"\s+", "", text or "")


def _load_yaml(path: Path) -> dict:
    """读取单个 yaml；空文件或非映射直接报配置错误。"""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - 统一转成可读的配置错误
        raise ScenarioConfigError(f"{path.name}: YAML 解析失败：{exc}") from exc
    if not isinstance(data, dict):
        raise ScenarioConfigError(f"{path.name}: 顶层必须是映射")
    return data


def _db_categories() -> dict[str, str]:
    """品类 id → 中文名；用于校验 covers 与展示。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT id, name FROM categories ORDER BY id")
        return {row[0]: row[1] for row in cur.fetchall()}


def _category_param_keys() -> dict[str, set[str]]:
    """每个品类实际收录的参数 key，用于启动时校验 param_keys。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT p.category_id, pp.parameter_key
              FROM product_parameters pp
              JOIN products p ON p.id = pp.product_id
             GROUP BY p.category_id, pp.parameter_key
        """)
        out: dict[str, set[str]] = {}
        for category_id, key in cur.fetchall():
            out.setdefault(category_id, set()).add(key)
        return out


def _document(source_doc: str) -> dict | None:
    """按标题精确查文档；返回 id/title/source_path。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT id, title, source_path FROM documents WHERE title = %s", (source_doc,))
        row = cur.fetchone()
    if row is None:
        return None
    return {"id": row[0], "title": row[1], "source_path": row[2]}


def _chunk_text(document_id: int, page: int) -> str:
    """取某文档某页的全部切片文本；没有切片返回空串。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT text FROM chunks WHERE document_id = %s AND page = %s",
            (document_id, page),
        )
        return "\n".join(row[0] or "" for row in cur.fetchall())


def _pdf_page_text(source_path: str | None, page: int) -> str:
    """回退读取 PDF 原页文本。

    为什么需要回退：当前库只有 1 个文档建了 chunks，其余 28 个是
    ``status='extracted'`` 的原文。场景出处仍然可以逐字核对，只是核对对象
    从切片换成了 PDF 原页；这比伪造 quote 或改知识库数据更安全。
    """
    if not source_path:
        return ""
    path = PROJECT_ROOT / source_path
    key = (str(path), page)
    if key in _PDF_PAGE_CACHE:
        return _PDF_PAGE_CACHE[key]
    try:
        import pypdf

        reader = pypdf.PdfReader(str(path))
        if page < 1 or page > len(reader.pages):
            return ""
        text = reader.pages[page - 1].extract_text() or ""
    except Exception:  # noqa: BLE001 - 文件缺失/加密/解析失败都按「校验失败」处理
        return ""
    _PDF_PAGE_CACHE[key] = text
    return text


def _validate_evidence(evidence: dict, label: str) -> list[str]:
    """校验一条 mapping 的出处，返回错误列表（空列表表示通过）。"""
    errors: list[str] = []
    if not isinstance(evidence, dict):
        return [f"{label}: evidence 必须是映射"]
    source_doc = str(evidence.get("source_doc") or "").strip()
    quote = str(evidence.get("quote") or "").strip()
    page = evidence.get("page")
    if not source_doc:
        errors.append(f"{label}: evidence.source_doc 必填")
    if not quote:
        errors.append(f"{label}: evidence.quote 必填")
    if not isinstance(page, int) or page < 1:
        errors.append(f"{label}: evidence.page 必须是正整数")
    if errors:
        return errors

    document = _document(source_doc)
    if document is None:
        return [f"{label}: documents 表找不到 source_doc「{source_doc}」"]

    normalized_quote = _normalize(quote)
    chunk = _normalize(_chunk_text(document["id"], page))
    if normalized_quote in chunk:
        return []
    # 切片没有时回退到 PDF 原页；两者都没有才算出处不成立。
    pdf_text = _normalize(_pdf_page_text(document["source_path"], page))
    if normalized_quote in pdf_text:
        return []
    return [f"{label}: 第 {page} 页找不到 quote「{quote}」（切片与 PDF 原文均已核对）"]


def _normalize_mapping(raw: dict, covers: list[str], label: str) -> dict:
    """把一条 mapping 规范成固定结构，并做字段级校验。"""
    if not isinstance(raw, dict):
        raise ScenarioConfigError(f"{label}: mapping 必须是映射")
    category = raw.get("category")
    # 兼容 docs/23 的写法：mapping 不写 category 时，若 covers 只有一个品类就继承。
    if not category and len(covers) == 1:
        category = covers[0]
    if category not in covers:
        raise ScenarioConfigError(f"{label}: mapping.category 必须在 covers 中")
    param_name = str(raw.get("param_name") or "").strip()
    if not param_name:
        raise ScenarioConfigError(f"{label}: mapping.param_name 必填")
    prefer = str(raw.get("prefer") or "high").strip()
    if prefer not in {"high", "low", "contains"}:
        raise ScenarioConfigError(f"{label}: prefer 只能是 high/low/contains")
    return {
        "category": category,
        # dimension 是给用户看的维度名，例如「容量」「能效」。
        "dimension": str(raw.get("dimension") or param_name),
        "param_name": param_name,
        # match 只做展示，不执行；真正的排序看 prefer。
        "match": str(raw.get("match") or ""),
        "prefer": prefer,
        # contains 偏好的目标值；high/low 不需要。
        "target": str(raw.get("target") or ""),
        "evidence": raw.get("evidence") or {},
    }


def _validate_scenario(data: dict, path: Path, categories: dict[str, str],
                       param_keys: dict[str, set[str]]) -> dict:
    """校验并规范化一个场景；任何一条不合法都抛 ScenarioConfigError。"""
    errors: list[str] = []
    scenario_id = str(data.get("id") or "").strip()
    name = str(data.get("name") or "").strip()
    if not scenario_id:
        errors.append("id 必填")
    if not name:
        errors.append("name 必填")
    covers = [str(item) for item in (data.get("covers") or [])]
    if not covers:
        errors.append("covers 必填且不能为空")
    for category in covers:
        if category not in categories:
            errors.append(f"covers 里的品类「{category}」不在 categories 表")

    keywords = [str(item) for item in (data.get("keywords") or [])]
    triggers = [str(item) for item in (data.get("triggers") or [])]
    if not keywords and not triggers:
        errors.append("keywords/triggers 至少填一个")

    mappings = []
    for index, raw in enumerate(data.get("mappings") or []):
        label = f"{path.name} mappings[{index}]"
        try:
            mapping = _normalize_mapping(raw, covers, label)
        except ScenarioConfigError as exc:
            errors.append(str(exc))
            continue
        if mapping["category"] in param_keys:
            if mapping["param_name"] not in param_keys[mapping["category"]]:
                errors.append(
                    f"{label}: 参数「{mapping['param_name']}」不在品类"
                    f"「{mapping['category']}」的 product_parameters 里")
        else:
            errors.append(f"{label}: 品类「{mapping['category']}」没有任何参数数据")
        errors.extend(_validate_evidence(mapping["evidence"], label))
        mappings.append(mapping)
    if not mappings and not errors:
        errors.append("mappings 不能为空")

    # key_params 是 docs/24 的写法，允许存在；有就同样校验。
    key_params = []
    for item in data.get("key_params") or []:
        if not isinstance(item, dict):
            errors.append("key_params 的每一项必须是映射")
            continue
        category = item.get("category")
        keys = [str(key) for key in (item.get("param_keys") or [])]
        if category not in covers:
            errors.append(f"key_params.category「{category}」必须在 covers 中")
            continue
        for key in keys:
            if key not in param_keys.get(category, set()):
                errors.append(f"key_params: 参数「{key}」不在品类「{category}」里")
        key_params.append({"category": category, "param_keys": keys,
                           "prefer": item.get("prefer") or {}})

    if errors:
        raise ScenarioConfigError(f"{path.name}: " + "；".join(errors))

    return {
        "id": scenario_id,
        "name": name,
        "covers": covers,
        "keywords": list(dict.fromkeys([*keywords, *triggers])),
        "triggers": triggers,
        "category_hints": data.get("category_hints") or [],
        "key_params": key_params,
        "mappings": mappings,
        "doc_queries": data.get("doc_queries") or [],
    }


def load_all(directory: Path | None = None, strict: bool = True,
             refresh: bool = False) -> dict[str, dict]:
    """加载并校验全部场景，返回 {id: scenario}。

    参数：
        directory  配置目录，默认 config/scenarios；测试可指向临时目录；
        strict     True 时有任何错误就抛 ScenarioConfigError（启动用）；
                   False 时跳过坏文件，只保留合法场景（运行期兜底用）；
        refresh    强制重新读盘；默认使用进程内缓存。

    启动时调用 strict=True，任何出处/参数键错误都会让服务起不来。
    """
    global _CACHE, _CACHE_DIR
    target = Path(directory) if directory else CONFIG_DIR
    if (not refresh and _CACHE is not None and _CACHE_DIR == target):
        return _CACHE

    files = sorted(target.glob("*.yaml")) if target.is_dir() else []
    if not files:
        message = f"场景目录 {target} 不存在或没有 yaml 文件"
        if strict:
            raise ScenarioConfigError(message)
        _CACHE, _CACHE_DIR = {}, target
        return _CACHE

    categories = _db_categories()
    param_keys = _category_param_keys()
    scenarios: dict[str, dict] = {}
    errors: list[str] = []
    for path in files:
        try:
            data = _load_yaml(path)
            scenario = _validate_scenario(data, path, categories, param_keys)
            if scenario["id"] in scenarios:
                raise ScenarioConfigError(f"{path.name}: 场景 id「{scenario['id']}」重复")
            scenarios[scenario["id"]] = scenario
        except ScenarioConfigError as exc:
            errors.append(str(exc))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{path.name}: {type(exc).__name__}: {exc}")

    if errors and strict:
        raise ScenarioConfigError("场景配置校验失败：\n- " + "\n- ".join(errors))
    _CACHE, _CACHE_DIR = scenarios, target
    return scenarios


def reload() -> dict[str, dict]:
    """强制重新加载，供测试或运维改完 yaml 后刷新。"""
    return load_all(refresh=True)


def get(scenario_id: str | None) -> dict | None:
    """按 id 取场景；没有则返回 None。"""
    if not scenario_id:
        return None
    return load_all(strict=False).get(scenario_id)


def detect(message: str) -> dict | None:
    """从用户原话里识别场景，返回场景 dict（含命中词）；没有则 None。

    规则：关键词/触发词命中即算；多个场景同时命中时取命中词最多的，
    再按 yaml 文件顺序稳定排序，不随机选。
    """
    text = message or ""
    best: tuple[int, int, dict] | None = None
    for order, scenario in enumerate(load_all(strict=False).values()):
        hits = [word for word in scenario["keywords"] if word and word in text]
        if hits and (best is None or len(hits) > best[0]):
            best = (len(hits), order, {**scenario, "matched_keywords": hits})
    return best[2] if best else None


def describe(scenario_id: str | None, category: str | None = None) -> dict | None:
    """生成响应里的 scenario 摘要，只保留当前品类相关的偏好与出处。"""
    scenario = get(scenario_id)
    if scenario is None:
        return None
    mappings = [mapping for mapping in scenario["mappings"]
                if category is None or mapping["category"] == category]
    return {
        "id": scenario["id"],
        "name": scenario["name"],
        "matched_keywords": scenario.get("matched_keywords") or [],
        "preferences": [{
            "category": mapping["category"],
            "dimension": mapping["dimension"],
            "param_key": mapping["param_name"],
            "prefer": mapping["prefer"],
            "match": mapping["match"],
            "evidence": mapping["evidence"],
        } for mapping in mappings],
        "note": "场景只影响同品类内的排序与说明，不改变硬筛选条件。",
    }


def parameter_keys(scenario_id: str | None, category: str | None) -> set[str]:
    """返回某场景在某品类下关注的参数 key，供候选装配时只带必要参数。"""
    scenario = get(scenario_id)
    if not scenario:
        return set()
    return {mapping["param_name"] for mapping in scenario["mappings"]
            if mapping["category"] == category}


def _param_number(value: str) -> float | None:
    """从参数展示值里取第一个数字；没有数字返回 None。"""
    match = NUMBER_RE.search(str(value or ""))
    return float(match.group(0)) if match else None


def annotate(candidates: list[dict], scenario_id: str | None,
             category: str | None) -> list[dict]:
    """按场景偏好给候选打 scenario_score 并重排。

    - 只对 mapping 指定的品类生效；其他品类原样返回；
    - high：参数值越高分越高；low：越低分越高；contains：命中目标值得满分；
    - 参数缺失的候选得 0 分，但**不剔除**，保持「查不到≠不支持」。
    """
    scenario = get(scenario_id)
    if not scenario or not candidates:
        return candidates
    mappings = [mapping for mapping in scenario["mappings"]
                if mapping["category"] == category]
    if not mappings:
        return candidates

    # 先给每个候选算每个维度的原始值。
    raw_values: dict[str, list[tuple[dict, float | None]]] = {}
    for mapping in mappings:
        key = mapping["param_name"]
        values: list[tuple[dict, float | None]] = []
        for candidate in candidates:
            params = candidate.get("parameters") or {}
            param = params.get(key) or {}
            value = param.get("value")
            if mapping["prefer"] == "contains":
                values.append((candidate, 1.0 if mapping["target"] and
                               mapping["target"] in str(value or "") else 0.0))
            else:
                values.append((candidate, _param_number(value)))
        raw_values[key] = values

    # 再按名次给分：同维度内最好 2 分，最差 0 分；缺失值 0 分。
    for mapping in mappings:
        key = mapping["param_name"]
        values = raw_values[key]
        numeric = [(candidate, value) for candidate, value in values
                   if value is not None]
        if not numeric:
            continue
        ordered = sorted(numeric, key=lambda pair: pair[1],
                         reverse=mapping["prefer"] == "high")
        total = len(ordered)
        for rank, (candidate, value) in enumerate(ordered):
            score = 2.0 if total == 1 else 2.0 * (1 - rank / (total - 1))
            candidate["scenario_score"] = candidate.get("scenario_score", 0.0) + score
            candidate.setdefault("scenario_fit", []).append({
                "scenario": scenario["id"],
                "scenario_name": scenario["name"],
                "dimension": mapping["dimension"],
                "param_key": key,
                "value": value,
                "prefer": mapping["prefer"],
                "rank": rank + 1,
                "total": total,
                "evidence": mapping["evidence"],
            })

    # 场景分只影响展示顺序；没有场景分的候选保持原顺序。
    candidates.sort(key=lambda item: item.get("scenario_score", 0.0), reverse=True)
    return candidates
