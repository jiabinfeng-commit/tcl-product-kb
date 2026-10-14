#!/usr/bin/env python3
"""
Step 3 自检（其一）· 型号归一化 + 值归一化。

跑法：
    /opt/miniconda3/bin/python3 scripts/step3_check_normalize.py

为什么单独做自检脚本？
--------------------
归一化是"参数查询"链路的前置。它错了，后面所有查询结果都是错的，
而且**错得很隐蔽**——型号判错品类，照样能查出个值来，只是查的是别的产品。
所以必须有固定用例守住它。
"""

from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from tclkb.config.loader import get_registry            # noqa: E402
from tclkb.normalize.model import (                      # noqa: E402
    extract_size_hint, normalize_form, resolve, strip_noise,
)
from tclkb.normalize.values import normalize_value       # noqa: E402

LINE = "=" * 74
SUB = "-" * 74


def section(t: str) -> None:
    print(f"\n{LINE}\n{t}\n{LINE}")


def check(label: str, got, want, ok: bool | None = None) -> bool:
    if ok is None:
        ok = got == want
    mark = "✅" if ok else "❌"
    print(f"  {mark} {label:<44} got={got!r}" + ("" if ok else f"  want={want!r}"))
    return ok


def main() -> int:
    reg = get_registry()
    fails = 0

    # ---------------------------------------------------------------
    section("① 型号写法收敛（同一产品的不同写法必须归一）")
    variants = ["TCL 55C655", "55C655", "（55C655）", "tcl-55C655",
                "ＴＣＬ55C655", "TCL 55C655 的HDMI"]
    norms = set()
    for v in variants:
        r = resolve(v, reg, source_section="tvs")
        n = r[0].normalized if r else "(无)"
        norms.add(n)
        print(f"    {v:<22} → {n}")
    fails += 0 if check("所有写法收敛到同一 normalized", len(norms), 1) else 1

    # ---------------------------------------------------------------
    section("② 同形歧义消解（核心用例：C11 在三个品类里形态相同）")
    cases = [
        ("C11", "",      "",          True,  "无上下文 → 不许猜品类，只报歧义+候选"),
        ("C11", "tvs",   "tv",        False, "来源=电视分区（权威过滤）"),
        ("C11", "smart-lock", "smart_lock", False, "来源=门锁分区（权威过滤）"),
        ("这款 C11 电视支持杜比视界", "", "tv", False, "靠品类词「电视」"),
        ("C11 的刷新率和分区数", "", "tv", False, "靠多个参数名"),
    ]
    for text, sec, want_cat, want_amb, label in cases:
        rs = resolve(text, reg, source_section=sec)
        if not rs:
            fails += 1
            print(f"  ❌ {label}: 无候选")
            continue
        r = rs[0]
        ok = (r.category_id == want_cat) and (r.ambiguous == want_amb)
        fails += 0 if ok else 1
        alt = f" 候选={r.alternatives}" if r.alternatives else ""
        print(f"  {'✅' if ok else '❌'} [{sec or '无来源'}] {text[:22]:<24}"
              f"→ {r.category_id or '(未定)':<14} conf={r.confidence:<5}"
              f" 歧义={r.ambiguous}{alt}  {label}")

    # ---------------------------------------------------------------
    section("③ 值归一化（写法差异必须收敛）")
    tv = reg.get("tv")
    value_cases = [
        ("refresh_rate", "144Hz",      "num",  144.0),
        ("refresh_rate", "144 赫兹",    "num",  144.0),
        ("refresh_rate", "144HZ",      "num",  144.0),
        ("screen_size",  "85英寸",      "num",  85.0),
        ("resolution",   "UHD",        "enum", "4K"),
        ("resolution",   "3840×2160",  "enum", "4K"),
        ("resolution",   "4k",         "enum", "4K"),
        ("resolution",   "1080P",      "enum", "1080P"),
        ("backlight_zones", "百级分区",  "num",  100.0),
    ]
    for key, raw, kind, want in value_cases:
        p = tv.get_parameter(key)
        if not p:
            continue
        v = normalize_value(raw, p)
        got = v.value_num if kind == "num" else v.enum_value
        ok = got == want
        fails += 0 if ok else 1
        print(f"  {'✅' if ok else '❌'} {key:<18}{raw:<12}→ {got!r}")

    # ---------------------------------------------------------------
    section("④ 辅助函数")
    fails += 0 if check("strip_noise('TCL 85-inch-C11 Pro')", strip_noise("TCL 85-inch-C11 Pro"), "C11 Pro") else 1
    fails += 0 if check("extract_size_hint('85-inch-c11')", extract_size_hint("85-inch-c11"), "85") else 1
    fails += 0 if check("normalize_form('KFR-72LW/YP7Ca+B1')", normalize_form("KFR-72LW/YP7Ca+B1"), "KFR72LWYP7CAB1") else 1

    # ---------------------------------------------------------------
    section("结论")
    if fails == 0:
        print("✅ 全部通过。归一化层可作为 Step 3 后续（表格抽取）的前置。")
    else:
        print(f"❌ {fails} 项失败，先修这些再往下走。")
    print("\n下一步：extract/table.py —— 表格网格重建 + 表头关联")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
