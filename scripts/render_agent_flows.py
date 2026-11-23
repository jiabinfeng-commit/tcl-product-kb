#!/usr/bin/env python3
"""生成 docs/assets/agent-flows.svg|png —— 项目内所有 Agent 的流程图。

内容全部对照源码，不是示意：
  · 总控图取自 `src/tclkb/agent/graph.py`：router → plan_<域> ↔ tools_<域> → compose → verify
    → (compose 重写 | fallback | END)；confirm → commit → compose；direct → END
  · 域划分与工具清单取自 `agent/tools.py` 的 DOMAIN_TOOL_NAMES（guide / service / order / chat）
  · 写入闸门来自 `confirm` / `commit` 节点 + `runtime.py` 的 Postgres checkpointer

排版同样按实测字宽计算，每行居中，避免手填坐标导致的偏移。

重跑：
    /Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3 scripts/render_agent_flows.py
"""

from __future__ import annotations

import sys
from pathlib import Path

import pymupdf
from PIL import ImageFont

PROJECT_ROOT = Path(__file__).resolve().parents[1]
OUT_SVG = PROJECT_ROOT / "docs" / "assets" / "agent-flows.svg"
OUT_PNG = PROJECT_ROOT / "docs" / "assets" / "agent-flows.png"

FONT_CANDIDATES = [
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
]
FONT_PATH = next((p for p in FONT_CANDIDATES if Path(p).exists()), None)
if not FONT_PATH:
    raise SystemExit("找不到中文字体")

_cache: dict[int, ImageFont.FreeTypeFont] = {}


def font(size: int) -> ImageFont.FreeTypeFont:
    if size not in _cache:
        _cache[size] = ImageFont.truetype(FONT_PATH, size, index=0)
    return _cache[size]


def tw(text: str, size: int) -> float:
    return font(size).getlength(text)


def esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def text(x: float, y: float, s: str, size: int, fill: str, bold: bool = False,
         anchor: str = "middle") -> str:
    w = ' font-weight="600"' if bold else ""
    return (f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" fill="{fill}"{w} '
            f'text-anchor="{anchor}" dominant-baseline="central">{esc(s)}</text>')


NODE_H = 38
NODE_PAD = 18
GAP = 26
MARGIN = 24

# 配色
C_MAIN = ("#e8f5e9", "#8fbf94", "#1f3d24")     # 主流程（Agent 节点）
C_TOOL = ("#fff8e1", "#e0c060", "#4a3800")     # 工具节点
C_IO = ("#eef2f7", "#a9b6c7", "#2d3748")       # 出入口 / 终态
C_GATE = ("#ffe8e8", "#e08f8f", "#5c2020")     # 确认闸门
C_NOTE = "#718096"

TITLE = "星澜（XINGLAN）产品知识平台 · Agent 流程图"
SUBTITLE = "总控 LangGraph 工具循环 + 四个域的典型路径（多意图先澄清；节点名与代码一致）"


class Canvas:
    def __init__(self) -> None:
        self.parts: list[str] = []
        self.w = 0.0
        self.h = 0.0

    def add(self, s: str) -> None:
        self.parts.append(s)

    def node(self, x: float, y: float, w: float, label: str,
             palette=C_MAIN, size: int = 12) -> None:
        fill, stroke, ink = palette
        self.add(f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{NODE_H}" rx="7" '
                 f'fill="{fill}" stroke="{stroke}"/>')
        self.add(text(x + w / 2, y + NODE_H / 2, label, size, ink, bold=True))

    def arrow(self, x1: float, y1: float, x2: float, y2: float, dashed: bool = False,
              label: str = "", label_dx: float = 8) -> None:
        dash = ' stroke-dasharray="5 4"' if dashed else ""
        self.add(f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
                 f'stroke="#4a5568" stroke-width="1.4"{dash} marker-end="url(#a)"/>')
        if label:
            self.add(text((x1 + x2) / 2 + label_dx, (y1 + y2) / 2, label, 10, C_NOTE,
                          anchor="start"))

    def svg(self) -> str:
        head = [
            '<?xml version="1.0" encoding="UTF-8"?>',
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{self.w:.0f}" height="{self.h:.0f}" '
            f'viewBox="0 0 {self.w:.0f} {self.h:.0f}" '
            'font-family="PingFang SC, Hiragino Sans GB, Microsoft YaHei, sans-serif">',
            '<defs><marker id="a" markerWidth="9" markerHeight="9" refX="7" refY="4.5" '
            'orient="auto"><path d="M0,0 L9,4.5 L0,9 z" fill="#4a5568"/></marker></defs>',
            f'<rect width="{self.w:.0f}" height="{self.h:.0f}" fill="#ffffff"/>',
        ]
        return "\n".join(head + self.parts + ["</svg>"])


