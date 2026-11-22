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
    PYTHONPATH=src python3 scripts/agent_metrics.py            # 离线（check_all 用）
    PYTHONPATH=src python3 scripts/agent_metrics.py --live     # 真实模型（`# 需联网+key`）
    PYTHONPATH=src python3 scripts/agent_metrics.py --json     # 机读版（报告用）

    # 定期真实模型评测：结果落盘并卡 P95，可放进 cron
    PYTHONPATH=src python3 scripts/agent_metrics.py --live \
        --out data/reports/agent_live_$(date +%F).json --max-p95-ms 8000
退出码：0 表示任务成功率 100% 且无依据陈述率为 0（加了 --max-p95-ms 时还要 P95 不超限），否则 1；缺少 API key 时 --live 返回 2。

⚠️ 两种模式的数字不能混着引用：
    离线（默认）证明「图、工具、校验、预算」这些确定性部分是好的；
    `--live` 证明「模型自己选得对不对」，它才代表用户体验，但会有波动。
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

    # 工具执行必须成功：只比工具名，会把 select_candidate 返回 not_found 的轮次
    # 算成通过（用户拿到的是一句敷衍话，指标却是 100%）。
    # 事件里只有 ok，错误码要从本轮观测里按 call_id 对回来。
    # 「预期内查不到」（拒答剧本）由剧本显式标记，不能算故障。
    error_by_call = {obs.get("call_id"): (obs.get("error") or {}).get("code")
                     for obs in result.get("observations") or []}
    failed_tools = [payload.get("tool") for payload in payload_of(items, events.TOOL_RESULT)
                    if not payload.get("ok")
                    and not (item.get("allow_not_found")
                             and error_by_call.get(payload.get("id")) == "not_found")]
    if failed_tools:
        reasons.append(f"工具失败 {failed_tools}（返回 ok=false）")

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


def unsupported_answers(result: dict) -> tuple[int, str]:
    """本轮「最终正文」里无法溯源的条数（0 或 1）与原因。

    以下两种正文不参与统计，因为它们不是表达模型的自由发挥：
        · 红线转人工（compose="handoff"）：固定话术；
        · ask_user / escalate_to_human 的答复：工具直接给出的模板句，
          图中走 direct → END，本来就不经过 verify（问句里没有证据可引用）。
    把这两类算进来只会让「无依据陈述率」虚高，掩盖真正要看的东西。

    返回原因的用处：真实模型评测里必须能一眼看出「哪句话、哪个数字」没过，
    否则 16% 这个数字没法改。
    """
    final = (payload_of(result["events"], events.ANSWER_FINAL) or [{}])[-1]
    text = str(final.get("text") or "")
    if not text:
        return 0, ""
    if final.get("compose") == "handoff":
        return 0, ""
    if set(executed_tools(result["events"])) & TEMPLATE_TOOLS:
        return 0, ""
    # 用「本轮结束时的完整证据域」而不是本轮增量：恢复的一轮（确认/取消）
    # 状态是延续的，上一轮查到的设备/商品仍在证据范围内，拿增量去校验会把
    # 合法引用误判成编造（真实踩过：恢复轮的无依据陈述全部是误报）。
    # 统一按 guide 域复核：这里只关心「型号 / 数字 / 页码能否溯源」，
    # 售后域多出来的那条「危险动作词」规则由管线自己的 verify 负责。
    ok, reason = verify_answer(text, result.get("observations_all") or result["observations"])
    return (0, "") if ok else (1, f"{reason}｜正文：{text[:90]}")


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
            unsupported += unsupported_answers(turn_result)[0]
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


def expectations_of(turn: dict) -> tuple[str | None, set[str]]:
    """从剧本里读出「期望域」与「期望工具集合」。

    真实模型评测不能要求它和剧本一字不差——同一个问题可以有多种正确解法
    （先列设备再查保修，或直接按型号查保修）。所以：
        · 域：必须对上（进错域意味着挂错了工具组）；
        · 工具：实际调用必须是期望集合的**超集**（多做一次只读查询不算错，
          少做就说明这条回答没有依据）。
    """
    domain: str | None = None
    tools: set[str] = set()
    for message in turn["decide"]:
        calls = getattr(message, "tool_calls", None) or []
        if calls:
            tools.update(str(call.get("name") or "") for call in calls)
            continue
        try:
            payload = json.loads(str(message.content or ""))
        except Exception:  # noqa: BLE001 - 不是 JSON 的剧本内容直接忽略
            continue
        if isinstance(payload, dict) and payload.get("domain"):
            domain = str(payload["domain"])
    return domain, tools


