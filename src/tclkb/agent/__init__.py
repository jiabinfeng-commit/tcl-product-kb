"""P10 Agent：模型驱动的工具循环（LangGraph）。

三层职责，各自独立可测：

    协议层  tools.py   —— 把 shop/toolkit 包装成带统一信封的 LangChain 工具
    决策层  graph.py   —— router → plan ⇄ tools → compose → verify 的图
    表达层  verify.py  —— 证据闭包：正文里的每个型号/数字/页码都要有出处

``runtime.py`` 负责把上面三层接到 HTTP/SSE 与 ``conv_*`` 投影上。
设计依据见 docs/00-架构总览.md §4.5 与 docs/Agent代码导读.md。
"""

from .runtime import AgentRuntime, get_runtime  # noqa: F401  - 对外只暴露运行时入口
