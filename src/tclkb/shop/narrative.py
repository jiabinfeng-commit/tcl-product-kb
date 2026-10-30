"""有依据的生成层：让回复自然，但不让模型产生新事实。

背景
----
导购与售后的回复原先由模板拼字符串，事实是对的，但读起来很机械。
本模块只做两件事：

1. **导购回复改写**：模型拿到「约束 + 候选 + 已知出处」，把同样的事实
   说得更自然；
2. **售后步骤整理**：模型从检索到的说明书句子里挑选并改写操作步骤，
   每一步仍然绑定原来的文档与页码。

硬约束
------
模型只负责「表达」和「挑选」，不负责「事实」：

· 提示词明确要求只能使用 EVIDENCE 里的型号、价格、库存、参数、页码；
· 返回后由本地校验器逐项核对：型号必须在候选里、数字必须能在证据里找到、
  页码必须真实存在、不得出现承诺词；
· 任何一项不通过（或调用失败、超时、JSON 非法）都返回 None，
  调用方回退到原来的模板/原文步骤——生成层永远不是单点故障。

安全
----
红线（拆机/电路/制冷剂/燃气）在售后流程里**先于**本模块执行，命中后
根本不会调用模型；本模块的步骤校验器也会再挡一次危险动作词。
"""

from __future__ import annotations

import json
import re

from ..serve import llm

# 回复长度上限：太长会盖住候选卡片，也更容易夹带未经核对的内容。
MAX_REPLY_CHARS = 500

# 承诺类措辞：导购不能替商品做绝对保证，出现即判不合格并回退模板。
FORBIDDEN_CLAIMS = ("保证", "绝对", "肯定", "百分百", "一定能", "包修", "终身")

# 型号样式：字母打头（KFR-35GW 这类）或数字打头（75T7E、55T7E）。
# E1、4K 这种「字母+单数字」不算型号，避免把普通缩写误判成编造型号。
MODEL_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:[A-Za-z]{1,4}\d{2,}[A-Za-z0-9]*"
    r"|\d{2,}[A-Za-z]{1,4}[A-Za-z0-9]*)")

# 订单号 / 序列号不是型号：两三个字母打头 + 一长串数字（SO2026103…、SN00002301）。
# 它们会被型号正则误抓成「型号」，所以单独放行；其中的数字仍要能在证据里溯源，
# 编造一个订单号依然过不了校验。
REFERENCE_CODE_RE = re.compile(r"^[A-Z]{2,3}\d{8,}$")

# 「第 24 页」这种页码引用；校验时必须能在证据里找到同一页。
PAGE_RE = re.compile(r"第\s*(\d+)\s*页")

# 数字（含小数）；校验「回复里的数字是否都能在证据中找到来源」。
NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")

# 售后步骤里绝对不能出现的动作词：这些属于红线范围，模型改写时也不许提。
DANGEROUS_STEP_WORDS = ("拆", "电路", "制冷剂", "燃气", "外壳", "后盖", "带电")

# 非操作句：说明书里的热线、产品介绍、功能说明不能当步骤。
NON_STEP_WORDS = ("热线", "请联系维修", "联系售后", "联系客服", "服务中心",
                  "更多帮助", "产品介绍", "功能说明")


GUIDE_SYSTEM_PROMPT = """你是家电商城的导购回复撰写器。你只负责把 EVIDENCE 说得自然，不能产生任何新事实。

必须遵守：
1. 只能使用 EVIDENCE 里出现的型号、价格、库存、参数、文档名、页码、放宽建议。
   绝对不要补充或推测未出现的功能、参数、价格、活动、赠品。
2. 引用参数时保留出处（文档名 + 页码）；价格和库存直接说 EVIDENCE 里的数值。
3. 用 2–4 句自然中文口语，不要 Markdown、不要表格、不要重复用户原话。
4. refused=true 时，只说明没有找到，并从 relaxations 里挑 1–2 个具体放宽建议；
   不要承诺「一定有合适的」。
5. ask_budget=true 时，最后用一句短问句问预算上限；否则不要额外发问。
6. 不要使用「保证、绝对、肯定、百分百、一定能、包修、终身」等承诺词。
7. 不要写「根据您的需求」这类空话，直接说结论。
8. 品类总量和命中数可以取自 search_totals；extras 会由系统追加在正文末尾，
   不要在正文里重复。"""


