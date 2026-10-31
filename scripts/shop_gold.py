"""导购金标题（19 题）：回归与 LLM 录制共用同一份问题。

字段：
    q          用户原话
    mode       期望模式：recommend（默认）/ knowledge
    refused    是否应拒答
    category   期望品类 id；None 表示识别不出或多品类
    budget_max / budget   期望预算
    slots      期望槽位 [(kind, value)]
    energy     期望能效等级
    in_stock   是否要求「只看有货」
    ambiguous  是否多品类歧义
    asks_budget 是否应追问预算
"""

GOLD = [
    dict(q="7000左右75寸电视", refused=False, category="tv",
         budget_max=7700.0, slots=[("screen_size_in", 75.0)]),
    dict(q="5000左右75寸电视", refused=True, category="tv",
         budget_max=5500.0, slots=[("screen_size_in", 75.0)]),
    dict(q="预算3000到5000的电视", refused=False, category="tv",
         budget=(3000.0, 5000.0)),
    dict(q="300升左右的冰箱", refused=False, category="refrigerator",
         slots=[("volume_l", 300.0)]),
    dict(q="3匹空调，一级能效", refused=False, category="air_conditioner",
         slots=[("cooling_w", 7200.0)], energy="一级"),
    dict(q="10公斤洗烘一体机", refused=False, category="washer",
         slots=[("wash_kg", 10.0)]),
    dict(q="32寸显示器", refused=False, category="monitor",
         slots=[("monitor_size_in", 32.0)]),
    dict(q="27寸显示器", refused=True, category="monitor",
         slots=[("monitor_size_in", 27.0)]),
    dict(q="我想看个电视", refused=False, category="tv", asks_budget=True),
    dict(q="冰箱和洗衣机哪个好", refused=True, category=None, ambiguous=True),
    dict(q="我想买个礼物", refused=True, category=None),
    dict(q="99999元的电视", refused=False, category="tv", budget_max=109998.9),
    dict(q="有货的冰箱，预算2000以内", refused=False, category="refrigerator",
         budget_max=2000.0, in_stock=True),
    dict(q="75寸电视，预算5000", refused=True, category="tv",
         budget_max=5000.0, slots=[("screen_size_in", 75.0)]),
    # 目录扩容后确实有 1.5 匹（KR-35 / 3500W）且售价 2399 的在售机型，
    # 因此这里不再是拒答题，改为验证「预算+槽位都能对上」的正常推荐。
    dict(q="1.5匹空调，预算3000以内", refused=False, category="air_conditioner",
         budget_max=3000.0, slots=[("cooling_w", 3500.0)]),
    dict(q="空调故障代码 E5 怎么处理", mode="knowledge", category="air_conditioner"),
    dict(q="洗衣机不脱水怎么办", mode="knowledge", category="washer"),
    dict(q="冰箱说明书在哪里下载", mode="knowledge", category="refrigerator"),
    dict(q="如何清洗空调滤网", mode="knowledge", category="air_conditioner"),
]
