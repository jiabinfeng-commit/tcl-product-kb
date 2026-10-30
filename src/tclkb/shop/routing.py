"""三流分派：购物 / 售后 / 问答（P6）。

为什么不直接改 ``serve/router.py``
----------------------------------
``serve/router.py`` 的 ``route()`` 是 P0–P3 的意图路由，已有 19 题回归锁着。
P6 需要新增一条售后分支，但 docs/23 §6.1 明确要求「新增分支，不改原有判断」。
所以这里做一层**外层分派**：

    ① 命中售后信号（含红线词）→ aftersales；
    ② 否则交给原有 route()：param_query / compare → shopping，
       doc_qa / unclear → qa。

原有 ``route()`` 的输入输出与判定顺序一字未动，导购回归不受影响。
"""

from __future__ import annotations


def classify(message: str) -> dict:
    """判断一句话属于哪个流。

    返回：
        stream  shopping / aftersales / qa
        intent  具体意图：aftersales 或原有 route() 的 intent
        reason  判定依据（中文，便于排查）
    """
    from .aftersales import redline_hit, is_aftersales_question

    reason = redline_hit(message)
    if reason:
        return {"stream": "aftersales", "intent": "aftersales",
                "reason": f"命中红线词「{reason['word']}」（{reason['label']}）"}
    if is_aftersales_question(message):
        return {"stream": "aftersales", "intent": "aftersales",
                "reason": "命中售后/故障信号"}

    # 延迟导入：serve.router 会加载品类配置，避免模块导入期就付出成本。
    from ..serve.router import route
    routed = route(message)
    stream = "shopping" if routed.intent in {"param_query", "compare"} else "qa"
    return {"stream": stream, "intent": routed.intent,
            "reason": routed.reason or "沿用原意图路由结果"}
