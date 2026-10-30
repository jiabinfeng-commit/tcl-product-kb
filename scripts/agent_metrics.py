#!/usr/bin/env python3
"""P10 离线指标：用 20 条固定剧本算六个验收数字。

指标口径（docs/32 S5 要求）：
    任务成功率      整条剧本所有轮次都符合预期（工具序列 / 关键词 / 降级 / 暂停）
    工具选择准确率  有模型决策的轮次里，实际跑到的工具序列与剧本期望一致的比例
    无依据陈述率    发给用户的话里，无法在本轮证据域里溯源的占比（目标 0）
    平均步数        turn.end 里 steps 的均值（6 步预算是否够用的直接证据）
    降级率          degraded=true 的轮次占比（表达层质量信号）
    P95 延迟        每轮 turn.end 的 latency_ms 的 95 分位

⚠️ 口径必须说清楚：
    这里用的是脚本化假模型，**不含真实模型耗时**，所以 P95 只反映图、工具与
    校验的开销（数量级在几十到几百毫秒）。真实模型的端到端延迟另见
    docs/33 里的实测记录（8.5–14.7 秒，瓶颈在模型本身，不在本图）。

为什么「无依据陈述率」要重新算一遍：
    管线内的 verify 已经拦过一道，但拦截失败会降级到模板回答；模板回答是
    另一种「有依据」。这里用最终正文 + 本轮完整观测再核一次，衡量的是
    「用户真正看到的那句话」是否可溯源，而不是「模型第一版写得怎么样」。

跑法：
    PYTHONPATH=src python3 scripts/agent_metrics.py            # 人读版
    PYTHONPATH=src python3 scripts/agent_metrics.py --json     # 机读版（报告用）
退出码：0 表示任务成功率 100% 且无依据陈述率为 0，否则 1。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
for extra in (PROJECT_ROOT / "src", PROJECT_ROOT / "scripts"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from agent_fixtures import payload_of, run_scenario  # noqa: E402
from agent_scenarios import SCENARIOS, scenario_ids  # noqa: E402

from tclkb.agent import events  # noqa: E402
from tclkb.agent.verify import verify_answer  # noqa: E402

# 这两个工具的答复本身就是模板句，图里走 direct → END，不经过证据闭包校验。
TEMPLATE_TOOLS = {"ask_user", "escalate_to_human"}


def executed_tools(items: list) -> list[str]:
    """实际跑到的工具名序列（以 tool.result 为准，而不是模型打算调什么）。

    为什么不用 tool.call：循环守卫会在「同一工具同一参数」的第二次调用
    执行前就拦下，计划里有、执行里没有；用计划计数会把守卫的功劳算丢。
    """
    return [payload.get("tool") or "" for payload in payload_of(items, events.TOOL_RESULT)]


def check_turn(result: dict) -> list[str]:
    """校验一轮是否符合剧本期望，返回不合格原因（空列表 = 通过）。"""
    item, items = result["turn"], result["events"]
    reasons: list[str] = []

    # 工具序列只对「有模型决策」的轮次断言：确认/取消/守卫轮由节点决定，
    # 不由模型选工具，拿它们比工具序列没有意义。
    if item["decide"] and executed_tools(items) != item["tools"]:
        reasons.append(f"工具序列 {executed_tools(items)} != 期望 {item['tools']}")

    finals = payload_of(items, events.ANSWER_FINAL)
    if not finals:
        reasons.append("没有 answer.final")
        return reasons
    final = finals[-1]

    if bool(final.get("degraded")) != bool(item["degraded"]):
        reasons.append(f"degraded={final.get('degraded')} != 期望 {item['degraded']}")

    if bool(payload_of(items, events.CONFIRM_REQUEST)) != bool(item["pauses"]):
        reasons.append(f"确认闸门 pauses={bool(payload_of(items, events.CONFIRM_REQUEST))}"
                       f" != 期望 {item['pauses']}")

    text = str(final.get("text") or "")
    if not text.strip():
        reasons.append("正文为空")
    for keyword in item["answer_has"]:
        if keyword not in text:
            reasons.append(f"正文缺少关键词「{keyword}」")
    return reasons


def unsupported_answers(result: dict) -> int:
    """本轮「最终正文」里无法溯源的条数（0 或 1）。

    以下两种正文不参与统计，因为它们不是表达模型的自由发挥：
        · 红线转人工（compose="handoff"）：固定话术；
        · ask_user / escalate_to_human 的答复：工具直接给出的模板句，
          图中走 direct → END，本来就不经过 verify（问句里没有证据可引用）。
    把这两类算进来只会让「无依据陈述率」虚高，掩盖真正要看的东西。
    """
    final = (payload_of(result["events"], events.ANSWER_FINAL) or [{}])[-1]
    text = str(final.get("text") or "")
    if not text:
        return 0
    if final.get("compose") == "handoff":
        return 0
    if set(executed_tools(result["events"])) & TEMPLATE_TOOLS:
        return 0
    # 统一按 guide 域复核：这里只关心「型号 / 数字 / 页码能否溯源」，
    # 售后域多出来的那条「危险动作词」规则由管线自己的 verify 负责。
    ok, _reason = verify_answer(text, result["observations"])
    return 0 if ok else 1


def percentile(values: list[float], ratio: float) -> float:
    """线性插值分位数；空列表返回 0，避免除零。"""
    if not values:
        return 0.0
    ordered = sorted(values)
    position = (len(ordered) - 1) * ratio
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def analyze(verbose: bool = True) -> dict:
    """跑完所有剧本并汇总指标（json 模式直接拿这个 dict）。"""
    rows: list[dict] = []
    total_turns = 0
    decided_turns = 0
    matched_turns = 0
    turns_with_tools = 0
    unsupported = 0
    steps: list[int] = []
    latencies: list[float] = []
    degraded_turns = 0
    succeeded = 0

    for scenario in SCENARIOS:
        result = run_scenario(scenario)
        scenario_ok = True
        for turn_result in result["turns"]:
            total_turns += 1
            reasons = check_turn(turn_result)
            if reasons:
                scenario_ok = False
            # 工具选择准确率：只统计有模型决策的轮次。
            if turn_result["turn"]["decide"]:
                decided_turns += 1
                if not any(reason.startswith("工具序列") for reason in reasons):
                    matched_turns += 1
            if executed_tools(turn_result["events"]):
                turns_with_tools += 1
            unsupported += unsupported_answers(turn_result)
            end = (payload_of(turn_result["events"], events.TURN_END) or [{"steps": 0, "latency_ms": 0}])[-1]
            steps.append(int(end.get("steps") or 0))
            latencies.append(float(turn_result["latency_ms"] or 0))
            final = (payload_of(turn_result["events"], events.ANSWER_FINAL) or [{}])[-1]
            if final.get("degraded"):
                degraded_turns += 1
            if reasons and verbose:
                for reason in reasons:
                    print(f"  ✘ {scenario['id']} / {turn_result['turn']['user']}：{reason}")
        succeeded += 1 if scenario_ok else 0
        rows.append({"id": scenario["id"], "note": scenario["note"], "ok": scenario_ok})

    metrics = {
        "剧本数": len(SCENARIOS),
        "任务成功率": round(succeeded / max(len(SCENARIOS), 1), 4),
        "工具选择准确率": round(matched_turns / max(decided_turns, 1), 4),
        "无依据陈述率": round(unsupported / max(total_turns, 1), 4),
        "平均步数": round(sum(steps) / max(len(steps), 1), 2),
        "降级率": round(degraded_turns / max(total_turns, 1), 4),
        "P95延迟ms": round(percentile(latencies, 0.95)),
        "轮次数": total_turns,
        "有工具轮次": turns_with_tools,
        "剧本": rows,
    }
    if verbose:
        print("\n剧本明细：")
        for row in rows:
            print(f"  {'✔' if row['ok'] else '✘'} {row['id']:<32} {row['note']}")
    return metrics


def main(argv: list[str]) -> int:
    """入口：--json 输出机器可读结果，否则打印人读版指标表。"""
    metrics = analyze(verbose="--json" not in argv)
    if "--json" in argv:
        print(json.dumps(metrics, ensure_ascii=False, indent=2))
    else:
        print("\n指标：")
        for key, value in metrics.items():
            if key == "剧本":
                continue
            print(f"  {key:<10} {value}")

    # 门禁：成功率和无依据陈述率是硬指标，其余只报告不拦截。
    ok = metrics["任务成功率"] == 1.0 and metrics["无依据陈述率"] == 0.0
    print("\n✔ 指标达标" if ok else "\n✘ 指标未达标")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
