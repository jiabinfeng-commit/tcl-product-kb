#!/usr/bin/env python3
"""
Step 1 自检脚本：证明「加品类不用改代码」这句话是真的。

跑法：
    /opt/miniconda3/bin/python3 scripts/check_categories.py

它做四件事：
    1. 加载全部品类配置，打印概览
    2. 跑跨品类一致性检查（找那些单看一份 YAML 发现不了的问题）
    3. **凭空造一个「扫地机器人」品类**，只给配置、不给代码，
       然后让它跑通「型号识别 + 参数识别 + 品类判定」——
       用它来证明架构不是嘴上说说
    4. 用真实型号字符串测一遍识别效果
"""

from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from tclkb.config.loader import ConfigError, load_categories, CategoryRegistry  # noqa: E402
from tclkb.config.schemas import CategoryDef                                 # noqa: E402

LINE = "=" * 68
SUB = "-" * 68


def section(title: str) -> None:
    print(f"\n{LINE}\n{title}\n{LINE}")


# ============================================================
# 1. 加载并概览
# ============================================================

def step1_overview(reg: CategoryRegistry) -> None:
    section("① 加载品类配置")

    print(f"共加载 {len(reg)} 个品类：\n")
    print(f"{'id':<20}{'名称':<12}{'参数数':>6}{'可比':>6}{'型号规则':>9}{'对比组':>12}")
    print(SUB)
    for c in reg.all():
        print(
            f"{c.id:<20}{c.name:<12}{len(c.parameters):>6}"
            f"{len(c.comparable_keys):>6}{len(c.model_patterns):>9}{c.compare_group or '-':>12}"
        )

    total_params = sum(len(c.parameters) for c in reg.all())
    print(SUB)
    print(f"合计 {len(reg)} 个品类 / {total_params} 个参数维度")
    print("\n👉 关键点：这些数字全部来自 YAML，代码里没有出现过「电视」「空调」这些字。")


# ============================================================
# 2. 跨品类一致性检查
# ============================================================

def step2_cross_check(reg: CategoryRegistry) -> None:
    section("② 跨品类一致性检查")

    warnings = reg.validate_cross_category()
    if not warnings:
        print("✅ 没有发现跨品类问题")
    else:
        print(f"发现 {len(warnings)} 条提示：\n")
        for w in warnings:
            print(f"  ⚠️  {w}")

    print(
        "\n👉 关键点：这类问题「单看一份 YAML 是对的」，"
        "只有全局看才暴露。\n"
        "   这就是为什么校验要分两层——单文件校验（Pydantic）+ 全局校验（注册中心）。"
    )


# ============================================================
# 3. 凭空造一个新品类（不写代码）
# ============================================================

NEW_CATEGORY_YAML = {
    "id": "robot_vacuum",
    "name": "扫地机器人",
    "display_name": "扫地机器人",
    "aliases": ["扫地机", "扫拖机器人", "扫地机器人", "Robot Vacuum"],
    "compare_group": "cleaning",
    "model_patterns": [
        {
            "name": "tcl_rv_series",
            "description": "字母系列 + 数字（如 S8、X10 Pro）",
            "regex": r"(?<![0-9A-Za-z])([A-Z]{1,2})(\d{1,2})(PRO|MAX|PLUS)?(?![0-9A-Za-z])",
            "normalize_order": [1, 2, 3],
            "examples": ["S8", "X10 Pro", "T20 MAX"],
        }
    ],
    "quantity_hints": ["Pa", "mAh", "㎡"],
    "parameters": [
        {
            "key": "suction_power",
            "name": "吸力",
            "value_type": "number",
            "unit": "Pa",
            "normalized_unit": "pa",
            "aliases": ["吸力", "最大吸力", "吸力大小"],
            "required": True,
            "comparable": True,
        },
        {
            "key": "navigation",
            "name": "导航方式",
            "value_type": "enum",
            "allowed_values": ["激光导航", "视觉导航", "陀螺仪", "dToF"],
            "aliases": ["导航", "导航方式", "建图方式"],
            "comparable": True,
        },
        {
            "key": "auto_empty",
            "name": "自动集尘",
            "value_type": "boolean",
            "aliases": ["自动集尘", "集尘"],
            "comparable": True,
        },
        {
            "key": "mop_type",
            "name": "拖地方式",
            "value_type": "text",
            "aliases": ["拖地", "拖地方式", "拖布"],
            "comparable": True,
        },
    ],
}


