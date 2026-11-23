"""模型工厂：把 settings.yaml 的配置变成一个 LangChain ChatModel。

为什么单独一个文件
------------------
`router`/`plan` 用「决策模型」，`compose` 用「表达模型」，两者可以不同
（docs/31 §12 的后手：决策用贵的、表达用便宜的）。图在构造时拿到两个
实例就行，不需要知道它们从哪来；离线测试也能直接注入假模型。

两条实测约束（docs/31 §12）：
    · 推理型模型会先流 reasoning_content，`max_tokens` 不能给太小；
    · reasoning 内容不外流，所以这里不把它塞进 additional_kwargs 再往下传。
"""

from __future__ import annotations

from langchain_core.language_models import BaseChatModel


def build_chat_model(name: str = "", *, temperature: float = 0.1,
                     max_tokens: int = 1200, timeout: float | None = None) -> BaseChatModel:
    """按配置构造一个 OpenAI 兼容的对话模型。

    参数：
        name         模型名；空串表示沿用 models.generator.name
        temperature  0.1：这条链路要的是事实性，不是创作
        max_tokens   单次上限；推理模型会先吃 reasoning，别给太小
        timeout      覆盖配置里的超时（秒），None 表示用配置值

    安全：API key 只从环境变量读（llm.LLMConfig.api_key），这里不打印、不落盘。
    """
    from langchain_openai import ChatOpenAI

    from ..serve import llm

    cfg = llm.LLMConfig.from_settings()
    return ChatOpenAI(
        model=name or cfg.model,
        base_url=cfg.base_url,
        api_key=cfg.api_key(),   # 只读环境变量；异常时由 llm 层给出明确提示
        temperature=temperature,
        max_tokens=max_tokens,
        timeout=timeout or cfg.timeout,
        # DeepSeek 与 OpenAI 的 chat/completions 兼容；关掉流式，由 compose 节点
        # 统一缓冲后再发给前端（先校验后发送，见 docs/31 §10）。
        streaming=False,
        # 不做自动重试：单次调用偶发慢时，重试会把该轮延迟直接翻倍，
        # 把 P95 推到 10 秒以上。失败交给图里的 fallback，用户仍能拿到
        # 一句正确但机械的回答（degraded=true），比干等更可控。
        max_retries=0,
    )
