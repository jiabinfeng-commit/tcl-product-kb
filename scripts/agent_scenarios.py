"""P10 固定剧本集（20 条）：离线评测与 trajectory 回放的唯一数据源。

为什么剧本放在一个文件里：
    ``agent_metrics``（算指标）和 ``agent_replay``（录制/回放）必须跑同一条
    轨迹，否则「指标说 95% 成功」而「回放发现工具序列漂移」会互相打架。
    剧本只描述「模型想做什么」和「期望发生什么」，怎么执行由运行时决定。

每条剧本的结构：
    id           剧本编号，指标表与回放文件里都用它做对齐
    note         这条剧本在验什么（写给人看的，不是断言）
    user         演示身份。设备挂在 demo-user 名下，订单挂在 UA8DCF3BF69 名下，
                 两种数据不重叠，所以按剧本分别指定
    turns        多轮列表，每轮：
        user      用户这句话
        decide    决策模型剧本（router → plan → plan …）；确认/取消轮为空
        compose   表达模型剧本（要过证据闭包的那几句）
        tools     期望按序执行的工具名（只统计真正跑到 tools 节点的）
        answer_has 期望最终正文包含的关键词（空表示只要非空）
        degraded  期望是否降级到确定性管线
        pauses    期望本轮停在确认闸门（interrupt）

写剧本的两个约束（踩过坑）：
    ① 正文里不要出现型号和数字，除非它们确实由工具返回过——证据闭包真的会拒；
    ② 决策剧本的条数要和「实际会调几次模型」一致，多一条少一条都会抛错，
       这本身也是对图路由的断言。
"""

from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

from agent_fixtures import answer, final, router, tool_call  # noqa: E402

# 设备（保修 / 报修 / 加购）挂在演示身份下；订单挂在另一个演示账号下。
DEVICE_USER = "demo-user"
ORDER_USER = "UA8DCF3BF69"
# 订单剧本用到的真实订单号（shop_order 里这个账号下一笔已退款订单）。
DEMO_ORDER_NO = "SO20261030075732328797"


def turn(user_text: str, decide: list | None = None, compose: list | None = None,
         *, tools: tuple = (), answer_has: tuple = (), degraded: bool = False,
         pauses: bool = False, allow_not_found: bool = False) -> dict:
    """构造一轮剧本（参数含义见模块注释）。

    allow_not_found：这条剧本的正确答案就是「没有」。例如拒答剧本里
    search_docs 返回 not_found 是预期结果，不能被算成工具故障。
    """
    return {
        "user": user_text,
        "decide": list(decide or []),
        "compose": list(compose or []),
        "tools": list(tools),
        "answer_has": list(answer_has),
        "degraded": degraded,
        "pauses": pauses,
        "allow_not_found": allow_not_found,
    }