def row_width(labels: list[str], size: int = 12) -> float:
    return sum(tw(s, size) + NODE_PAD * 2 for s in labels) + GAP * (len(labels) - 1)


def main() -> int:
    cv = Canvas()

    # ---------- 顶部：总控图（总线式布线路，避免斜线交叉） ----------
    spine_start = "用户消息（SSE）"
    spine_router = "router · 多意图澄清 / 域判定 guide / service / order / chat"
    # 第四列只有 plan、没有 tools：chat 域在 DOMAIN_TOOL_NAMES 里是空工具组，
    # 编译器不会生成 tools_chat 节点，plan_chat 判断完直接进 compose。
    domains = [
        ("plan_guide", "tools_guide"),
        ("plan_service", "tools_service"),
        ("plan_order", "tools_order"),
        ("plan_chat（无工具）", None),
    ]
    compose_label = "compose · 重写/组织语言（可选）"
    verify_label = "verify · 证据闭包校验"
    tails = ["fallback · 确定性降级", "END"]
    gate = ["confirm · 等用户确认", "commit · 落库（订单/工单）"]

    dom_labels = [d[1] for d in domains if d[1]]
    dom_row_w = row_width(dom_labels, 11)
    # plan 行有 4 个节点（含无工具的 chat），tools 行只剩 3 个；
    # 左侧区域宽度必须按更宽的 plan 行算，否则 plan_chat 会顶出画布。
    plan_row_w_est = row_width([d[0] for d in domains], 11)
    gate_w = 236
    left_w = max(row_width([spine_start]), row_width([spine_router]),
                 row_width([compose_label]), row_width([verify_label]),
                 dom_row_w, plan_row_w_est, row_width(tails, 11))
    total_w = MARGIN * 2 + left_w + 60 + gate_w
    cv.w = total_w

    cx = MARGIN + left_w / 2
    content_w = left_w + 60 + gate_w
    cv.add(text(MARGIN + content_w / 2, 34, TITLE, 19, "#1a202c", bold=True))
    cv.add(text(MARGIN + content_w / 2, 56, SUBTITLE, 11, C_NOTE))

    y = 92
    # ① 用户消息 → router
    w0 = tw(spine_start, 12) + NODE_PAD * 2
    cv.node(cx - w0 / 2, y, w0, spine_start, C_IO)
    cv.arrow(cx, y + NODE_H, cx, y + NODE_H + GAP - 6)
    y += NODE_H + GAP

    w1 = tw(spine_router, 12) + NODE_PAD * 2
    cv.node(cx - w1 / 2, y, w1, spine_router, C_MAIN)
    router_bottom = y + NODE_H
    y += NODE_H + GAP + 8

    # ② 域分行：router 底部下引一根总线，再垂直落到每个 plan 节点
    plan_widths = [tw(d[0], 11) + NODE_PAD * 2 for d in domains]
    plan_row_w = sum(plan_widths) + GAP * (len(domains) - 1)
    px = MARGIN + (left_w - plan_row_w) / 2
    plan_centers: list[float] = []
    bus_y = router_bottom + 14
    for (label, _), w in zip(domains, plan_widths):
        cv.node(px, y, w, label, C_MAIN, size=11)
        plan_centers.append(px + w / 2)
        cv.arrow(px + w / 2, bus_y, px + w / 2, y - 4)
        px += w + GAP
    cv.arrow(cx, router_bottom, cx, bus_y + 2)
    cv.add(f'<line x1="{plan_centers[0]:.1f}" y1="{bus_y:.1f}" x2="{plan_centers[-1]:.1f}" '
           f'y2="{bus_y:.1f}" stroke="#4a5568" stroke-width="1.4"/>')

    plan_y = y
    y += NODE_H + GAP - 4

    # ③ 领域内工具循环：plan ↔ tools（右侧短回环，标一次步数上限）
    # chat 域没有 tools 节点（label 为 None），这里直接跳过。
    tool_widths = [tw(d[1], 11) + NODE_PAD * 2 if d[1] else 0.0 for d in domains]
    tools_y = y
    for i, ((_, label), w, pcx) in enumerate(zip(domains, tool_widths, plan_centers)):
        if not label:
            continue
        cv.node(pcx - w / 2, tools_y, w, label, C_TOOL, size=11)
        loop_x = pcx + w / 2 + 9
        cv.add(f'<line x1="{loop_x:.1f}" y1="{tools_y + NODE_H / 2:.1f}" '
               f'x2="{loop_x:.1f}" y2="{plan_y + NODE_H / 2:.1f}" stroke="#8fbf94" '
               'stroke-width="1.3" stroke-dasharray="4 3" marker-end="url(#a)"/>')
    y += NODE_H + GAP + 6

    # ④ 三个有工具的域汇聚到 compose；chat 没有 tools，从 plan_chat 直接下来。
    compose_w = tw(compose_label, 12) + NODE_PAD * 2
    cv.node(cx - compose_w / 2, y, compose_w, compose_label, C_MAIN)
    merge_bus = tools_y + NODE_H + 14
    for i in range(3):
        cv.arrow(plan_centers[i], tools_y + NODE_H, plan_centers[i], merge_bus)
    cv.add(f'<line x1="{plan_centers[0]:.1f}" y1="{merge_bus:.1f}" x2="{plan_centers[2]:.1f}" '
           f'y2="{merge_bus:.1f}" stroke="#4a5568" stroke-width="1.4"/>')
    cv.arrow(cx, merge_bus, cx, y - 4)
    compose_y = y
    # plan_chat 的整条路径：chat 域永远没有 tool_calls，判断完直接进 compose。
    # 先下到 plan 行与 tools 行之间的空隙，再左折到中轴，沿中轴并入汇聚总线；
    # 这样它的竖线不会横穿 tools → direct 的水平引线。
    chat_x = plan_centers[3]
    gap_y = plan_y + NODE_H + 10
    cv.add(f'<polyline points="{chat_x:.1f},{plan_y + NODE_H:.1f} '
           f'{chat_x:.1f},{gap_y:.1f} {cx:.1f},{gap_y:.1f} {cx:.1f},{merge_bus:.1f}" '
           'fill="none" stroke="#4a5568" stroke-width="1.4"/>')
    # 标签贴在最右一列的空白处，避免压住 tools_order 的框和 "无 tool_calls" 文案。
    cv.add(text(chat_x + 8, plan_y + NODE_H + 16, "无工具 → compose", 9.5, C_NOTE,
                anchor="start"))
    cv.add(text(cx + 10, compose_y - 10, "无 tool_calls", 9.5, C_NOTE, anchor="start"))
    y += NODE_H + GAP

    # ⑤ verify
    verify_w = tw(verify_label, 12) + NODE_PAD * 2
    cv.node(cx - verify_w / 2, y, verify_w, verify_label, C_MAIN)
    cv.arrow(cx, compose_y + NODE_H, cx, y - 4)
    verify_y = y
    # verify 有两条出边：第 1 次失败回 compose 重写，第 2 次才进 fallback。
    # 回边走左侧，避免与右侧「确认后回 compose」共用同一条通道。
    x_ret = cx - verify_w / 2 - 22
    cv.add(f'<polyline points="{cx - verify_w / 2:.1f},{verify_y + NODE_H / 2:.1f} '
           f'{x_ret:.1f},{verify_y + NODE_H / 2:.1f} {x_ret:.1f},{compose_y + NODE_H / 2:.1f} '
           f'{cx - compose_w / 2 - 2:.1f},{compose_y + NODE_H / 2:.1f}" fill="none" '
           'stroke="#b04141" stroke-width="1.3" stroke-dasharray="5 4" marker-end="url(#a)"/>')
    cv.add(text(x_ret - 6, (verify_y + compose_y) / 2 + NODE_H / 2, "第 1 次失败：重写",
                9.5, "#b04141", anchor="end"))
    y += NODE_H + GAP + 4

    # ⑥ 终态
    tails_w = [tw(t, 11) + NODE_PAD * 2 for t in tails]
    row_w = sum(tails_w) + GAP * 2
    tx = MARGIN + (left_w - row_w) / 2
    for label, w in zip(tails, tails_w):
        cv.node(tx, y, w, label, C_IO, size=11)
        cv.arrow(tx + w / 2, verify_y + NODE_H, tx + w / 2, y - 4)
        # fallback 是第 2 次失败的去向，END 是校验通过的去向。
        if label == "END":
            cv.add(text(tx + w / 2 + 7, (verify_y + NODE_H + y) / 2, "通过", 9, C_NOTE,
                        anchor="start"))
        else:
            cv.add(text(tx + w / 2 - 7, (verify_y + NODE_H + y) / 2, "第 2 次失败", 9, C_NOTE,
                        anchor="end"))
        tx += w + GAP
    bottom_main = y + NODE_H

    # ⑦ 右侧出口：direct 与 confirm 都来自 tools 节点，不是从 compose 出发。
    # 代码依据是 route_after_tools：pending_action → confirm；
    # 最后一个工具是 ask_user / escalate → direct；其余回 plan 继续循环。
    gx = MARGIN + left_w + 60
    row_cy = tools_y + NODE_H / 2
    cv.node(gx, tools_y, gate_w, "direct · 追问/转人工 → END", C_IO, size=11)
    gate_y0 = tools_y + NODE_H + GAP
    for i, label in enumerate(gate):
        cv.node(gx, gate_y0 + i * (NODE_H + GAP), gate_w, label, C_GATE, size=11)

    # 最后一个 tools 节点右缘 → 分叉点；分叉后水平进 direct、垂直下折进 confirm。
    fork_x = gx - 14
    last_right = plan_centers[2] + tool_widths[2] / 2
    cv.add(f'<line x1="{last_right:.1f}" y1="{row_cy:.1f}" x2="{fork_x:.1f}" y2="{row_cy:.1f}" '
           'stroke="#4a5568" stroke-width="1.4"/>')
    cv.arrow(fork_x, row_cy, gx - 2, row_cy)
    cv.add(text((last_right + fork_x) / 2, row_cy - 12, "ask_user / escalate", 9.5, C_NOTE))
    confirm_cy = gate_y0 + NODE_H / 2
    cv.add(f'<polyline points="{fork_x:.1f},{row_cy:.1f} {fork_x:.1f},{confirm_cy:.1f} '
           f'{gx - 2:.1f},{confirm_cy:.1f}" fill="none" stroke="#4a5568" stroke-width="1.4" '
           'marker-end="url(#a)"/>')
    cv.add(text(fork_x + 6, (row_cy + confirm_cy) / 2, "pending_action", 9.5, C_NOTE, anchor="start"))
    cv.add(text(gx + gate_w / 2, gate_y0 - 12, "写操作必须过闸门", 10, "#a04545"))

    # confirm → commit；commit → compose（确认后由表达节点把结果说清楚）。
    cv.arrow(gx + gate_w / 2, gate_y0 + NODE_H, gx + gate_w / 2,
             gate_y0 + NODE_H + GAP - 4)
    commit_cy = gate_y0 + NODE_H + GAP + NODE_H / 2
    ret_x = cx + compose_w / 2 + 26
    cv.add(f'<path d="M{gx - 2:.1f},{commit_cy:.1f} H{ret_x:.1f} V{compose_y + NODE_H / 2:.1f} '
           f'H{cx + compose_w / 2 + 2:.1f}" fill="none" stroke="#4a5568" stroke-width="1.4" '
           'marker-end="url(#a)"/>')
    cv.add(text(ret_x + 6, commit_cy - 10, "确认后回 compose", 9.5, C_NOTE, anchor="start"))
    cv.add(text(gx + gate_w / 2, gate_y0 + 2 * (NODE_H + GAP) + 12,
                "interrupt + Postgres checkpointer，可断点恢复", 9.5, "#a04545"))
    # 三个业务域的 tools_* 拓扑同构；右侧出口只画一次，避免三条平行线挤在一起。
    cv.add(text(gx + gate_w, gate_y0 + 2 * (NODE_H + GAP) + 30,
                "三个业务域的 tools_* 同构，direct / confirm 出口只画一次", 9.5, C_NOTE,
                anchor="end"))

    # ---------- 下半：四个域的典型路径 ----------
    panels = [
        ("导购域 guide（7 个工具）", [
            ("search_products · 检索候选", C_TOOL),
            ("get_product / compare_products", C_TOOL),
            ("select_candidate · 「第二个」换算", C_TOOL),
            ("ask_user · 信息不足 → direct", C_IO),
            ("prepare_add_to_cart · 生成加购草稿", C_GATE),
            ("confirm → commit · 用户确认后落库", C_GATE),
        ]),
        ("售后域 service（7 个工具）", [
            ("get_devices · 名下设备", C_TOOL),
            ("check_warranty / select_device · 保修与消歧", C_TOOL),
            ("search_docs · 说明书检索", C_TOOL),
            ("prepare_ticket · 生成工单草稿", C_GATE),
            ("confirm → commit · 确认后建单", C_GATE),
            ("escalate_to_human · 任意一步可转人工 → direct", C_IO),
        ]),
        ("订单域 order（5 个工具）", [
            ("get_orders · 订单列表", C_TOOL),
            ("get_order · 订单详情", C_TOOL),
            ("get_delivery_estimate · 送达预估", C_TOOL),
            ("escalate_to_human · 异常升级 → direct", C_IO),
            ("answer · 不回写任何业务数据", C_IO),
        ]),
        ("闲聊域 chat（0 个工具）", [
            ("router 判定 chat", C_MAIN),
            ("plan_chat · 没有工具节点", C_MAIN),
            ("compose · 组织语言", C_MAIN),
            ("verify · 证据校验（无事实可引，直接通过）", C_MAIN),
            ("END · 不检索、不写库", C_IO),
        ]),
    ]

    top = bottom_main + 56
    col_gap = 36
    panel_pad = 18
    panel_title_h = 30
    col_w = 0.0
    for title, steps in panels:
        col_w = max(col_w, max(tw(s, 11) + NODE_PAD * 2 for s, _ in steps) + panel_pad * 2,
                    tw(title, 12) + panel_pad * 2)
    col_w = max(col_w, 300)
    panel_h = panel_title_h + max(len(steps) for _, steps in panels) * (NODE_H + 22) + panel_pad * 2

    grid_w = col_w * 2 + col_gap
    grid_x = (total_w - grid_w) / 2

    cv.add(text(total_w / 2, top - 22, "四个域的典型路径", 14, "#1a202c", bold=True))

    for idx, (title, steps) in enumerate(panels):
        col = idx % 2
        row = idx // 2
        px = grid_x + col * (col_w + col_gap)
        py = top + row * (panel_h + 28)
        fill, stroke, ink = ("#f4f9f4", "#b7d4b9", "#2f6b35") if row == 0 else ("#f7f9fb", "#c3ccd6", "#33404d")
        cv.add(f'<rect x="{px:.1f}" y="{py:.1f}" width="{col_w:.1f}" height="{panel_h:.1f}" '
               f'rx="10" fill="{fill}" stroke="{stroke}"/>')
        cv.add(text(px + panel_pad, py + panel_pad + 6, title, 12, ink, bold=True, anchor="start"))
        sy = py + panel_title_h + panel_pad - 4
        for i, (label, pal) in enumerate(steps):
            w = col_w - panel_pad * 2
            cv.node(px + panel_pad, sy, w, label, pal, size=11)
            if i < len(steps) - 1:
                cv.arrow(px + col_w / 2, sy + NODE_H, px + col_w / 2, sy + NODE_H + 18)
            sy += NODE_H + 22
        if idx == 3:
            cv.add(text(px + panel_pad, py + panel_h - 14,
                        "chat 域刻意不给工具，避免闲聊时误触业务写操作", 9.5, C_NOTE, anchor="start"))

    cv.h = top + 2 * (panel_h + 28) + MARGIN

    svg = cv.svg()
    OUT_SVG.parent.mkdir(parents=True, exist_ok=True)
    OUT_SVG.write_text(svg, encoding="utf-8")
    doc = pymupdf.open(OUT_SVG)
    doc[0].get_pixmap(dpi=200).save(OUT_PNG)
    print(f"✓ {OUT_SVG.relative_to(PROJECT_ROOT)}  {cv.w:.0f}×{cv.h:.0f}")
    print(f"✓ {OUT_PNG.relative_to(PROJECT_ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
