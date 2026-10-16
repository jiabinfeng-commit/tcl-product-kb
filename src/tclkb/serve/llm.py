"""
LLM 客户端封装（OpenAI 兼容协议）。

为什么包一层而不直接用 openai 库
------------------------------
1. **换模型不用改业务代码**：GLM / Qwen / DeepSeek 都是 OpenAI 兼容协议，
   只改 base_url + model 两个配置
2. **统一错误处理**：超时、限流、空响应要有明确行为，不能把异常抛给前端
3. **可测**：业务代码依赖这个接口，测试时能替换成假实现

安全
----
API key **只从环境变量读**，不写进代码、不写进配置文件。
本地开发放 .env（已 gitignore），生产用 secrets 管理。
"""

from __future__ import annotations

import os
from dataclasses import dataclass

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))


def load_env() -> int:
    """从 .env 读环境变量（复用 storage/pg.py 的逻辑，避免两套）。"""
    from ..storage.pg import load_env as _load
    return _load()


@dataclass(slots=True)
class LLMConfig:
    base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    model: str = "glm-5"
    api_key_env: str = "DASHSCOPE_API_KEY"
    temperature: float = 0.1          # 低温度：要的是事实性回答，不是创作
    max_tokens: int = 1200
    timeout: float = 60.0

    @classmethod
    def from_settings(cls) -> "LLMConfig":
        """在线生成模型统一读取配置；配置只保存密钥的环境变量名。"""
        from ..config.loader import load_settings
        model = load_settings().models.generator
        if model.provider != "cloud":
            raise RuntimeError("生成模型尚未启用云端配置")
        return cls(base_url=model.base_url, model=model.name,
                   api_key_env=model.api_key_env, timeout=model.timeout)

    def api_key(self) -> str:
        load_env()
        key = os.environ.get(self.api_key_env, "")
        if not key:
            raise RuntimeError(
                f"环境变量 {self.api_key_env} 未设置。\n"
                f"本地开发：在项目根 .env 里写 {self.api_key_env}=<你的key>"
            )
        return key


class LLMError(RuntimeError):
    """LLM 调用失败。区分"没配 key"和"调用出错"，两者处理方式不同。"""


def chat(system: str, user: str, cfg: LLMConfig | None = None,
         json_mode: bool = False) -> str:
    """一次对话补全。返回文本；失败抛 LLMError。

    ⚠️ temperature 默认 0.1：这个项目的问答要的是**事实性**，
       高温会让模型"创作"出不存在的参数值。
    """
    cfg = cfg or LLMConfig.from_settings()
    try:
        from openai import OpenAI
    except ImportError as e:  # pragma: no cover
        raise LLMError("需要 openai 包：pip install openai") from e

    client = OpenAI(api_key=cfg.api_key(), base_url=cfg.base_url,
                    timeout=cfg.timeout)
    kwargs: dict = {
        "model": cfg.model,
        "temperature": cfg.temperature,
        "max_tokens": cfg.max_tokens,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    }
    if json_mode:
        kwargs["response_format"] = {"type": "json_object"}

    try:
        resp = client.chat.completions.create(**kwargs)
    except Exception as e:  # noqa: BLE001
        raise LLMError(f"LLM 调用失败：{type(e).__name__}: {e}") from e

    if not resp.choices or not resp.choices[0].message.content:
        raise LLMError("LLM 返回空内容")
    return resp.choices[0].message.content.strip()