AFTERSALES_STEP_PROMPT = """你是 TCL 售后排障助手。根据 SYMPTOM，从 CANDIDATES 中挑选最多 3 条用户能自行执行的操作步骤。

必须遵守：
1. 只能使用 CANDIDATES 里出现过的操作；不得新增部件、数值、故障原因。
2. 不得建议拆机、打开外壳、检查电路、加制冷剂、处理燃气——这些必须转人工。
3. 每条步骤改写成简短祈使句（不超过 50 字），保留原意，不要整段照抄。
4. 跳过「拨打热线、联系维修、更多帮助、产品介绍、功能说明」等非操作句。
5. 每步必须填 candidate_id，且只能填 CANDIDATES 中存在的 id。
6. 没有直接相关的可执行步骤时，steps 返回空数组，不要硬凑。
7. 只输出 JSON：{"steps":[{"candidate_id":1,"text":"..."}]}"""


def _chat(system: str, user: str, *, json_mode: bool,
          temperature: float, max_tokens: int, timeout: float) -> str:
    """统一的模型调用入口，单独抽出来便于测试替换为假实现。

    配置从 settings.yaml 的 generator 读取；这里只覆盖本次调用需要的
    温度、长度与超时，不修改全局配置。
    """
    from dataclasses import replace

    config = replace(llm.LLMConfig.from_settings(),
                     temperature=temperature, max_tokens=max_tokens,
                     timeout=timeout)
    return llm.chat(system, user, cfg=config, json_mode=json_mode)


def _strip_fence(text: str) -> str:
    """去掉模型偶尔多包的 Markdown 代码围栏。"""
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _number_text(value: int | float) -> str:
    """把数值转成校验用的规范文本：整数去掉 .0，小数保留。"""
    if isinstance(value, bool):  # bool 是 int 子类，先挡掉
        return ""
    if isinstance(value, int):
        return str(value)
    if float(value).is_integer():
        return str(int(value))
    return f"{value:g}"


def _numbers_in(text: str) -> set[str]:
    """抽取一段文本里的数字，去掉千分位逗号，统一成规范文本。"""
    cleaned = (text or "").replace(",", "")
    return {_number_text(float(match)) if "." in match else match.lstrip("0") or "0"
            for match in NUMBER_RE.findall(cleaned)}


def _collect_evidence(evidence: dict) -> tuple[set[str], set[int], set[str]]:
    """从证据里收集「允许出现的数字、页码、文档名」。

    返回：
        numbers    证据里出现过的所有数字（用于挡住编造的售价/参数）；
        pages      证据里出现过的页码；
        doc_titles 证据里出现过的文档名（型号校验时允许引用）。
    """
    numbers: set[str] = set()
    pages: set[int] = set()
    doc_titles: set[str] = set()

    def walk(value) -> None:
        """递归遍历证据结构；只关心数值、页码与文档名三类字段。"""
        if isinstance(value, dict):
            for key, item in value.items():
                if key == "page" and isinstance(item, int):
                    pages.add(item)
                if key == "doc_title" and isinstance(item, str):
                    doc_titles.add(item.upper())
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)
        elif isinstance(value, bool):
            return
        elif isinstance(value, (int, float)):
            numbers.add(_number_text(value))
        elif isinstance(value, str):
            numbers.update(_numbers_in(value))

    walk(evidence)
    return numbers, pages, doc_titles


def _collect_models(evidence: dict) -> set[str]:
    """收集证据里允许出现的商品型号与文档名，供型号白名单校验。"""
    models: set[str] = set()

    def walk(value) -> None:
        """递归找 model/display_model/title/doc_title 字段。"""
        if isinstance(value, dict):
            for key, item in value.items():
                if key in {"model", "display_model", "title", "doc_title"} and isinstance(item, str):
                    models.add(item.upper())
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(evidence)
    return models