def analyze_live(verbose: bool = True) -> dict:
    """用**真实模型**跑同一批剧本，算「模型行不行」的那几个数。

    与 `analyze()` 的区别（口径必须说清楚）：
        · 不注入剧本模型，走 `get_runtime()` 的真实决策/表达模型；
        · 工具序列用「超集」判定，不要求与剧本一字不差；
        · 关键词命中、降级都只报告不判失败（真实模型的措辞本来就不同）；
        · 延迟是**真实端到端**，可以直接和 8s 目标比。

    副作用：会在库里创建会话，加购/报修剧本会真的往演示购物车和工单表写数据
    （这正是要验的路径），跑完不需要清理，演示环境本来就是这么用的。
    """
    from tclkb.agent.runtime import get_runtime

    runtime = get_runtime()
    rows: list[dict] = []
    # 只留下没过的轮次（正文 + 本轮完整观测），落到 /tmp 供事后诊断。
    # 为什么需要它：正文里哪句话没过校验只有观测能回答，而重跑一次真实模型
    # 要三分钟、还有随机性；把失败现场存下来，改提示词/校验时可以直接回看。
    failures: list[dict] = []
    total_turns = 0
    domains_checked = domains_ok = 0
    tools_checked = tools_ok = 0
    keywords_checked = keywords_hit = 0
    pause_checked = pause_ok = 0
    unsupported = 0
    degraded_turns = 0
    succeeded = 0
    steps: list[int] = []
    latencies: list[float] = []

    for scenario in SCENARIOS:
        result = run_scenario(scenario, runtime=runtime)
        scenario_ok = True
        for turn_result in result["turns"]:
            total_turns += 1
            item = turn_result["turn"]
            items = turn_result["events"]
            final = (payload_of(items, events.ANSWER_FINAL) or [{}])[-1]
            text = str(final.get("text") or "")
            reasons: list[str] = []
            expected_domain, expected_tools = expectations_of(item)

            if expected_domain:
                domains_checked += 1
                if turn_result["domain"] == expected_domain:
                    domains_ok += 1
                else:
                    reasons.append(f"域判定 {turn_result['domain']} != 期望 {expected_domain}")

            if expected_tools:
                tools_checked += 1
                actual = set(executed_tools(items))
                if expected_tools <= actual:
                    tools_ok += 1
                elif verbose:
                    # 只提示不判失败：get_devices 本身已带保修截止日，
                    # 模型不调 check_warranty 也能给出有依据的答案。
                    print(f"  ⚠ {scenario['id']} / {item['user']} 少调工具 "
                          f"{sorted(expected_tools - actual)}")

            if item["decide"] or item["pauses"]:
                pause_checked += 1
                if bool(payload_of(items, events.CONFIRM_REQUEST)) == bool(item["pauses"]):
                    pause_ok += 1
                else:
                    reasons.append("确认闸门状态与期望不符")

            if not text.strip():
                reasons.append("正文为空")
            for keyword in item["answer_has"]:
                keywords_checked += 1
                if keyword in text:
                    keywords_hit += 1

            bad, why = unsupported_answers(turn_result)
            unsupported += bad
            if bad:
                if verbose:
                    print(f"  ⚠ {scenario['id']} / {item['user']} 正文无法溯源：{why}")
                # 观测里可能带 token 之类的敏感字段？没有——工具信封只放展示数据。
                failures.append({"scenario": scenario["id"], "user": item["user"],
                                 "why": why, "text": text,
                                 # 存完整证据域：诊断时要看到校验真正用的那一份
                                 "observations": turn_result.get("observations_all")
                                 or turn_result["observations"]})
            if final.get("degraded"):
                degraded_turns += 1
            end = (payload_of(items, events.TURN_END) or [{"steps": 0}])[-1]
            steps.append(int(end.get("steps") or 0))
            latencies.append(float(turn_result["latency_ms"] or 0))

            if reasons:
                scenario_ok = False
                if verbose:
                    for reason in reasons:
                        print(f"  ✘ {scenario['id']} / {item['user']}：{reason}")
        succeeded += 1 if scenario_ok else 0
        rows.append({"id": scenario["id"], "ok": scenario_ok})

    metrics = {
        "剧本数": len(SCENARIOS),
        "任务成功率": round(succeeded / max(len(SCENARIOS), 1), 4),
        "域判定准确率": round(domains_ok / max(domains_checked, 1), 4),
        "工具覆盖准确率": round(tools_ok / max(tools_checked, 1), 4),
        "关键词命中率": round(keywords_hit / max(keywords_checked, 1), 4),
        "闸门判定准确率": round(pause_ok / max(pause_checked, 1), 4),
        "无依据陈述率": round(unsupported / max(total_turns, 1), 4),
        "平均步数": round(sum(steps) / max(len(steps), 1), 2),
        "降级率": round(degraded_turns / max(total_turns, 1), 4),
        "P95延迟ms": round(percentile(latencies, 0.95)),
        "平均延迟ms": round(sum(latencies) / max(len(latencies), 1)),
        "轮次数": total_turns,
        "剧本": rows,
    }
    if failures:
        dump = Path("/tmp/p10_live_failures.json")
        dump.write_text(json.dumps(failures, ensure_ascii=False, default=str, indent=2),
                        encoding="utf-8")
        if verbose:
            print(f"\n失败现场已保存：{dump}")
    if verbose:
        print("\n剧本明细：")
        for row in rows:
            print(f"  {'✔' if row['ok'] else '✘'} {row['id']}")
    return metrics