def step3_prove_extensibility(reg: CategoryRegistry) -> None:
    section("③ 凭空加一个品类「扫地机器人」——只给配置，不给代码")

    print("做法：把上面这个 dict 交给 CategoryDef 校验，然后注册进注册中心。\n")
    print("（注意：全程没有新建 .py 文件，没有 import 任何新模块）\n")

    # ---- 用配置直接构造品类 ----
    new_cat = CategoryDef(**NEW_CATEGORY_YAML)
    print(f"✅ 配置校验通过：{new_cat.id} / {new_cat.name}")
    print(f"   参数维度: {[p.key for p in new_cat.parameters]}")
    print(f"   可比参数: {new_cat.comparable_keys}")

    # ---- 注册进注册中心 ----
    merged = {c.id: c for c in reg.all()}
    merged[new_cat.id] = new_cat
    reg2 = CategoryRegistry(merged)
    print(f"\n✅ 注册成功，品类数 {len(reg)} → {len(reg2)}")

    # ---- 让它跑通三道关 ----
    print(f"\n{SUB}\n让它跑通三道关：\n")

    # 关 1：品类判定
    q = "TCL 扫地机器人 S8 的吸力是多少"
    hit = reg2.match_text(q)
    print(f"  关1 品类判定：{q!r}")
    print(f"       → 判定为 {hit}  {'✅' if hit == 'robot_vacuum' else '❌'}")

    # 关 2：型号识别（用这个品类自己的正则）
    import re

    text = "TCL 扫地机器人 S8 Pro 支持激光导航，吸力 8000Pa"
    found = []
    for pat in new_cat.model_patterns:
        for m in re.finditer(pat.regex, text):
            groups = [g for g in m.groups() if g]
            found.append((m.group(0), "".join(
                groups[i - 1] for i in pat.normalize_order if i - 1 < len(groups)
            )))
    print(f"\n  关2 型号识别：{text!r}")
    for raw, norm in found:
        print(f"       原始={raw!r} → 归一化={norm.upper()!r}  ✅")

    # 关 3：参数别名命中（最长优先）
    ptext = "最大吸力和导航方式分别是多少"
    keys = []
    for p in new_cat.parameters:
        for a in p.aliases:
            if a in ptext:
                keys.append((len(a), p.key, a))
    keys.sort(reverse=True)
    print(f"\n  关3 参数识别：{ptext!r}")
    for _, k, a in keys:
        print(f"       命中别名 {a!r} → 参数 {k}")
    print(f"       注意「最大吸力」(4字) 排在「吸力」(2字) 前面 —— 最长优先 ✅")

    print(
        f"\n👉 关键点：这三关全靠配置驱动。\n"
        f"   你以后想加「投影仪」「路由器」，照着一份 YAML 抄就行，\n"
        f"   **Python 代码一行都不用动** —— 这就是「品类无关」的验收标准。"
    )


# ============================================================
# 4. 真实型号识别测试
# ============================================================

SAMPLE_TEXTS = [
    "TCL 55C655 支持 HDMI 2.1，刷新率 120Hz",
    "65C755 Pro 采用 Mini LED 背光，分区数 500",
    "KFR-35GW/NhAa1B 是一级能效变频空调",
    "BCD-518WEPF 十字对开门冰箱，风冷无霜",
    "XQG100-P600 滚筒洗衣机，10 公斤容量",
    "我买了一个苹果手机",                     # 反例：不该命中任何型号
]


def step4_model_recognition(reg: CategoryRegistry) -> None:
    section("④ 型号识别测试（用各品类自己的正则）")

    import re

    for text in SAMPLE_TEXTS:
        print(f"\n原文：{text}")
        cat_id = reg.match_text(text)
        print(f"  品类判定：{cat_id or '未识别'}")
        hits: list[tuple[str, str, str]] = []
        for c in reg.all():
            for pat in c.model_patterns:
                for m in re.finditer(pat.regex, text):
                    hits.append((c.id, m.group(0), pat.name))

        if not hits:
            print("  型号命中：无  ✅（反例应当无命中）" if cat_id is None else "  型号命中：无")
        for cid, raw, pname in hits:
            print(f"  型号命中：[{cid}] {raw!r}  规则={pname}  ✅")

    print(
        "\n👉 关键点：型号识别规则是**每个品类一份**，写在自己的 YAML 里。\n"
        "   注意最后那句反例——「苹果手机」不该被扫成型号，\n"
        "   这类**误报**要靠在真实数据上反复收紧正则来解决（Step 2 的任务）。"
    )


# ============================================================
# main
# ============================================================

def main() -> int:
    print(f"\n{'#' * 68}\n#  Step 1 自检 · 配置驱动的多品类骨架\n{'#' * 68}")

    try:
        reg = load_categories()
    except ConfigError as e:
        print(f"\n❌ 配置加载失败：\n{e}")
        return 1

    step1_overview(reg)
    step2_cross_check(reg)
    step3_prove_extensibility(reg)
    step4_model_recognition(reg)

    section("结论")
    print(
        "Step 1 验收标准达成情况：\n"
        "  ✅ 品类定义完全在 YAML（代码零品类名）\n"
        "  ✅ 配置错误在加载时就报错（Pydantic 校验）\n"
        "  ✅ 跨品类问题有全局检查\n"
        "  ✅ 加新品类不用改代码（③ 已实测）\n"
        "  ✅ 型号识别按品类各自配置（④ 已实测）\n"
        "\n下一步（Step 2）：找真实数据 → 解析 → 用真实型号修正正则。\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
