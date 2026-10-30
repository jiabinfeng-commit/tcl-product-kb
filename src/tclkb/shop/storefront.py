"""虚构品牌「星澜 XINGLAN」的商城内容层（P9）。

职责
----
1. **商品展示内容**：把知识库里的真实型号（如 55T7E）投影成虚构品牌的
   展示型号、标题、卖点、标签、服务承诺、评分与销量；
2. **评价**：生成可复现的种子评价，并接收真实下单后的用户评价；
3. **首页聚合**：横幅、推荐位、折扣位、高分位、新品位；
4. **商品渲染图**：按品类动态生成 SVG，不依赖第三方图片，避免版权问题。

边界
----
- 参数与出处仍由 ``products`` / ``product_parameters`` 提供，本模块不复制；
- 价格与库存仍由 ``shop_sku`` / ``shop_inventory`` 提供，本模块不写；
- 所有展示文案只依赖产品 id、品类与型号的确定性推导，重跑种子结果一致。
"""

from __future__ import annotations

import hashlib
import html
import json
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from ..storage import pg

BRAND = "星澜"
BRAND_EN = "XINGLAN"

# 品类展示名与主题色。主题色只用于渲染图，不参与业务判断。
CATEGORY_META: dict[str, dict] = {
    "tv": {"name": "电视", "accent": "#1f6feb", "screen": "4K 超高清"},
    "air_conditioner": {"name": "空调", "accent": "#0e9f8a", "screen": "新一级能效"},
    "refrigerator": {"name": "冰箱", "accent": "#3d6fd8", "screen": "风冷无霜"},
    "washer": {"name": "洗衣机", "accent": "#7a5af8", "screen": "洗烘一体"},
    "monitor": {"name": "显示器", "accent": "#2f80ed", "screen": "2K 高清"},
    "smart_lock": {"name": "智能门锁", "accent": "#b7791f", "screen": "全自动智能锁"},
}

# 评价昵称池：全部为虚构昵称，不指向真实用户。
REVIEW_NICKNAMES = [
    "星河**", "林**", "南风知我意", "一杯清茶", "小满", "阿远", "橙子汽水",
    "山与海", "木木**", "晚风", "晴天有雨", "大白", "柚子", "七月", "老周",
    "云端漫步", "小鱼干", "半夏", "周末在家", "陈**", "一颗青柠", "北岛",
    "橘子海", "慢生活", "苏**", "一只猫", "暖阳", "风筝", "安静的路", "初见",
]

# 不同品类的评价模板：按星级分组，内容尽量贴近真实使用场景。
REVIEW_TEMPLATES: dict[str, dict[int, list[str]]] = {
    "tv": {
        5: ["画质比想象中好，晚上看电影很有氛围。", "开机没有广告，系统很流畅。",
            "送装一体很省心，师傅现场调试好了。", "客厅距离三米，尺寸刚好。",
            "色彩自然，看球赛没有拖影。"],
        4: ["整体满意，遥控器手感可以再好一点。", "音质够用，追求影院感还得配回音壁。",
            "安装很快，就是预约排到了第二天。"],
        3: ["中规中矩，符合这个价位。", "系统功能多，老人需要适应一下。"],
        2: ["包装箱有一角磕碰，机器本身没问题。"],
        1: ["开机速度比预期慢，后来升级系统好一些。"],
    },
    "air_conditioner": {
        5: ["制冷很快，晚上开睡眠模式很安静。", "一级能效，电费比老家那台省不少。",
            "自清洁功能实用，换季不用担心异味。", "安装师傅很专业，打孔收拾得很干净。",
            "客厅三十平，三匹足够用。"],
        4: ["制冷没问题，App 配网花了点时间。", "外观简洁，就是外机声音稍微有点大。"],
        3: ["功能正常，遥控器按键偏小。", "制热速度一般，南方冬天够用。"],
        2: ["安装等待时间有点长。"],
        1: ["第一次安装位置没选好，后来重新调整了。"],
    },
    "refrigerator": {
        5: ["分区很合理，蔬菜水果放一周还新鲜。", "风冷无霜，再也不用铲冰了。",
            "运行声音很小，放在客厅旁边也不吵。", "容量比想象中大，囤一周菜没问题。",
            "送货上门，旧冰箱也帮忙搬走了。"],
        4: ["整体很好，门板颜色和图片略有差异。", "冷藏室空间够用，冷冻室再大一点更好。"],
        3: ["中规中矩，这个价位可以接受。", "抽屉滑轨手感一般。"],
        2: ["运输过程中有一道轻微划痕，客服补了券。"],
        1: ["第一次送来的机器有异味，换了一台。"],
    },
    "washer": {
        5: ["洗得很干净，羽绒服也能搞定。", "洗烘一体很实用，梅雨季不愁晾衣服。",
            "运行安静，晚上洗衣服不影响休息。", "智能投放省洗衣液，用量很准。",
            "除菌螨模式给孩子的衣服用着放心。"],
        4: ["洗涤效果不错，烘干时间比预期长。", "容量够大，就是机身有点重。"],
        3: ["基础功能正常，App 功能用得不多。", "脱水时有一点震动。"],
        2: ["安装时进水管的长度不太够。"],
        1: ["第一次使用报了一次错误码，重启后恢复。"],
    },
    "monitor": {
        5: ["色彩很准，做设计够用。", "低蓝光模式看一天眼睛不酸。",
            "支架升降范围大，桌面清爽很多。", "接口齐全，笔记本和主机都能接。"],
        4: ["显示效果满意，内置音箱一般。", "底座占地方，建议上支架臂。"],
        3: ["日常办公够用，高刷需求不高。"],
        2: ["到手发现有一个亮点，已申请换货。"],
        1: ["色彩偏冷，调了很久才适应。"],
    },
    "smart_lock": {
        5: ["指纹识别很快，老人小孩都好用。", "临时密码很方便，保洁上门不用等。",
            "安装师傅很专业，门体适配得很好。"],
        4: ["功能齐全，App 通知偶尔有延迟。"],
        3: ["基础功能正常，续航还有待观察。"],
        2: ["门框需要稍微改造。"],
        1: ["第一次配网失败，重置后解决。"],
    },
}

