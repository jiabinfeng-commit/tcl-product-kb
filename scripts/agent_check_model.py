#!/usr/bin/env python3
"""M0 前置校验：确认当前生成模型支持「工具调用」与「流式输出」。

为什么必须有这个脚本
------------------
LangGraph 的 agent 模式依赖模型返回结构化的 ``tool_calls``（而不是把
工具名写进正文）。如果当前模型只支持纯文本补全，整条编排链路在 M1
第一步就会卡住，而且报错会很隐蔽（模型「假装」调用了工具）。
所以把这条能力做成一个可重复执行的检查：换模型、换 base_url 之后先跑它。

检查项（每项都是真实网络调用，会消耗少量 token）：
    ① 普通补全：确认 base_url / key / model 三者可用；
    ② 流式输出：确认能拿到增量正文 chunk（M1 的体验基础）。注意当前模型
       是推理型：先流 ``reasoning_content``，再流 ``content``；token 预算给
       小了推理会把额度吃光，正文一个 chunk 都没有（实测最大坑）；
    ③ 工具调用：给出一个最小工具 schema，确认模型返回 tool_calls，
       且参数能被 JSON 解析、字段名与 schema 一致。

跑法：
    /Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3 \
        scripts/agent_check_model.py

退出码：0 = 三项全部通过；1 = 有检查项失败（失败原因会逐条打印）。
安全：只从环境变量读 key，任何输出都不包含 key 本身。
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from tclkb.serve.llm import LLMConfig, load_env  # noqa: E402

# 用于验证工具调用的最小 schema。
# 选「查商品」而不是「查天气」，是因为参数类型（字符串 + 数值上限）
# 与项目真实工具一致；模型能正确填出这两个字段，说明参数生成可用。
SEARCH_PRODUCTS_TOOL = {
    "type": "function",
    "function": {
        "name": "search_products",
        "description": "按品类和价格上限查询在售商品。",
        "parameters": {
            "type": "object",
            "properties": {
                "category": {
                    "type": "string",
                    "description": "品类 id，例如 tv、fridge、washer",
                },
                "max_price": {
                    "type": "number",
                    "description": "价格上限，单位元；用户没提就不传",
                },
            },
            "required": ["category"],
        },
    },
}

# 触发工具调用的问题：明确给了品类和预算，模型应当直接调工具而不是反问。
TOOL_PROMPT = "帮我找一台 5000 元以内的电视。"


def build_client():
    """按配置创建 OpenAI 兼容客户端，返回 (client, config)。

    为什么要单独包一层：三项检查共用同一个客户端与超时；
    同时把「配置从哪来」集中在一处，换模型时只改 settings.yaml。
    """
    from openai import OpenAI

    cfg = LLMConfig.from_settings()
    client = OpenAI(api_key=cfg.api_key(), base_url=cfg.base_url,
                    timeout=cfg.timeout)
    return client, cfg


def check_plain(client, cfg) -> tuple[bool, str]:
    """① 普通补全：确认接口可达，且返回非空文本。

    返回 (是否通过, 说明文本)。说明文本里只放模型名、耗时和长度，
    不放请求内容与密钥。
    """
    started = time.monotonic()
    try:
        resp = client.chat.completions.create(
            model=cfg.model,
            temperature=0,
            max_tokens=32,
            messages=[{"role": "user", "content": "只回复两个字：收到"}],
        )
    except Exception as e:  # noqa: BLE001
        return False, f"调用失败：{type(e).__name__}: {e}"
    cost = time.monotonic() - started
    text = (resp.choices[0].message.content or "").strip() if resp.choices else ""
    if not text:
        return False, "返回空内容"
    return True, f"{cfg.model} 返回 {len(text)} 字，耗时 {cost:.2f}s"


def check_stream(client, cfg) -> tuple[bool, str]:
    """② 流式输出：确认服务端支持 stream=True，且能收到多个增量「正文」chunk。

    判定只看 ``delta.content``，不把 ``reasoning_content`` 算作正文：
    推理内容在 M1 里会映射成「思考中」状态，不能当答案流给用户。
    因此 max_tokens 必须给足（300），否则推理会先把额度吃光，
    正文 chunk 数为 0 —— 之前就是这样误判成「不支持流式」的。

    只统计 chunk 数量与首字延迟，不拼接完整文本——
    这里验证的是「通道是否可用」，内容正确性由真实回归负责。
    """
    started = time.monotonic()
    first_at = None
    content_chunks = 0
    reasoning_chunks = 0
    try:
        stream = client.chat.completions.create(
            model=cfg.model,
            temperature=0,
            max_tokens=300,
            stream=True,
            messages=[{"role": "user", "content": "用一句话介绍你自己"}],
        )
        for chunk in stream:
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta
            if getattr(delta, "reasoning_content", None):
                reasoning_chunks += 1
            if getattr(delta, "content", None):
                content_chunks += 1
                if first_at is None:
                    first_at = time.monotonic() - started
    except Exception as e:  # noqa: BLE001
        return False, f"流式调用失败：{type(e).__name__}: {e}"
    if content_chunks < 2:
        return False, (f"正文只有 {content_chunks} 个增量 chunk"
                       f"（推理 chunk {reasoning_chunks} 个），不像真正的流式输出")
    return True, (f"正文首字 {first_at:.2f}s，正文 {content_chunks} 个 chunk，"
                  f"推理 {reasoning_chunks} 个 chunk")


def check_tool_call(client, cfg) -> tuple[bool, str]:
    """③ 工具调用：确认模型返回结构化 tool_calls，且参数可解析。

    判定标准（三条都要满足）：
        - 有 tool_calls，且函数名等于我们注册的名字；
        - arguments 是合法 JSON；
        - 必填字段 category 存在（取值不做强校验，允许中文/别名）。

    失败时给出具体是哪一条不满足，便于判断是模型能力问题还是 prompt 问题。
    """
    try:
        resp = client.chat.completions.create(
            model=cfg.model,
            temperature=0,
            tools=[SEARCH_PRODUCTS_TOOL],
            tool_choice="auto",
            messages=[{"role": "user", "content": TOOL_PROMPT}],
        )
    except Exception as e:  # noqa: BLE001
        return False, f"工具调用请求失败：{type(e).__name__}: {e}"
    if not resp.choices:
        return False, "没有返回 choices"
    message = resp.choices[0].message
    calls = getattr(message, "tool_calls", None) or []
    if not calls:
        preview = (message.content or "")[:60].replace("\n", " ")
        return False, f"模型未返回 tool_calls，正文是：{preview}"
    call = calls[0]
    name = getattr(call.function, "name", "")
    if name != "search_products":
        return False, f"工具名不符：期望 search_products，实际 {name}"
    try:
        args = json.loads(call.function.arguments or "{}")
    except json.JSONDecodeError as e:
        return False, f"arguments 不是合法 JSON：{e}"
    if "category" not in args:
        return False, f"缺少必填字段 category，实际参数：{args}"
    return True, f"调用 {name}，参数 {args}"


def main() -> int:
    """依次执行三项检查，打印汇总，返回进程退出码。"""
    load_env()
    try:
        client, cfg = build_client()
    except Exception as e:  # noqa: BLE001
        print(f"[FAIL] 配置加载失败：{type(e).__name__}: {e}")
        return 1

    print(f"模型：{cfg.model}    地址：{cfg.base_url}")
    checks = [
        ("普通补全", check_plain),
        ("流式输出", check_stream),
        ("工具调用", check_tool_call),
    ]
    failed = 0
    for index, (label, func) in enumerate(checks, start=1):
        ok, detail = func(client, cfg)
        mark = "PASS" if ok else "FAIL"
        print(f"[{mark}] {index}. {label}：{detail}")
        if not ok:
            failed += 1

    if failed:
        print(f"\n结论：{failed} 项未通过，当前模型不能直接用于工具循环。")
        return 1
    print("\n结论：三项全部通过，模型可用于 LangGraph 工具循环。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
