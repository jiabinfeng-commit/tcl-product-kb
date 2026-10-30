"""多意图识别（P4）：不拆分，只提示被忽略的第二意图。

决策（docs/23 §4.5）
--------------------
一句话只处理一个意图，优先级：参数查询 > 型号对比 > 资料问答。
本期不做意图切分器 + 多工具串行 + 回复合并——那会把 P4 的工期全部吃掉，
而收益只是「少打一次字」。被忽略的意图在回复末尾追加一句提示，
让用户决定要不要单独问。

识别策略刻意保守：只有连接词后面出现明确的第二意图标记才算，
避免把「有货吗，还有预算 3000」这类补充条件误判成多意图。
"""

from __future__ import annotations

import re

# 连接词：用户用它们把两个诉求拼在一句话里。
SEPARATORS = ("还有", "另外", "顺便", "以及", "同时")

# 第二意图的标记词。只做提示，不做真正的意图分类。
INTENT_MARKERS = (
    "哪个好", "哪个更好", "对比", "比较", "区别", "差别",   # 对比
    "怎么", "为什么", "故障", "说明书", "支持", "能不能", "是否",  # 资料/参数
    "多少钱", "价格", "有货", "库存",
)


def analyze(message: str) -> dict | None:
    """识别一句话里的第二意图。

    返回 ``{"primary": 第一段, "ignored": 第二段, "note": 提示语}``；
    没有第二意图时返回 None。

    只取第一个连接词；多段拼接仍然只提示一段，避免回复越来越长。
    """
    text = (message or "").strip()
    if not text:
        return None
    for separator in SEPARATORS:
        index = text.find(separator)
        if index <= 0:
            continue
        first = text[:index].strip(" ，,。；;")
        second = text[index + len(separator):].strip(" ，,。；;")
        if not first or not second:
            continue
        # 第二段必须带明确意图标记，否则更像补充条件，不提示。
        if not any(marker in second for marker in INTENT_MARKERS):
            continue
        # 去掉过长的尾巴，提示语只展示前 30 个字。
        short = re.sub(r"\s+", " ", second)[:30]
        return {
            "primary": first,
            "ignored": second,
            "note": f"你还问了『{short}』，需要我单独回答吗？",
        }
    return None
