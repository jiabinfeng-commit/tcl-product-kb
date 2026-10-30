"""证据闭包：判断模型写的正文能不能发给用户（docs/31 §8）。

这是整个改造里最不能妥协的一层。模型负责让回答自然，但回答里的每个
型号、数字、页码都必须能在本轮工具输出里找到，否则就重写，再不行降级
到确定性管线（模板回答，事实一定对，只是读起来机械）。

复用的规则来自 ``shop/narrative.py``：型号白名单、数字来源、页码真实性、
承诺词。这里只额外加两条 Agent 专属：
    · 售后域的回复不得出现危险动作词；
    · 正文必须是「一段话」，不能把 JSON 或思考过程漏给用户。
"""

from __future__ import annotations

import re

from ..shop import narrative

# 售后回复里不允许出现的动作词：与 narrative 的危险词表保持一致，
# 这里再挡一次是因为 Agent 的正文可能不是「步骤」而是整段解释。
DANGEROUS_WORDS = narrative.DANGEROUS_STEP_WORDS

# 模型偶尔会把 JSON 或工具调用痕迹写进正文，这类内容一律判不合格。
LEAK_PATTERNS = (
    re.compile(r"^\s*\{.*\}\s*$", re.S),          # 整段就是 JSON
    re.compile(r"```"),                            # Markdown 代码围栏
    re.compile(r"tool_call|function_call|search_products\("),  # 工具调用痕迹
)

# 最短正文长度：太短的回复通常是「好的」「稍等」，没有信息量。
MIN_CHARS = 8


def evidence_payload(observations: list[dict]) -> dict:
    """把本轮观测包成 narrative 校验器认得的证据结构。

    为什么整体塞进一个 key：校验器是递归遍历的，它只关心出现的
    model/title/doc_title/page 与数值，不需要知道数据来自哪个工具。
    ``observations`` 里同时保留了 data（事实）与 evidence（出处）。
    """
    return {"observations": observations}


def verify_answer(text: str, observations: list[dict], *,
                  domain: str = "guide") -> tuple[bool, str]:
    """校验一段正文，返回 (是否通过, 失败原因)。

    失败原因是给模型看的反馈，必须具体（「数字 4999 没有出处」），
    只说「不合格」它改不动。
    """
    reply = (text or "").strip()
    if len(reply) < MIN_CHARS:
        return False, "回复过短或为空"

    for pattern in LEAK_PATTERNS:
        if pattern.search(reply):
            return False, "回复里混入了 JSON / 代码块 / 工具调用痕迹"

    if domain == "service" and any(word in reply for word in DANGEROUS_WORDS):
        return False, "回复包含拆机/电路/制冷剂/燃气等危险动作，必须转人工"

    # 承诺词单独判断一次，给出比 narrative 更明确的原因。
    for word in narrative.FORBIDDEN_CLAIMS:
        if word in reply:
            return False, f"出现承诺词「{word}」"

    payload = evidence_payload(observations)
    if not narrative.validate_reply(reply, payload):
        return False, ("型号、数字或页码无法在本轮工具输出里溯源"
                       "（只能引用工具返回过的值与页码，0–10 的小数字除外）")
    return True, ""


def collect_final_evidence(observations: list[dict], limit: int = 12) -> list[dict]:
    """汇总给前端渲染「依据」卡片的证据条目。

    去重键用 (doc_title, page, model, value)：同一个参数在多个候选里
    重复出现时只保留一条，避免卡片刷屏。``limit`` 截断是展示考虑，
    不影响校验（校验用的是完整 observations）。
    """
    seen: set[tuple] = set()
    items: list[dict] = []
    for observation in observations:
        for item in observation.get("evidence") or []:
            key = (item.get("kind"), item.get("doc_title"), item.get("page"),
                   item.get("model"), item.get("value"))
            if key in seen:
                continue
            seen.add(key)
            items.append(item)
            if len(items) >= limit:
                return items
    return items
