#!/usr/bin/env python3
"""P10 trajectory 录制与回放：把「模型当时看到什么、调了什么」固定成 JSONL。

为什么需要回放：
    真实模型不可复现，工具背后的数据却在变（重新导数据、改口径、改契约）。
    出故障时想回答两个问题——「当时模型调了哪些工具、参数是什么」和
    「同样的调用今天还返回一样的东西吗」——光看日志答不了，必须把轨迹存下来。

回放能证明的两件事（都是纯代码断言，不需要模型）：
    ① 工具契约没漂移：按录下来的参数重跑每个只读工具，返回的 data / evidence
       必须与录制时一致（摘要哈希比对）；
    ② 证据闭包仍成立：把当时的正文，换成**今天重跑出来的观测**再过一遍
       verify——说明「那天讲得有依据」不是因为数据碰巧对得上。

不重复执行的部分（写操作有副作用）：
    · commit_*：真写库，回放只校验它在录制里出现过；幂等性由 M2 的
      agent_check_resume 单测覆盖；
    · escalate_to_human：会留工单/留资记录，同样只记录不回放。

跑法：
    PYTHONPATH=src python3 scripts/agent_replay.py record    # 录制 20 条剧本
    PYTHONPATH=src python3 scripts/agent_replay.py replay    # 回放并断言
    PYTHONPATH=src python3 scripts/agent_replay.py selfcheck # 录到临时文件再回放
退出码：0 通过 / 1 有漂移或不成立。
"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
for extra in (PROJECT_ROOT / "src", PROJECT_ROOT / "scripts"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from agent_fixtures import payload_of, run_scenario  # noqa: E402
from agent_scenarios import SCENARIOS  # noqa: E402

from tclkb.agent import events  # noqa: E402
from tclkb.agent.tools import build_tools  # noqa: E402
from tclkb.agent.verify import verify_answer  # noqa: E402

# 默认录制文件：data/ 不入库（见 .gitignore），需要时重新 record 即可。
DEFAULT_PATH = PROJECT_ROOT / "data" / "eval" / "p10_trajectory.jsonl"
# 有副作用、回放时不重跑的工具前缀/名称。
WRITE_TOOLS = {"escalate_to_human"}
WRITE_PREFIXES = ("commit",)
# 模板答复（走 direct → END，不经过证据闭包），回放时不要求可校验。
TEMPLATE_TOOLS = {"ask_user", "escalate_to_human"}
# 每次调用都会变的字段：一次性令牌、时间戳、耗时。比对前先剔除，
# 否则 prepare_* 每次都会「漂移」，真正要抓的契约变化反而被噪音淹没。
VOLATILE_KEYS = {"token", "agent_token", "created_at", "expires_at", "generated_at",
                 "ms", "now", "checked_at"}


def _stable(value):
    """递归剔除易变字段，得到可以跨时间比对的载荷。"""
    if isinstance(value, dict):
        return {key: _stable(item) for key, item in value.items() if key not in VOLATILE_KEYS}
    if isinstance(value, list):
        return [_stable(item) for item in value]
    return value


def digest(payload) -> str:
    """对工具载荷取稳定哈希：先剔除易变字段，再 sort_keys 保证键顺序不影响结果。"""
    text = json.dumps(_stable(payload), ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def is_replayable(name: str) -> bool:
    """这个工具能不能安全重跑（写操作不能）。"""
    return bool(name) and name not in WRITE_TOOLS and not name.startswith(WRITE_PREFIXES)


def record(path: Path) -> int:
    """跑完 20 条剧本，把每轮的工具调用与正文写成 JSONL。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[dict] = []
    for scenario in SCENARIOS:
        result = run_scenario(scenario)
        for index, turn_result in enumerate(result["turns"]):
            item = turn_result["turn"]
            final = (payload_of(turn_result["events"], events.ANSWER_FINAL) or [{}])[-1]
            lines.append({
                "scenario": scenario["id"],
                "user": scenario["user"],
                "turn": index,
                "text": item["user"],
                # 只存参数与结果摘要，不存整份 data：数据太大，比对用哈希就够。
                "tools": [{
                    "name": observation.get("tool"),
                    "args": observation.get("args") or {},
                    "ok": bool(observation.get("ok")),
                    "data_sha": digest(observation.get("data")),
                    "evidence_sha": digest(observation.get("evidence")),
                    "evidence_count": len(observation.get("evidence") or []),
                    "replayable": is_replayable(str(observation.get("tool") or "")),
                } for observation in turn_result["observations"]],
                "answer": {
                    "text": str(final.get("text") or ""),
                    "degraded": bool(final.get("degraded")),
                    "compose": str(final.get("compose") or ""),
                },
            })
    path.write_text("\n".join(json.dumps(line, ensure_ascii=False) for line in lines) + "\n",
                    encoding="utf-8")
    print(f"已录制 {len(lines)} 轮轨迹 → {path}")
    return len(lines)