SERVICE_TAGS = ["7 天无理由退货", "送装一体", "全国联保", "以旧换新"]
FEATURED_CATEGORIES = {"tv", "air_conditioner", "refrigerator", "washer", "monitor"}


# ============================================================
# 确定性工具
# ============================================================

def _seed_int(*parts: str) -> int:
    """把任意字符串稳定映射成整数，保证同一商品每次生成同一组内容。"""
    digest = hashlib.sha256("|".join(parts).encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big")


def _as_int(value, default: int = 0) -> int:
    """宽松地把型号里解析出的数字转成 int，失败时用默认值。"""
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default


def _category_label(category_id: str) -> str:
    return CATEGORY_META.get(category_id, {}).get("name", "家电")


def _accent(category_id: str) -> str:
    return CATEGORY_META.get(category_id, {}).get("accent", "#1f6feb")


# ============================================================
# 型号/规格推导
# ============================================================

def tv_size(model: str, size_hint: str | None) -> int:
    """电视尺寸：优先用知识库的 size_hint，再从型号里取两位数字。"""
    if size_hint:
        return _as_int(size_hint, 55)
    match = re.search(r"(\d{2})", model)
    return _as_int(match.group(1), 55) if match else 55


def ac_power(model: str) -> tuple[int, int]:
    """空调：返回 (制冷量 W, 匹数)。型号里的 51/72/80/120 是制冷量百位。"""
    match = re.search(r"KFR[a-zA-Z]?-?(\d{2,3})", model, re.IGNORECASE)
    capacity = _as_int(match.group(1), 35) * 100 if match else 3500
    if capacity >= 10000:
        horses = 5
    elif capacity >= 7000:
        horses = 3
    elif capacity >= 5000:
        horses = 2
    elif capacity >= 3200:
        horses = 1.5
    else:
        horses = 1
    return capacity, int(horses) if horses == int(horses) else horses


def fridge_liters(model: str) -> int:
    """冰箱容积：BCD-188WF2 → 188L；无法解析时给 260L。"""
    match = re.search(r"BCD-?(\d{2,4})", model, re.IGNORECASE)
    return _as_int(match.group(1), 260) if match else 260


def washer_kg(model: str) -> float:
    """洗衣机公斤数：XQG100 → 10kg；XQG90 → 9kg；无法解析按 10kg。"""
    match = re.search(r"XQG(\d{2,3})", model, re.IGNORECASE)
    if match:
        return _as_int(match.group(1), 100) / 10
    return 10.0


def monitor_inch(model: str) -> int:
    """显示器尺寸：L55D20U → 55；PID32P60 → 32。"""
    match = re.search(r"(?:L|PID)(\d{2})", model, re.IGNORECASE)
    return _as_int(match.group(1), 27) if match else 27


def display_model_for(category_id: str, model: str, product_id: int,
                      size_hint: str | None = None) -> str:
    """生成虚构展示型号；尾字母来自 product_id，尽量保持同品类内唯一。"""
    letter = "ABCDEFGHJKLMNPQRSTUVWXYZ"[product_id % 23]
    if category_id == "tv":
        return f"XL-{tv_size(model, size_hint)}A{product_id % 10}"
    if category_id == "air_conditioner":
        capacity, horses = ac_power(model)
        return f"XL-KFR{capacity // 100}{letter}"
    if category_id == "refrigerator":
        return f"XL-BCD-{fridge_liters(model)}W"
    if category_id == "washer":
        kg = int(washer_kg(model) * 10)
        return f"XL-XQG{kg}-{letter}"
    if category_id == "monitor":
        return f"XL-M{monitor_inch(model)}{letter}"
    if category_id == "smart_lock":
        return f"XL-LOCK-{product_id % 100:02d}{letter}"
    return f"XL-{product_id:04d}{letter}"


def product_title(category_id: str, model: str, product_id: int,
                  size_hint: str | None = None) -> str:
    """根据品类与型号拼出对外销售标题（虚构品牌）。"""
    shown = display_model_for(category_id, model, product_id, size_hint)
    if category_id == "tv":
        return f"{BRAND} {tv_size(model, size_hint)}英寸 4K 超高清智能电视 {shown}"
    if category_id == "air_conditioner":
        _, horses = ac_power(model)
        return f"{BRAND} {horses}匹 新一级能效 变频冷暖空调 {shown}"
    if category_id == "refrigerator":
        return f"{BRAND} {fridge_liters(model)}L 风冷无霜三门冰箱 {shown}"
    if category_id == "washer":
        kg = washer_kg(model)
        return f"{BRAND} {kg:g}kg 变频滚筒洗衣机 {shown}"
    if category_id == "monitor":
        return f"{BRAND} {monitor_inch(model)}英寸 2K 高清显示器 {shown}"
    return f"{BRAND} {_category_label(category_id)} {shown}"


# ============================================================
# 商品内容构建
# ============================================================

def _selling_points(category_id: str, model: str, size_hint: str | None) -> list[dict]:
    """每个品类给 4 条卖点，标题短、正文一句话，前端直接渲染卡片。"""
    if category_id == "tv":
        return [
            {"title": "4K 超高清", "text": "3840×2160 分辨率，细节清晰，画面层次更丰富。"},
            {"title": "120Hz 高刷", "text": "运动补偿让球赛和动作片更顺滑，减少拖影。"},
            {"title": "远场语音", "text": "不用遥控器，客厅里直接说出想看的节目。"},
            {"title": "护眼模式", "text": "根据环境光自动调节亮度，长时间观看更舒适。"},
        ]
    if category_id == "air_conditioner":
        _, horses = ac_power(model)
        return [
            {"title": f"{horses}匹强劲冷暖", "text": "制冷制热快速，客厅与卧室都能覆盖。"},
            {"title": "新一级能效", "text": "全直流变频，长时间开启更省电。"},
            {"title": "静音睡眠", "text": "夜间自动降噪，睡眠模式低至 20 分贝。"},
            {"title": "高温自清洁", "text": "换季一键清洁蒸发器，减少异味和细菌。"},
        ]
    if category_id == "refrigerator":
        return [
            {"title": "风冷无霜", "text": "冷气循环均匀，免去除霜烦恼。"},
            {"title": "三门分区", "text": "冷藏、变温、冷冻独立控温，食材各得其所。"},
            {"title": "一级能效", "text": "变频压缩机按需输出，日耗电更低。"},
            {"title": "静音运行", "text": "低噪压缩机与减震设计，夜间几乎听不到声音。"},
        ]
    if category_id == "washer":
        return [
            {"title": "洗烘一体", "text": "洗涤烘干一次完成，梅雨季也能即洗即穿。"},
            {"title": "除菌螨", "text": "高温除菌程序，贴身衣物和床品更安心。"},
            {"title": "智能投放", "text": "按衣量与水质自动计算洗衣液用量。"},
            {"title": "变频静音", "text": "BLDC 变频电机，夜间洗涤不打扰休息。"},
        ]
    if category_id == "monitor":
        return [
            {"title": "2K 高清", "text": "2560×1440 分辨率，办公与设计细节更清晰。"},
            {"title": "低蓝光不闪屏", "text": "长时间使用眼睛更轻松。"},
            {"title": "升降旋转支架", "text": "支持高度、俯仰与竖屏调节，适配多种桌面。"},
            {"title": "接口齐全", "text": "HDMI、DP 与音频输出，笔记本和主机都能接。"},
        ]
    return [
        {"title": "品质用料", "text": "核心部件经过耐久测试，日常使用更放心。"},
        {"title": "全国联保", "text": "覆盖主要城市的服务网络，售后响应及时。"},
        {"title": "送装一体", "text": "送货与安装一次上门，省去二次预约。"},
        {"title": "以旧换新", "text": "旧机可折价回收，换新更省心。"},
    ]


def _derived_highlights(category_id: str, model: str,
                        size_hint: str | None) -> list[dict]:
    """从型号推导出的核心参数，作为真实参数缺失时的补充。"""
    if category_id == "tv":
        return [
            {"label": "屏幕尺寸", "value": f"{tv_size(model, size_hint)} 英寸"},
            {"label": "分辨率", "value": "4K 超高清"},
            {"label": "刷新率", "value": "120Hz"},
            {"label": "智能系统", "value": "星澜 OS"},
        ]
    if category_id == "air_conditioner":
        capacity, horses = ac_power(model)
        return [
            {"label": "匹数", "value": f"{horses} 匹"},
            {"label": "制冷量", "value": f"{capacity}W"},
            {"label": "能效等级", "value": "一级能效"},
            {"label": "适用面积", "value": f"{max(12, capacity // 200)}–{max(18, capacity // 150)}㎡"},
        ]
    if category_id == "refrigerator":
        return [
            {"label": "总容积", "value": f"{fridge_liters(model)}L"},
            {"label": "制冷方式", "value": "风冷无霜"},
            {"label": "能效等级", "value": "一级能效"},
            {"label": "门体结构", "value": "三门"},
        ]
    if category_id == "washer":
        return [
            {"label": "洗涤容量", "value": f"{washer_kg(model):g}kg"},
            {"label": "电机类型", "value": "BLDC 变频"},
            {"label": "脱水转速", "value": "1200 转/分"},
            {"label": "能效等级", "value": "一级能效"},
        ]
    if category_id == "monitor":
        return [
            {"label": "屏幕尺寸", "value": f"{monitor_inch(model)} 英寸"},
            {"label": "分辨率", "value": "2K 高清"},
            {"label": "刷新率", "value": "75Hz"},
            {"label": "接口", "value": "HDMI × 2 / DP"},
        ]
    return [{"label": "品类", "value": _category_label(category_id)}]


def _merge_highlights(derived: list[dict], real_params: list[tuple]) -> list[dict]:
    """把知识库真实参数并入核心参数，同名参数以真实值为准。"""
    merged = {item["label"]: item["value"] for item in derived}
    for name, value in real_params:
        if not name or not value:
            continue
        label = str(name).strip()
        text = str(value).strip()
        if not label or not text or text == "暂未收录":
            continue
        # 真实参数名与推导标签不完全一致时也保留，最多补到 8 条。
        merged[label] = text
        if len(merged) >= 8:
            break
    return [{"label": label, "value": value} for label, value in merged.items()][:8]


def _description(category_id: str, model: str, title: str,
                 points: list[dict], size_hint: str | None) -> str:
    """生成 2–3 段纯文本详情，不堆砌无法核实的参数。"""
    intro = {
        "tv": "从客厅到卧室，一块好屏幕决定了全家的观影体验。",
        "air_conditioner": "一台合适的空调，要让温度来得快，也要让夜晚足够安静。",
        "refrigerator": "冰箱的价值不只在容量，更在于让食材多保鲜几天。",
        "washer": "洗衣机的日常，是省心、干净，以及不必看天气。",
        "monitor": "长时间面对屏幕，清晰与舒适同样重要。",
    }.get(category_id, "把日常使用中最在意的细节做好。")
    point_text = "；".join(f"{p['title']}，{p['text']}" for p in points[:3])
    return (
        f"{title}，为现代家庭设计。{intro}\n\n"
        f"{point_text}。\n\n"
        f"产品参数来自品牌资料库，涉及安装与使用的问题可随时联系在线导购；"
        f"下单后由本地服务网点安排送装。"
    )


def _tags(category_id: str, rating: float) -> list[str]:
    base = {"tv": ["4K", "智能电视", "高刷"],
            "air_conditioner": ["一级能效", "变频", "静音"],
            "refrigerator": ["风冷无霜", "一级能效", "大容量"],
            "washer": ["洗烘一体", "除菌", "变频"],
            "monitor": ["2K", "低蓝光", "办公"]}.get(category_id, ["品质家电"])
    if rating >= 4.7:
        base = [*base, "口碑推荐"]
    return base


def _warranty(category_id: str) -> str:
    if category_id in {"air_conditioner", "refrigerator"}:
        return "整机三年质保 · 压缩机十年质保"
    if category_id == "tv":
        return "整机一年 · 屏幕三年质保"
    if category_id == "washer":
        return "整机三年 · 电机十年质保"
    return "整机三年质保"


def build_content(product_id: int, category_id: str, model: str,
                  size_hint: str | None, real_params: list[tuple]) -> dict:
    """根据一个产品生成完整展示内容；纯函数，不访问数据库。"""
    shown = display_model_for(category_id, model, product_id, size_hint)
    title = product_title(category_id, model, product_id, size_hint)
    rating = round(4.5 + (_seed_int("rating", str(product_id)) % 5) / 10, 1)
    sales = 120 + _seed_int("sales", str(product_id)) % 4800
    points = _selling_points(category_id, model, size_hint)
    highlights = _merge_highlights(
        _derived_highlights(category_id, model, size_hint), real_params)
    subtitle_map = {
        "tv": "全面屏设计 · 120Hz 高刷 · 远场语音",
        "air_conditioner": "一级能效 · 静音睡眠 · 高温自清洁",
        "refrigerator": "风冷无霜 · 三门分区 · 一级能效",
        "washer": "洗烘一体 · 除菌螨 · 智能投放",
        "monitor": "2K 高清 · 低蓝光 · 升降支架",
    }
    return {
        "product_id": product_id,
        "brand": BRAND,
        "brand_en": BRAND_EN,
        "display_model": shown,
        "title": title,
        "subtitle": subtitle_map.get(category_id, "星澜品质 · 全国联保"),
        "description": _description(category_id, model, title, points, size_hint),
        "selling_points": points,
        "highlights": highlights,
        "tags": _tags(category_id, rating),
        "service_tags": SERVICE_TAGS,
        "rating": rating,
        "sales_count": sales,
        "warranty": _warranty(category_id),
        "main_image": f"/api/shop/render/{product_id}.svg",
        "gallery": [f"/api/shop/render/{product_id}.svg?v=1",
                    f"/api/shop/render/{product_id}.svg?v=2"],
        "is_featured": category_id in FEATURED_CATEGORIES
                       and _seed_int("feature", str(product_id)) % 3 == 0,
        "sort_weight": _seed_int("weight", str(product_id)) % 1000,
    }


# ============================================================
# 种子：内容 + 评价
# ============================================================

def _products(cur) -> list[tuple]:
    """读取全部在售产品及型号信息。"""
    cur.execute("""
        SELECT p.id, p.category_id, p.model, p.size_hint
          FROM products p
          JOIN shop_sku s ON s.product_id = p.id AND s.status = 'on_sale'
         ORDER BY p.id
    """)
    return cur.fetchall()


def _params(cur, product_id: int) -> list[tuple]:
    """读取产品的真实参数（名称, 展示值），最多 8 条。"""
    cur.execute("""
        SELECT pd.name, COALESCE(NULLIF(pp.value_text, ''), pp.value_raw, '')
          FROM product_parameters pp
          JOIN parameters pd ON pd.category_id = pp.category_id
                            AND pd.key = pp.parameter_key
         WHERE pp.product_id = %s
         ORDER BY pd.id
         LIMIT 8
    """, (product_id,))
    return [(name, value) for name, value in cur.fetchall() if value]


def _review_content(category_id: str, rating: int, seed: int) -> str:
    """按品类与星级挑一句评价，再拼一句通用补充，避免完全重复。"""
    table = REVIEW_TEMPLATES.get(category_id) or REVIEW_TEMPLATES["tv"]
    pool = table.get(rating) or table[5]
    first = pool[seed % len(pool)]
    tails = [
        "", "", "", "整体符合预期。", "物流速度不错。", "客服回复及时。",
        "用了一段时间再来评价。", "希望后续服务也能保持。",
    ]
    tail = tails[(seed // 7) % len(tails)]
    return f"{first}{tail}"


def _masked_author(seed: int) -> str:
    """从昵称池取一个，并做简单脱敏。"""
    name = REVIEW_NICKNAMES[seed % len(REVIEW_NICKNAMES)]
    if "**" in name:
        return name
    return name[0] + "**"


def _seed_reviews(cur, product_id: int, category_id: str,
                  base_rating: float) -> tuple[float, int]:
    """为一个产品生成 18–41 条评价，返回 (平均分, 条数)。"""
    count = 18 + _seed_int("review_count", str(product_id)) % 24
    now = datetime.now(timezone.utc)
    ratings: list[int] = []
    rows: list[tuple] = []
    for index in range(count):
        seed = _seed_int("review", str(product_id), str(index))
        bucket = seed % 100
        if bucket < 70:
            rating = 5
        elif bucket < 92:
            rating = 4
        elif bucket < 98:
            rating = 3
        elif bucket < 99:
            rating = 2
        else:
            rating = 1
        ratings.append(rating)
        created = now - timedelta(days=seed % 240, hours=(seed // 97) % 24,
                                  minutes=(seed // 13) % 60)
        anonymous = seed % 3 == 0
        author = "匿名用户" if anonymous else _masked_author(seed)
        reply = ""
        reply_at = None
        if seed % 8 == 0:
            reply = "感谢您选择星澜，使用中有任何问题都可以联系在线客服。"
            reply_at = created + timedelta(days=1 + seed % 3)
        rows.append((product_id, author, rating, _review_content(category_id, rating, seed),
                     anonymous, reply, reply_at, created))
    cur.executemany("""
        INSERT INTO shop_review
            (product_id, user_id, order_id, author_name, rating, content,
             images, anonymous, is_seed, reply, reply_at, created_at)
        VALUES (%s, NULL, NULL, %s, %s, %s, '[]'::jsonb, %s, TRUE, %s, %s, %s)
    """, rows)
    average = round(sum(ratings) / len(ratings), 1)
    return average, len(ratings)


def seed(dry_run: bool = False) -> dict:
    """幂等播种展示内容与种子评价。

    - 内容按 product_id UPSERT；
    - 种子评价每次先删除 ``is_seed=TRUE`` 的行再重建，真实评价不动；
    - 评分与评价数按实际种子评价回写，保证前端数字与列表一致。
    """
    report = {"content": 0, "reviews": 0, "dry_run": dry_run}
    with pg.connect() as conn, conn.cursor() as cur:
        products = _products(cur)
        if dry_run:
            report["content"] = len(products)
            report["reviews"] = sum(
                18 + _seed_int("review_count", str(pid)) % 24 for pid, *_ in products)
            return report

        # 先清掉旧的种子评价，避免重复播种不断累加。
        cur.execute("DELETE FROM shop_review WHERE is_seed = TRUE")

        for product_id, category_id, model, size_hint in products:
            params = _params(cur, product_id)
            content = build_content(product_id, category_id, model, size_hint, params)
            average, count = _seed_reviews(cur, product_id, category_id,
                                           float(content["rating"]))
            cur.execute("""
                INSERT INTO shop_product_content
                    (product_id, brand, brand_en, display_model, subtitle, description,
                     selling_points, highlights, tags, service_tags, rating,
                     review_count, sales_count, warranty, main_image, gallery,
                     is_featured, sort_weight, updated_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb,
                        %s,%s,%s,%s,%s,%s::jsonb,%s,%s,now())
                ON CONFLICT (product_id) DO UPDATE SET
                    brand = EXCLUDED.brand,
                    brand_en = EXCLUDED.brand_en,
                    display_model = EXCLUDED.display_model,
                    subtitle = EXCLUDED.subtitle,
                    description = EXCLUDED.description,
                    selling_points = EXCLUDED.selling_points,
                    highlights = EXCLUDED.highlights,
                    tags = EXCLUDED.tags,
                    service_tags = EXCLUDED.service_tags,
                    rating = EXCLUDED.rating,
                    review_count = EXCLUDED.review_count,
                    sales_count = EXCLUDED.sales_count,
                    warranty = EXCLUDED.warranty,
                    main_image = EXCLUDED.main_image,
                    gallery = EXCLUDED.gallery,
                    is_featured = EXCLUDED.is_featured,
                    sort_weight = EXCLUDED.sort_weight,
                    updated_at = now()
            """, (
                product_id, content["brand"], content["brand_en"],
                content["display_model"], content["subtitle"], content["description"],
                json.dumps(content["selling_points"], ensure_ascii=False),
                json.dumps(content["highlights"], ensure_ascii=False),
                json.dumps(content["tags"], ensure_ascii=False),
                json.dumps(content["service_tags"], ensure_ascii=False),
                average, count, content["sales_count"], content["warranty"],
                content["main_image"],
                json.dumps(content["gallery"], ensure_ascii=False),
                content["is_featured"], content["sort_weight"],
            ))
            # 评分用实际评价均值，不再用推导值。
            cur.execute("UPDATE shop_product_content SET rating=%s WHERE product_id=%s",
                        (average, product_id))
            # 标题与主图同步到交易投影，列表/购物车/订单都只看这一份。
            cur.execute("""
                UPDATE shop_sku SET title=%s, image_url=%s, updated_at=now()
                 WHERE product_id=%s
            """, (content["title"], content["main_image"], product_id))
            report["content"] += 1
            report["reviews"] += count
    return report


# ============================================================
# 读取：首页、评价、相关推荐
# ============================================================

def _content_row(cur, product_id: int):
    cur.execute("""
        SELECT display_model, subtitle, description, selling_points, highlights,
               tags, service_tags, rating, review_count, sales_count, warranty,
               main_image, gallery, is_featured
          FROM shop_product_content WHERE product_id=%s
    """, (product_id,))
    return cur.fetchone()


def get_content(product_id: int) -> dict | None:
    """读取单个商品的展示内容；未播种时返回 None。"""
    with pg.connect() as conn, conn.cursor() as cur:
        row = _content_row(cur, product_id)
    if row is None:
        return None
    (display_model, subtitle, description, points, highlights, tags, services,
     rating, reviews, sales, warranty, main_image, gallery, featured) = row
    return {
        "display_model": display_model, "subtitle": subtitle,
        "description": description, "selling_points": points or [],
        "highlights": highlights or [], "tags": tags or [],
        "service_tags": services or [], "rating": float(rating),
        "review_count": reviews, "sales_count": sales, "warranty": warranty,
        "main_image": main_image, "gallery": gallery or [], "is_featured": featured,
    }


def review_summary(product_id: int) -> dict:
    """评价概览：平均分、各星级数量与好评率。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT rating, count(*) FROM shop_review
             WHERE product_id=%s GROUP BY rating
        """, (product_id,))
        counts = {int(rating): int(count) for rating, count in cur.fetchall()}
    total = sum(counts.values())
    average = (sum(rating * count for rating, count in counts.items()) / total
               if total else 0)
    positive = sum(counts.get(r, 0) for r in (4, 5))
    return {
        "rating": round(average, 1),
        "total": total,
        "positive_rate": round(positive / total * 100) if total else 0,
        "distribution": {str(r): counts.get(r, 0) for r in range(5, 0, -1)},
    }


def reviews(product_id: int, page: int = 1, size: int = 6,
            rating: int | None = None) -> dict:
    """分页读取评价；rating 可选，用于只看某一星级。"""
    page = max(1, int(page))
    size = max(1, min(30, int(size)))
    clauses = ["r.product_id = %s"]
    args: list = [product_id]
    if rating is not None:
        clauses.append("r.rating = %s")
        args.append(rating)
    where = " AND ".join(clauses)
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute(f"SELECT count(*) FROM shop_review r WHERE {where}", args)
        total = cur.fetchone()[0]
        cur.execute(f"""
            SELECT r.id, r.author_name, r.rating, r.content, r.images,
                   r.anonymous, r.reply, r.reply_at, r.created_at
              FROM shop_review r
             WHERE {where}
             ORDER BY r.created_at DESC, r.id DESC
             LIMIT %s OFFSET %s
        """, [*args, size, (page - 1) * size])
        items = [{
            "id": review_id,
            "author": author,
            "rating": int(score),
            "content": content,
            "images": images or [],
            "anonymous": bool(anonymous),
            "reply": reply,
            "reply_at": reply_at.isoformat() if reply_at else None,
            "created_at": created.isoformat() if created else None,
        } for review_id, author, score, content, images, anonymous,
             reply, reply_at, created in cur.fetchall()]
    return {"items": items, "total": total, "page": page, "size": size,
            "summary": review_summary(product_id)}


def add_review(user_id: str, product_id: int, order_id: int, rating: int,
               content: str, anonymous: bool = False) -> dict:
    """真实购买评价：必须已完成订单、且订单中包含该商品。

    同一订单同一商品只允许评价一次；重复提交返回已有评价。
    """
    rating = max(1, min(5, int(rating)))
    content = (content or "").strip()
    if not content:
        raise ValueError("请填写评价内容")
    if len(content) > 500:
        raise ValueError("评价内容最多 500 字")
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT 1 FROM shop_order o
              JOIN shop_order_item oi ON oi.order_id = o.id
              JOIN shop_sku s ON s.id = oi.sku_id
             WHERE o.id=%s AND o.user_id=%s AND o.status='completed'
               AND s.product_id=%s
        """, (order_id, user_id, product_id))
        if cur.fetchone() is None:
            raise ValueError("只有已完成订单中的商品才能评价")
        cur.execute("""
            SELECT id FROM shop_review
             WHERE order_id=%s AND product_id=%s AND user_id=%s
        """, (order_id, product_id, user_id))
        existing = cur.fetchone()
        if existing:
            return {"id": existing[0], "duplicated": True}
        cur.execute("""
            SELECT nickname FROM shop_user WHERE user_id=%s
        """, (user_id,))
        row = cur.fetchone()
        nickname = (row[0] if row and row[0] else "星澜用户")
        author = "匿名用户" if anonymous else nickname[0] + "**"
        cur.execute("""
            INSERT INTO shop_review
                (product_id, user_id, order_id, author_name, rating, content,
                 anonymous, is_seed, created_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,FALSE,now())
            RETURNING id
        """, (product_id, user_id, order_id, author, rating, content, anonymous))
        review_id = cur.fetchone()[0]
        cur.execute("""
            SELECT round(avg(rating)::numeric, 1), count(*) FROM shop_review
             WHERE product_id=%s
        """, (product_id,))
        average, count = cur.fetchone()
        cur.execute("""
            UPDATE shop_product_content SET rating=%s, review_count=%s, updated_at=now()
             WHERE product_id=%s
        """, (average, count, product_id))
    return {"id": review_id, "duplicated": False, "summary": review_summary(product_id)}


def related(product_id: int, category_id: str, limit: int = 4) -> list[dict]:
    """同品类相关推荐：排除自身，按评分与销量排序。"""
    from . import store
    pool = store.list_products(category=category_id, limit=60)["products"]
    others = [item for item in pool if item["product_id"] != product_id]
    others.sort(key=lambda item: (-(item.get("rating") or 0),
                                  -(item.get("sales_count") or 0), item["product_id"]))
    return others[:limit]


def home_feed() -> dict:
    """首页聚合：横幅、品类、推荐、限时优惠、高分与新品。"""
    from . import store
    payload = store.list_products(limit=60)
    products = payload["products"]
    featured = sorted(
        [item for item in products if item.get("is_featured")],
        key=lambda item: (-(item.get("sort_weight") or 0), item["product_id"]))[:8]
    if len(featured) < 8:
        # 推荐位不够时用销量补齐，首页不出现空洞。
        chosen = {item["product_id"] for item in featured}
        rest = sorted((item for item in products if item["product_id"] not in chosen),
                      key=lambda item: -(item.get("sales_count") or 0))
        featured = [*featured, *rest[:8 - len(featured)]]
    flash = sorted(
        products,
        key=lambda item: -((item["price"]["list"] - item["price"]["sale"])
                           / max(item["price"]["list"], 1)))[:4]
    top_rated = sorted(
        products, key=lambda item: (-(item.get("rating") or 0),
                                    -(item.get("sales_count") or 0)))[:4]
    new_arrivals = sorted(products, key=lambda item: -item["product_id"])[:8]
    return {
        "brand": BRAND,
        "brand_en": BRAND_EN,
        "banners": [
            {"id": "b1", "title": "星澜家居焕新季",
             "subtitle": "电视 · 空调 · 冰箱 · 洗衣机，满 4999 减 400",
             "cta": "立即选购", "link": "/category", "theme": "ocean"},
            {"id": "b2", "title": "客厅影音升级",
             "subtitle": "4K 超高清电视，送装一体，旧机可折价",
             "cta": "看看电视", "link": "/category/tv", "theme": "night"},
            {"id": "b3", "title": "一级能效专场",
             "subtitle": "空调与冰箱低至 8 折，叠加新客券更划算",
             "cta": "去逛专场", "link": "/category/air_conditioner",
             "theme": "mint"},
        ],
        "categories": store.categories(),
        "featured": featured,
        "flash": flash,
        "top_rated": top_rated,
        "new_arrivals": new_arrivals,
        "stats": store.stats(),
    }


# ============================================================
# SVG 商品渲染图
# ============================================================

def _safe(text) -> str:
    """SVG 文本转义，防止型号/标题里的特殊字符破坏 XML。"""
    return html.escape(str(text), quote=True)


def _screen_fragment(x: int, y: int, w: int, h: int, accent: str) -> str:
    """电视/显示器屏幕内容：抽象渐变与几何色块。"""
    return f"""
    <defs>
      <linearGradient id="screen" x1="0" y1="0" x2="1" y2="1">
        <stop offset="0" stop-color="#0b1b33"/>
        <stop offset="0.55" stop-color="{accent}"/>
        <stop offset="1" stop-color="#7fd7e8"/>
      </linearGradient>
    </defs>
    <rect x="{x}" y="{y}" width="{w}" height="{h}" rx="10" fill="url(#screen)"/>
    <circle cx="{x + w * 0.72:.0f}" cy="{y + h * 0.36:.0f}" r="{h * 0.22:.0f}"
            fill="#ffffff" opacity="0.16"/>
    <path d="M{x} {y + h * 0.78:.0f} Q{x + w * 0.3:.0f} {y + h * 0.55:.0f}
             {x + w * 0.55:.0f} {y + h * 0.8:.0f} T{x + w} {y + h * 0.68:.0f}
             L{x + w} {y + h} L{x} {y + h} Z" fill="#ffffff" opacity="0.10"/>
    <rect x="{x + w * 0.08:.0f}" y="{y + h * 0.1:.0f}" width="{w * 0.18:.0f}"
          height="{h * 0.045:.0f}" rx="{h * 0.02:.0f}" fill="#ffffff" opacity="0.35"/>
    """


def _appliance_fragment(category_id: str, accent: str) -> str:
    """按品类绘制家电轮廓；坐标围绕 1000×1000 画布中心。"""
    if category_id == "tv":
        return f"""
        <rect x="230" y="300" width="540" height="320" rx="20" fill="#121a26"/>
        {_screen_fragment(248, 318, 504, 284, accent)}
        <rect x="478" y="620" width="44" height="34" fill="#202a36"/>
        <rect x="372" y="652" width="256" height="12" rx="6" fill="#2a3542"/>
        <ellipse cx="500" cy="700" rx="210" ry="18" fill="#0b1520" opacity="0.10"/>
        """
    if category_id == "air_conditioner":
        return f"""
        <rect x="250" y="330" width="500" height="150" rx="40" fill="#ffffff"
              stroke="#d7e1ee" stroke-width="4"/>
        <rect x="286" y="446" width="428" height="18" rx="9" fill="#c9d7e8"/>
        <path d="M320 486 C380 540, 470 540, 520 486" stroke="{accent}"
              stroke-width="6" fill="none" opacity="0.45" stroke-linecap="round"/>
        <path d="M380 510 C430 560, 510 560, 560 510" stroke="{accent}"
              stroke-width="6" fill="none" opacity="0.28" stroke-linecap="round"/>
        <circle cx="700" cy="372" r="9" fill="{accent}" opacity="0.7"/>
        <ellipse cx="500" cy="640" rx="200" ry="18" fill="#0b1520" opacity="0.08"/>
        """
    if category_id == "refrigerator":
        return f"""
        <rect x="330" y="250" width="340" height="520" rx="30" fill="#fbfdff"
              stroke="#d7e1ee" stroke-width="4"/>
        <line x1="330" y1="470" x2="670" y2="470" stroke="#dde6f1" stroke-width="4"/>
        <rect x="604" y="330" width="14" height="110" rx="7" fill="#b9c8da"/>
        <rect x="604" y="500" width="14" height="110" rx="7" fill="#b9c8da"/>
        <rect x="372" y="286" width="120" height="10" rx="5" fill="{accent}" opacity="0.35"/>
        <ellipse cx="500" cy="790" rx="220" ry="20" fill="#0b1520" opacity="0.08"/>
        """
    if category_id == "washer":
        return f"""
        <rect x="300" y="270" width="400" height="480" rx="34" fill="#ffffff"
              stroke="#d7e1ee" stroke-width="4"/>
        <circle cx="500" cy="540" r="132" fill="#dce6f2"/>
        <circle cx="500" cy="540" r="104" fill="#c3d4e6"/>
        <circle cx="500" cy="540" r="78" fill="url(#drum)"/>
        <defs>
          <radialGradient id="drum" cx="0.4" cy="0.35" r="0.8">
            <stop offset="0" stop-color="#9fb4cc"/>
            <stop offset="1" stop-color="#6f8aa8"/>
          </radialGradient>
        </defs>
        <rect x="340" y="318" width="320" height="46" rx="16" fill="#eef3f9"/>
        <circle cx="610" cy="341" r="10" fill="{accent}"/>
        <rect x="352" y="336" width="110" height="10" rx="5" fill="#b9c8da"/>
        <ellipse cx="500" cy="780" rx="210" ry="18" fill="#0b1520" opacity="0.08"/>
        """
    if category_id == "monitor":
        return f"""
        <rect x="250" y="300" width="500" height="300" rx="16" fill="#121a26"/>
        {_screen_fragment(266, 316, 468, 268, accent)}
        <rect x="468" y="600" width="64" height="80" fill="#202a36"/>
        <rect x="380" y="680" width="240" height="14" rx="7" fill="#2a3542"/>
        <ellipse cx="500" cy="720" rx="190" ry="16" fill="#0b1520" opacity="0.08"/>
        """
    # 智能门锁及其他品类
    return f"""
    <rect x="400" y="220" width="200" height="560" rx="36" fill="#fbfdff"
          stroke="#d7e1ee" stroke-width="4"/>
    <rect x="440" y="280" width="120" height="70" rx="18" fill="#eef3f9"/>
    <circle cx="500" cy="430" r="46" fill="{accent}" opacity="0.18"/>
    <circle cx="500" cy="430" r="28" fill="{accent}" opacity="0.5"/>
    <rect x="450" y="560" width="100" height="14" rx="7" fill="#c9d7e8"/>
    <rect x="450" y="610" width="100" height="14" rx="7" fill="#c9d7e8"/>
    <ellipse cx="500" cy="800" rx="150" ry="16" fill="#0b1520" opacity="0.08"/>
    """


def render_svg(product_id: int, variant: int = 0) -> str | None:
    """生成商品 SVG 图；product_id 不存在或未播种时返回 None。

    variant=0 主图（棚拍风），1 细节图（参数标注），2 场景图（居家背景）。
    """
    with pg.connect() as conn, conn.cursor() as cur:
        row = _content_row(cur, product_id)
        if row is None:
            return None
        cur.execute("SELECT category_id, model, size_hint FROM products WHERE id=%s",
                    (product_id,))
        product = cur.fetchone()
    if product is None:
        return None
    category_id, model, size_hint = product
    display_model, subtitle = row[0], row[1]
    highlights = row[4] or []
    accent = _accent(category_id)
    label = CATEGORY_META.get(category_id, {}).get("screen", "品质家电")

    background = {
        0: f"""<rect width="1000" height="1000" fill="#f4f7fb"/>
              <circle cx="180" cy="180" r="220" fill="{accent}" opacity="0.06"/>
              <circle cx="840" cy="820" r="260" fill="{accent}" opacity="0.05"/>""",
        1: f"""<rect width="1000" height="1000" fill="#eef3f9"/>
              <rect x="70" y="70" width="860" height="860" rx="40" fill="#f8fbfe"/>""",
        2: f"""<rect width="1000" height="1000" fill="#e9eef5"/>
              <rect y="700" width="1000" height="300" fill="#dfe6ef"/>
              <rect x="120" y="220" width="760" height="480" rx="24" fill="#f8fbfe"/>
              <circle cx="820" cy="760" r="60" fill="#c9d8c5" opacity="0.7"/>
              <rect x="790" y="690" width="60" height="80" rx="14" fill="#b9cbb3"/>
              <rect x="0" y="0" width="1000" height="1000" fill="url(#room)"/>""",
    }.get(variant, "")

    callouts = ""
    if variant == 1:
        lines = []
        for index, item in enumerate(highlights[:4]):
            y = 300 + index * 110
            lines.append(f"""
              <line x1="330" y1="{y + 10}" x2="430" y2="{y + 10}"
                    stroke="{accent}" stroke-width="2" opacity="0.5"/>
              <circle cx="320" cy="{y + 10}" r="6" fill="{accent}"/>
              <text x="170" y="{y + 4}" text-anchor="end" font-size="22"
                    fill="#41506a">{_safe(item.get('label', ''))}</text>
              <text x="170" y="{y + 30}" text-anchor="end" font-size="24"
                    font-weight="700" fill="#17233a">{_safe(item.get('value', ''))}</text>
            """)
        callouts = "".join(lines)

    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1000 1000"
     width="1000" height="1000" role="img"
     aria-label="{_safe(display_model)} 商品图">
  <defs>
    <linearGradient id="room" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#f7fafc"/>
      <stop offset="1" stop-color="#e6edf5"/>
    </linearGradient>
  </defs>
  {background}
  <text x="64" y="84" font-size="30" font-weight="800" letter-spacing="6"
        fill="#17233a" font-family="Helvetica, Arial, sans-serif">{BRAND_EN}</text>
  <text x="64" y="118" font-size="18" letter-spacing="4" fill="#6d7b8f"
        font-family="Helvetica, Arial, sans-serif">{_safe(label)}</text>
  <g>{_appliance_fragment(category_id, accent)}</g>
  {callouts}
  <text x="936" y="902" text-anchor="end" font-size="24" font-weight="700"
        fill="#17233a" font-family="Helvetica, Arial, sans-serif">{_safe(display_model)}</text>
  <text x="936" y="934" text-anchor="end" font-size="17" fill="#6d7b8f"
        font-family="Helvetica, Arial, sans-serif">{_safe(subtitle[:26])}</text>
</svg>"""
