"""兼容层开关：把已由 Agent 取代的旧接口在生产环境关掉。

背景（docs/04 §0）：P10 把对话编排统一到 ``/api/shop/agent``，但旧接口
为了回归脚本与深链一直保留。保留意味着两套编排同时对外可用，行为容易
分叉。这里用一个配置开关把它们收敛成「默认兼容、生产关闭」：

    legacy_api_enabled: true   本地开发与离线回归（旧脚本依赖）
    legacy_api_enabled: false  容器/生产部署；旧接口返回 410 Gone

为什么用 410 而不是 404：410 明确表示「资源曾经存在、现已永久下线」，
排查时不会和「路径拼错」混在一起。
"""

from __future__ import annotations

from fastapi import HTTPException


def require_legacy() -> None:
    """FastAPI 依赖：兼容层关闭时直接返回 410。"""
    from ..config.loader import load_settings

    try:
        enabled = bool(getattr(load_settings(), "legacy_api_enabled", True))
    except Exception:  # noqa: BLE001 - 配置读取失败时按兼容优先，避免误伤旧脚本
        enabled = True
    if not enabled:
        raise HTTPException(
            410,
            "该接口已下线，请使用 /api/shop/agent；如需旧回归脚本，"
            "在配置中打开 legacy_api_enabled",
        )