def _valid_guide_reply(reply: str, evidence: dict) -> bool:
    """检查导购回复是否越界；任何一项不通过都回退模板。

    检查项：
        ① 长度与空内容；
        ② 承诺词；
        ③ 型号：回复里出现的型号必须能在候选/文档名里找到；
        ④ 数字：必须能在证据里找到，或是不超过 10 的叙述性小数字；
        ⑤ 页码：必须真实出现在证据里。
    """
    text = (reply or "").strip()
    if not 15 <= len(text) <= MAX_REPLY_CHARS:
        return False
    if any(word in text for word in FORBIDDEN_CLAIMS):
        return False

    allowed_models = _collect_models(evidence)
    for token in MODEL_TOKEN_RE.findall(text):
        upper = token.upper()
        if any(upper in model or model in upper for model in allowed_models):
            continue
        # 「20w」「1080P」这类「数字 + 单位」不是型号，跳过型号校验；
        # 其中的数字稍后仍要能在证据里找到，不会被放行。
        if re.fullmatch(r"\d+(?:\.\d+)?[A-Za-z]{1,2}", token):
            continue
        # 订单号、序列号同理：不是型号，放行；数字部分下面照常校验。
        if REFERENCE_CODE_RE.fullmatch(upper):
            continue
        return False

    allowed_numbers, allowed_pages, _ = _collect_evidence(evidence)
    for number in _numbers_in(text):
        if number in allowed_numbers:
            continue
        # 1–10 的小数字通常只是「3 个候选」「2 个建议」这类叙述，放行。
        if number.isdigit() and 0 <= int(number) <= 10:
            continue
        return False

    for page in PAGE_RE.findall(text):
        if int(page) not in allowed_pages:
            return False
    return True


def validate_reply(text: str, evidence: dict) -> bool:
    """公开的证据闭包校验入口（P10 的 verify 节点复用它）。

    为什么只暴露这一个函数：Agent 需要「同一套规则」判断模型改写是否越界，
    但不该知道内部拆分了多少个私有校验器。证据结构可以整体传进来，
    校验器只认其中的 model/display_model/title/doc_title/page/数值字段。
    """
    return _valid_guide_reply(text, evidence)


def compose_guide_reply(*, message: str, result: dict, scenario: dict | None,
                        extras: list[str]) -> str | None:
    """把导购的结构化结果改写成自然中文；失败返回 None。

    参数：
        message   用户本轮原话（只作上下文，不允许直接复述成长篇）；
        result    ``guide._respond`` 已组装好的结果（约束/候选/放宽建议）；
        scenario  命中的场景信息（含偏好与出处）；
        extras    否定提示、多意图提示等必须保留的附加说明。

    返回值只包含模型改写后的正文；调用方负责追加 extras、置空
    next_question，避免重复追问。
    """
    constraints = result.get("constraints") or {}
    candidates = []
    for candidate in result.get("candidates") or []:
        candidates.append({
            "model": candidate.get("model"),
            "display_model": candidate.get("display_model"),
            "title": candidate.get("title"),
            "price": candidate.get("price"),
            "stock": candidate.get("stock"),
            "reasons": candidate.get("reasons") or [],
            "facts": [{
                "name": fact.get("name"),
                "value": fact.get("value"),
                "note": fact.get("note"),
                "source": fact.get("source"),
            } for fact in (candidate.get("facts") or [])],
        })

    # 只有「已经筛出候选、但用户没提预算」时才让模型补一句预算提问；
    # 无候选时重点是放宽建议，不能再追问。
    budget = constraints.get("budget") or {}
    has_budget = budget.get("max") is not None or budget.get("min") is not None
    ask_budget = bool(candidates) and not has_budget

    evidence = {
        "user_message": message,
        "constraints": constraints,
        "refused": bool(result.get("refused")),
        "candidates": candidates,
        "relaxations": result.get("relaxations") or [],
        "scenario": scenario,
        "extras": extras,
        "ask_budget": ask_budget,
        # trace 里带品类总量与命中数量，模型可以直接引用这些数字。
        "search_totals": [(entry.get("result") or {}) for entry in (result.get("trace") or [])],
    }
    try:
        raw = _chat(GUIDE_SYSTEM_PROMPT,
                    json.dumps(evidence, ensure_ascii=False, default=str),
                    json_mode=False, temperature=0.4,
                    max_tokens=400, timeout=25)
    except Exception:  # noqa: BLE001 - 生成层失败必须静默回退
        return None
    text = (raw or "").strip().strip('"').strip()
    return text if _valid_guide_reply(text, evidence) else None