def _arg_value(argv: list[str], flag: str, default: str = "") -> str:
    """取 ``--flag value`` 的值；缺值返回默认值。"""
    for index, item in enumerate(argv):
        if item == flag and index + 1 < len(argv):
            return argv[index + 1]
    return default


def main(argv: list[str]) -> int:
    """入口：默认离线；--live 走真实模型；--json 输出机器可读结果。

    新增两个只对 --live 有意义的参数，用来支持「定期真实模型评测」：
        --out PATH      把本次指标写成 JSON，便于和上次结果对比趋势；
        --max-p95-ms N  可选门禁：端到端 P95 超过 N 毫秒即失败。
                        默认不启用，因为真实模型延迟有波动，硬门禁容易误报。
    """
    import os

    live = "--live" in argv
    out = _arg_value(argv, "--out")
    max_p95 = _arg_value(argv, "--max-p95-ms")

    if live and not os.getenv("DEEPSEEK_API_KEY"):
        # 提前失败，别跑完 20 条剧本才发现没有 key。
        print("✘ --live 需要 DEEPSEEK_API_KEY；离线回归请去掉 --live", file=sys.stderr)
        return 2

    metrics = (analyze_live(verbose="--json" not in argv) if live
               else analyze(verbose="--json" not in argv))
    if "--json" in argv:
        print(json.dumps(metrics, ensure_ascii=False, indent=2))
    else:
        print(f"\n指标（{'真实模型' if live else '离线剧本'}）：")
        for key, value in metrics.items():
            if key == "剧本":
                continue
            print(f"  {key:<12} {value}")

    if out:
        target = Path(out)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(
            {"mode": "live" if live else "offline", **metrics},
            ensure_ascii=False, indent=2), encoding="utf-8")
        if "--json" not in argv:
            print(f"\n结果已写入：{target}")

    # 门禁：离线是严格门禁；真实模型只看成功率与无依据陈述率，其余是观测量。
    ok = metrics["任务成功率"] == 1.0 and metrics["无依据陈述率"] == 0.0
    if max_p95 and live:
        limit = float(max_p95)
        if float(metrics["P95延迟ms"]) > limit:
            print(f"✘ P95 {metrics['P95延迟ms']}ms 超过门禁 {limit:.0f}ms")
            ok = False
    print("\n✔ 指标达标" if ok else "\n✘ 指标未达标")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