def replay(path: Path) -> int:
    """回放录制文件：重跑只读工具 + 重新校验证据闭包。"""
    if not path.exists():
        print(f"✘ 找不到录制文件：{path}（先跑 record）")
        return 1
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    tools = {tool.name: tool for tool in build_tools()}

    failures: list[str] = []
    replayed = 0
    # 会话级状态按剧本累积：身份与「最近一次候选」都要跨轮，
    # 而 observations 是每轮重置的证据域。回放器必须复刻这两个生命周期，
    # 否则「第二个怎么样」这种指代在回放里会拿不到上一轮的候选。
    session = {"user_id": "", "last_candidates": []}
    current_scenario = ""
    for record_line in records:
        if record_line["scenario"] != current_scenario:
            current_scenario = record_line["scenario"]
            session = {"user_id": record_line["user"], "last_candidates": []}
        # 每一轮用录制时的身份重建证据域：注入状态（user_id / observations）
        # 决定按身份过滤的工具能查到谁的数据，必须和录制时一致。
        fake_state = {"user_id": session["user_id"], "cart_token": "",
                      "observations": [],
                      "last_candidates": list(session["last_candidates"])}
        observations: list[dict] = []
        for call in record_line["tools"]:
            name = str(call.get("name") or "")
            if not call.get("replayable"):
                observations.append({"tool": name, "ok": call.get("ok"), "data": None,
                                     "evidence": [], "args": call.get("args") or {}})
                continue
            tool = tools.get(name)
            if tool is None:
                failures.append(f"{record_line['scenario']}#{record_line['turn']} 工具已不存在：{name}")
                continue
            try:
                # 直接调工具函数本体：走 ToolNode 会重新组装图，回放只需要工具契约。
                raw = tool.func(**{**(call.get("args") or {}), "state": fake_state})
                payload = json.loads(raw)
            except Exception as exc:  # noqa: BLE001 - 任何异常都是契约漂移
                failures.append(f"{record_line['scenario']}#{record_line['turn']} {name} 执行失败：{exc}")
                continue
            replayed += 1
            if digest(payload.get("data")) != call.get("data_sha"):
                failures.append(f"{record_line['scenario']}#{record_line['turn']} {name} 数据漂移"
                                f"（录制 {call.get('data_sha')} / 现在 {digest(payload.get('data'))}）")
            if digest(payload.get("evidence")) != call.get("evidence_sha"):
                failures.append(f"{record_line['scenario']}#{record_line['turn']} {name} 出处漂移")
            observations.append({"tool": name, "ok": payload.get("ok"),
                                 "data": payload.get("data"),
                                 "evidence": payload.get("evidence") or [],
                                 "args": call.get("args") or {}})
            # 证据域按顺序累积：select_candidate 这类工具依赖「上一步的候选」。
            fake_state["observations"] = observations
            # 复刻 tools 节点的搬运：成功搜索把候选抬到会话级指代，供本轮后续
            # 的 select_candidate 与下一轮的「第二个」使用。
            if name == "search_products" and payload.get("ok"):
                found = (payload.get("data") or {}).get("candidates") or []
                candidates = [{
                    "product_id": item.get("product_id"),
                    "model": item.get("display_model") or item.get("model"),
                    "title": item.get("title"),
                } for item in found[:8]]
                if candidates:
                    session["last_candidates"] = candidates
                    fake_state["last_candidates"] = candidates

        answer = record_line["answer"]
        text = str(answer.get("text") or "")
        names = {str(call.get("name") or "") for call in record_line["tools"]}
        # 模板答复与红线话术不走证据闭包（图里走 direct / handoff），跳过。
        if not text or answer.get("compose") == "handoff" or names & TEMPLATE_TOOLS:
            continue
        ok, reason = verify_answer(text, observations)
        if not ok:
            failures.append(f"{record_line['scenario']}#{record_line['turn']} 正文已无法溯源：{reason}")

    if failures:
        print(f"✘ 回放失败 {len(failures)} 处（共 {len(records)} 轮、重跑 {replayed} 次工具）：")
        for item in failures:
            print(f"  - {item}")
        return 1
    print(f"✔ 回放通过：{len(records)} 轮轨迹，重跑 {replayed} 次只读工具，数据与出处均未漂移")
    return 0


def selfcheck() -> int:
    """录到临时文件再回放，供 check_all.sh 一键跑（不污染仓库）。"""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "trajectory.jsonl"
        record(path)
        return replay(path)


def main(argv: list[str]) -> int:
    """入口：record / replay / selfcheck。"""
    mode = argv[0] if argv else "selfcheck"
    if mode == "record":
        # 允许 `record -o <path>` 指定输出文件。
        target = Path(argv[argv.index("-o") + 1]) if "-o" in argv else DEFAULT_PATH
        record(target)
        return 0
    if mode == "replay":
        target = Path(argv[argv.index("-i") + 1]) if "-i" in argv else DEFAULT_PATH
        return replay(target)
    if mode == "selfcheck":
        return selfcheck()
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