def build_step_candidates(sources: list[dict], *, limit: int = 18) -> list[dict]:
    """把说明书片段切成候选步骤句，供模型挑选。

    与售后原来的严格过滤不同，这里放宽到「只要像一句操作描述」即可，
    让模型有机会从整段里挑出真正可执行的句子；是否采用仍由
    ``compose_aftersales_steps`` 的校验器决定。

    返回字段：id / text / doc_title / page / open_url。
    """
    candidates: list[dict] = []
    seen: set[str] = set()
    for source in sources:
        text = source.get("text") or ""
        # 句号、分号、问号、叹号都算句末；说明书常用问号列检查项。
        for raw_line in re.split(r"[\n。；;？?！!]+", text):
            line = raw_line.strip(" ·•●-—\t，,、：:；;")
            line = re.sub(r"^(?:[0-9]+[、.．)）]|[①-⑩]|答[:：])+", "", line).strip()
            if len(line) < 6 or len(line) > 120:
                continue
            key = line[:40]
            if key in seen:
                continue
            seen.add(key)
            candidates.append({
                "id": len(candidates) + 1,
                "text": line,
                "doc_title": source.get("doc_title"),
                "page": source.get("page"),
                "open_url": source.get("open_url") or source.get("source_url"),
            })
            if len(candidates) >= limit:
                return candidates
    return candidates


def _valid_step_text(text: str, original: str) -> bool:
    """校验单条模型改写步骤：长度、危险词、非操作句、数字来源。

    数字校验只拦「原文里没有的数字」；允许模型把「十分钟」写成「10 分钟」，
    但不允许凭空出现「等待 30 分钟」这种原文没有的时长。
    """
    text = (text or "").strip()
    if not 4 <= len(text) <= 70:
        return False
    if any(word in text for word in DANGEROUS_STEP_WORDS):
        return False
    if any(word in text for word in NON_STEP_WORDS):
        return False
    allowed_numbers = _numbers_in(original)
    for number in _numbers_in(text):
        if number in allowed_numbers:
            continue
        if number.isdigit() and 0 <= int(number) <= 10:
            continue
        return False
    return True


def compose_aftersales_steps(*, model: str, symptom: str,
                             sources: list[dict]) -> list[dict] | None:
    """让模型从说明书原文里挑步骤并改写；失败返回 None。

    参数：
        model    已确认的型号（提示词上下文）；
        symptom  用户描述的现象；
        sources  检索到的说明书片段。

    返回步骤结构与 ``aftersales._steps_from_sources`` 完全一致，
    额外带 ``rewritten=True`` 与 ``original_text``，便于前端提示
    「模型改写、出处可回查」以及事后审计。
    """
    candidates = build_step_candidates(sources)
    if not candidates:
        return None

    payload = {
        "model": model,
        "symptom": symptom,
        "candidates": [{"id": item["id"], "text": item["text"]} for item in candidates],
    }
    try:
        raw = _chat(AFTERSALES_STEP_PROMPT,
                    json.dumps(payload, ensure_ascii=False),
                    json_mode=True, temperature=0.1,
                    max_tokens=700, timeout=30)
        parsed = json.loads(_strip_fence(raw))
    except Exception:  # noqa: BLE001 - 调用失败或 JSON 非法都回退
        return None

    if not isinstance(parsed, dict) or not isinstance(parsed.get("steps"), list):
        return None

    by_id = {item["id"]: item for item in candidates}
    steps: list[dict] = []
    seen: set[str] = set()
    for item in parsed["steps"]:
        if not isinstance(item, dict):
            continue
        try:
            candidate_id = int(item.get("candidate_id"))
        except (TypeError, ValueError):
            continue
        candidate = by_id.get(candidate_id)
        text = (item.get("text") or "").strip()
        if candidate is None or not _valid_step_text(text, candidate["text"]):
            continue
        key = text[:40]
        if key in seen:
            continue
        seen.add(key)
        steps.append({
            "index": len(steps) + 1,
            "text": text,
            "kind": "instruction",
            "rewritten": True,
            "original_text": candidate["text"][:140],
            "source": {
                "doc_title": candidate.get("doc_title"),
                "page": candidate.get("page"),
                "open_url": candidate.get("open_url"),
            },
        })
        if len(steps) >= 3:
            break
    return steps or None