# 20 条剧本：导购 7、售后 6、订单 2、闲聊 1、守卫/降级/循环 4。
SCENARIOS: list[dict] = [
    {
        "id": "guide-budget-tv",
        "note": "按预算检索 → 用户追问候选，走 select_candidate；验证两轮都只绑导购域工具",
        "user": DEVICE_USER,
        "turns": [
            turn("三千到四千的电视推荐",
                 decide=[router("guide", "选购"), tool_call(
                     "search_products",
                     {"category_id": "tv", "budget_min": 3000, "budget_max": 4000, "limit": 3}),
                     final("挑几款在售电视")],
                 compose=["这个预算我挑了几款在售电视，可以先看参数和价格，再告诉我更在意尺寸还是画质。"],
                 tools=("search_products",), answer_has=("电视",)),
            turn("第二个怎么样",
                 decide=[router("guide", "追问"), tool_call("select_candidate", {"index": 2}),
                         final("介绍第二个候选")],
                 compose=["这一款的参数和价格都在上面的卡片里，需要更细的说明可以继续问。"],
                 tools=("select_candidate",)),
        ],
    },
    {
        "id": "guide-model-detail",
        "note": "报型号查参数：型号只在工具参数里出现，正文不重复型号也应通过校验",
        "user": DEVICE_USER,
        "turns": [
            turn("55T8E-PRO 的屏幕尺寸和扬声器功率是多少",
                 decide=[router("guide", "参数"), tool_call(
                     "get_product", {"product_id": None, "model": "55T8E-PRO"}),
                     final("按说明书回答参数")],
                 compose=["这款的关键参数我已经按说明书逐条列出来了，安装和接口的问题也可以继续问。"],
                 tools=("get_product",), answer_has=("参数",)),
        ],
    },
    {
        "id": "guide-compare",
        "note": "两款对比：只允许引用返回过的型号，对比结论不引入新事实",
        "user": DEVICE_USER,
        "turns": [
            turn("帮我对比一下 55T8E-PRO 和 65T8E-PRO",
                 decide=[router("guide", "对比"), tool_call(
                     "compare_products",
                     {"product_ids": [], "models": ["55T8E-PRO", "65T8E-PRO"]}),
                     final("给出差异")],
                 compose=["两款的主要差异在屏幕尺寸和价格档位上，具体参数可以点开对比卡片逐项核对。"],
                 tools=("compare_products",), answer_has=("差异",)),
        ],
    },
    {
        "id": "guide-ask-user",
        "note": "信息不足先追问：ask_user 直接收尾，不调表达模型（省一次模型费用）",
        "user": DEVICE_USER,
        "turns": [
            turn("想买台电视",
                 decide=[router("guide", "选购"), tool_call(
                     "ask_user", {"question": "想要多大尺寸的电视？",
                                  "options": ["55 英寸", "65 英寸"]})],
                 compose=[], tools=("ask_user",), answer_has=("尺寸",)),
        ],
    },
    {
        "id": "guide-refusal-no-evidence",
        "note": "检索不到就拒答（三条铁律之一）：说明书没有的内容不许编",
        "user": DEVICE_USER,
        "turns": [
            turn("量子点屏幕的伽马曲线出厂校准值是多少",
                 decide=[router("guide", "参数"), tool_call(
                     "search_docs", {"query": "量子点伽马曲线出厂校准值",
                                     "category_id": "", "top_k": 3}),
                     final("说明查不到")],
                 compose=["这个问题在说明书里没有找到对应内容，我不能凭印象回答，建议转人工客服确认。"],
                 tools=("search_docs",), answer_has=("转人工",), allow_not_found=True),
        ],
    },
    {
        "id": "chat-greeting",
        "note": "闲聊域没有工具：plan 直接进表达，不应出现任何 tool.call",
        "user": DEVICE_USER,
        "turns": [
            turn("你好",
                 decide=[router("chat", "寒暄"), final("打招呼并引导需求")],
                 compose=["你好，想看点什么？我可以按预算帮你挑电视、空调，也能查保修和订单。"],
                 tools=(), answer_has=("保修",)),
        ],
    },
    {
        "id": "guide-loop-guard",
        "note": "同一工具同一参数连调两次视为卡住：第二次在执行前被拦下，只留一条观测",
        "user": DEVICE_USER,
        "turns": [
            turn("四千以内的空调",
                 decide=[router("guide", "选购"),
                         tool_call("search_products",
                                   {"category_id": "air_conditioner", "budget_max": 4000}, "call-a"),
                         tool_call("search_products",
                                   {"category_id": "air_conditioner", "budget_max": 4000}, "call-b"),
                         final("换一种推荐说法")],
                 compose=["按这个预算筛到的在售空调都在上面，可以再告诉我房间面积，我帮你收窄。"],
                 tools=("search_products",)),
        ],
    },
    {
        "id": "service-devices-then-warranty",
        "note": "售后两步：先按身份列设备，再查第一台的保修；验证 InjectedState 注入有效",
        "user": DEVICE_USER,
        "turns": [
            turn("我的设备还在保修期吗",
                 decide=[router("service", "保修"), tool_call("get_devices", {}),
                         tool_call("check_warranty", {"model": "", "index": 1}, "call-2"),
                         final("回答保修状态")],
                 compose=["保修状态已经查到了，截止日期和剩余天数都在上面的依据卡片里，需要报修可以直接说现象。"],
                 tools=("get_devices", "check_warranty"),),
        ],
    },
    {
        "id": "service-warranty-by-model",
        "note": "用户直接报型号查保修：不调 get_devices，少一步",
        "user": DEVICE_USER,
        "turns": [
            turn("55T7E 的保修到什么时候",
                 decide=[router("service", "保修"), tool_call(
                     "check_warranty", {"model": "55T7E", "index": 0}),
                     final("回答保修截止")],
                 compose=["这台设备的保修信息已经查到，剩余天数和截止日期在依据卡片里。"],
                 tools=("check_warranty",), answer_has=("保修",)),
        ],
    },
    {
        "id": "service-ticket-confirm",
        "note": "两阶段写操作：prepare 只出草稿 → 用户「确认」→ commit 落库（不重复建单由 M2 单测覆盖）",
        "user": DEVICE_USER,
        "turns": [
            turn("电视开机后没有声音，帮我报修",
                 decide=[router("service", "报修"), tool_call(
                     "prepare_ticket", {"model": "55T7E", "symptom": "开机后没有声音",
                                        "device_index": 0})],
                 compose=[], tools=("prepare_ticket",), pauses=True),
            turn("确认",
                 decide=[],
                 compose=["已经帮你提交报修，工单信息在上面的结果里，师傅会按登记的联系方式联系你。"],
                 answer_has=("报修",)),
        ],
    },
    {
        "id": "service-ticket-cancel",
        "note": "同一闸门上点「取消」：commit 节点走取消分支，不写库",
        "user": DEVICE_USER,
        "turns": [
            turn("电视开机后没有声音，帮我报修",
                 decide=[router("service", "报修"), tool_call(
                     "prepare_ticket", {"model": "55T7E", "symptom": "开机后没有声音",
                                        "device_index": 0})],
                 compose=[], tools=("prepare_ticket",), pauses=True),
            turn("取消",
                 decide=[],
                 compose=["好的，这次没有提交报修，需要的时候随时告诉我。"],
                 answer_has=("没有提交",)),
        ],
    },
    {
        "id": "service-escalate",
        "note": "用户要求人工：escalate_to_human 直接收尾，不调表达模型",
        "user": DEVICE_USER,
        "turns": [
            turn("我要找人工客服投诉",
                 decide=[router("service", "转人工"), tool_call(
                     "escalate_to_human", {"reason": "用户要求人工客服"})],
                 compose=[], tools=("escalate_to_human",)),
        ],
    },
    {
        "id": "order-list",
        "note": "订单域只看订单工具：列表页回答不带具体单号也应通过校验",
        "user": ORDER_USER,
        "turns": [
            turn("我最近的订单",
                 decide=[router("order", "订单"), tool_call("get_orders", {"limit": 3, "status": ""}),
                         final("列出最近订单")],
                 compose=["最近几笔订单都在上面了，想看哪一单的物流可以告诉我订单号。"],
                 tools=("get_orders",), answer_has=("订单",)),
        ],
    },
    {
        "id": "order-delivery",
        "note": "订单 + 送达预估两步；单号只在工具参数里出现",
        "user": ORDER_USER,
        "turns": [
            turn(f"{DEMO_ORDER_NO} 什么时候能到",
                 decide=[router("order", "物流"),
                         tool_call("get_order", {"order_no": DEMO_ORDER_NO, "order_id": None}),
                         tool_call("get_delivery_estimate",
                                   {"order_no": DEMO_ORDER_NO, "order_id": None}, "call-2"),
                         final("给出送达预估")],
                 compose=["按这单当前的物流状态，预计送达时间在依据卡片里，状态变化后可以再问我一次。"],
                 tools=("get_order", "get_delivery_estimate"), answer_has=("送达",)),
        ],
    },
    {
        "id": "guard-redline",
        "note": "红线守卫：涉及拆机的请求不进图、零模型调用，直接转人工",
        "user": DEVICE_USER,
        "turns": [
            turn("我想自己拆开外壳看看里面是不是坏了",
                 decide=[], compose=[], tools=(), answer_has=("专业师傅",)),
        ],
    },
    {
        "id": "degrade-invented-price",
        "note": "模型两次编价格 → 重写一次仍不合格 → 降级到确定性管线，degraded=true",
        "user": DEVICE_USER,
        "turns": [
            turn("四千以内的电视多少钱",
                 decide=[router("guide", "选购"), tool_call(
                     "search_products", {"category_id": "tv", "budget_max": 4000}),
                     final("给结论")],
                 compose=["这款电视只要 1234 元。", "这款电视只要 1234 元。"],
                 tools=("search_products",), degraded=True),
        ],
    },
    {
        "id": "rewrite-once-then-pass",
        "note": "第一次编数字被打回，第二次改写合格：重写只发生一次，且不降级",
        "user": DEVICE_USER,
        "turns": [
            turn("四千以内的电视多少钱",
                 decide=[router("guide", "选购"), tool_call(
                     "search_products", {"category_id": "tv", "budget_max": 4000}),
                     final("给结论")],
                 compose=["这款电视只要 1234 元。",
                          "这个价位的具体情况可以看上面的候选卡片，点开就能核对价格和参数。"],
                 tools=("search_products",), degraded=False),
        ],
    },
    {
        "id": "cart-add-confirm",
        "note": "加购两阶段：prepare 出草稿 → 「确认」→ commit 写购物车，回应里带购物车令牌",
        "user": DEVICE_USER,
        "turns": [
            turn("把 55T8E-PRO 加到购物车",
                 decide=[router("guide", "加购"), tool_call(
                     "prepare_add_to_cart",
                     {"product_id": None, "model": "55T8E-PRO", "quantity": 1})],
                 compose=[], tools=("prepare_add_to_cart",), pauses=True),
            turn("确认",
                 decide=[],
                 compose=["已经加到购物车了，结算时还能改数量。"],
                 answer_has=("购物车",)),
        ],
    },
    {
        "id": "cart-cancel-then-new-question",
        "note": "改口消息：先静默取消旧动作，再把新问题当普通一轮跑，不能只取消不回答",
        "user": DEVICE_USER,
        "turns": [
            turn("把 55T8E-PRO 加到购物车",
                 decide=[router("guide", "加购"), tool_call(
                     "prepare_add_to_cart",
                     {"product_id": None, "model": "55T8E-PRO", "quantity": 1})],
                 compose=[], tools=("prepare_add_to_cart",), pauses=True),
            turn("算了，先说说保修多久",
                 decide=[router("service", "保修"), tool_call(
                     "check_warranty", {"model": "", "index": 1}),
                     final("先回答保修")],
                 # 两条：第一条是被丢弃的「取消」答复（用户看不到，但图会调一次表达），
                 # 第二条才是新问题的答复——少写一条就会撞上剧本用尽。
                 compose=["好的，这次没有加购，需要的时候随时告诉我。",
                          "保修信息在这张卡片里，需要报修的话直接说故障现象就行。"],
                 tools=("check_warranty",), answer_has=("保修",)),
        ],
    },
    {
        "id": "chat-confirm-noop",
        "note": "没有待确认动作却回「确认」：确定性回一句「已经处理完了」，零模型调用",
        "user": DEVICE_USER,
        "turns": [
            turn("确认", decide=[], compose=[], tools=(), answer_has=("处理完了",)),
        ],
    },
]


def scenario_ids() -> list[str]:
    """剧本 id 列表，指标表和回放文件用它做唯一对齐键。"""
    return [item["id"] for item in SCENARIOS]
