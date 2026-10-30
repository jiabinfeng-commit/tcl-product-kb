"""文本 → token 的粗略估算，只用于界面上「预计还要处理多少」的提示。

**不参与任何限流或拦截**：向量调用不再有额度门槛，这里算出来的数字
只用于展示，算大了算小了都不会阻止任何一次请求。
"""
from __future__ import annotations


def estimate_tokens(texts: list[str]) -> int:
    """按 UTF-8 字节数 + 每段 16 的固定开销估算。

    刻意取保守（偏大）口径：中文一个字 3 字节，所以这个数明显高于真实
    token 数。它只用来给用户一个量级感，不作为计费或配额依据。
    """
    if not all(isinstance(text, str) for text in texts):
        raise ValueError("向量输入必须为文本列表")
    return sum(len(text.encode("utf-8")) + 16 for text in texts)
