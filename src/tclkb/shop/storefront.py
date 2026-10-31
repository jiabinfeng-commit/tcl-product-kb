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

# 商品渲染图版本号：写进图片 URL 的 r 参数，专门用来击穿浏览器缓存。
# 渲染图响应带 Cache-Control: max-age=86400，只改后端画法而不改 URL，
# 用户浏览器会继续拿旧图一整天；因此每次调整画法就把这个数字 +1。
RENDER_URL_VERSION = "2"


def render_url(product_id: int, variant: int = 0) -> str:
    """商品渲染图的相对地址（前端按 API_BASE 拼接）。

    参数：
        product_id  商品主键；
        variant     0 主图 / 1 细节图 / 2 场景图。主图不带 v 参数，
                    与后端默认值一致，URL 更短也更好读。
    """
    if variant:
        return f"/api/shop/render/{product_id}.svg?v={variant}&r={RENDER_URL_VERSION}"
    return f"/api/shop/render/{product_id}.svg?r={RENDER_URL_VERSION}"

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

def tv_size(model: str, size_hint: str | None) -> int | None:
    """电视尺寸（英寸）：size_hint 优先，其次只认型号开头（可带 L/PID 前缀）的两位数字。

    为什么不能全型号搜索数字：扩容后出现的 Q8E、X11、G90L 等型号里，
    数字不是尺寸档位（X11 不是 11 寸电视），用 search 会造出
    「星澜 11 英寸 4K 电视」这种不存在的商品。拿不准时返回 None，
    由上层写「暂未收录」，宁缺毋滥。
    """
    hint = _as_int(size_hint, 0) if size_hint else 0
    if hint:
        return hint
    match = re.match(r"^(?:PID|L)?(\d{2})", model or "")
    return int(match.group(1)) if match else None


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
        # 尺寸可确定时把档位写进型号（XL-75A5）；确定不了用商品号占位，
        # 绝不猜一个尺寸，避免展示型号与真实商品对不上。
        size = tv_size(model, size_hint)
        code = size if size else f"TV{product_id % 100:02d}"
        return f"XL-{code}A{product_id % 10}"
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
        size = tv_size(model, size_hint)
        # 尺寸未知时标题不写英寸数（不虚构规格），只保留「4K 超高清智能电视」。
        prefix = f"{size}英寸 " if size else ""
        return f"{BRAND} {prefix}4K 超高清智能电视 {shown}"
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
        size = tv_size(model, size_hint)
        return [
            {"label": "屏幕尺寸", "value": f"{size} 英寸" if size else "暂未收录"},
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
        "main_image": render_url(product_id, 0),
        "gallery": [render_url(product_id, 1), render_url(product_id, 2)],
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


# ============================================================
# SVG 商品渲染图
# ============================================================
#
# 设计取舍（为什么不做「真实照片」）：
#   1) 全店品牌是虚构的（星澜 / XINGLAN），贴真实厂商照片等于把真实品牌
#      的机身上 logo 带进页面，与虚构口径冲突；
#   2) 没有可商用的图片源，抓图也不在本次改造范围内；
#   3) 所以商品图由后端**确定性生成 SVG**：同一 product_id 永远得到同一张图，
#      不依赖网络、不占磁盘、可缓存。
#
# 前端给渲染图加了 mix-blend-mode: multiply（见 styles.css），
# 因此这里**不铺整块背景色**——只用柔光、投影和细线构形，
# 深色卡片底上不会出现一块浅色矩形。

# 每个品类的候选配色组：(主色, 辅色)。
# 同品类内按 product_id 轮换，让商品卡在列表里呈现不同色调 ——
# 这是「没有真实照片时」最有效的差异化手段，且不引入任何外部资源。
PRODUCT_TONES: dict[str, list[tuple[str, str]]] = {
    "tv": [("#1f6feb", "#8fd6ee"), ("#28407a", "#9cc3ff"),
           ("#0f5f86", "#8adbe6"), ("#4b3fa0", "#b3a6ff")],
    "air_conditioner": [("#0e9f8a", "#9be7d8"), ("#147d8a", "#a7dfe8"),
                        ("#3c8f6a", "#b8e6c9"), ("#1b6f9c", "#9ed4ec")],
    "refrigerator": [("#3d6fd8", "#a9c4ff"), ("#2b7a9c", "#9fdcf0"),
                     ("#5a5fb8", "#c0b9ff"), ("#3f7f6a", "#b0e2cf")],
    "washer": [("#7a5af8", "#c9b8ff"), ("#5468c8", "#b7c6ff"),
               ("#8a4fa8", "#d8b3ea"), ("#3f7fa8", "#addcf2")],
    "monitor": [("#2f80ed", "#9cc8ff"), ("#404f8f", "#b3c2ff"),
                ("#217a8c", "#9fdbe8"), ("#6a4fb3", "#c9b6ff")],
    "smart_lock": [("#b7791f", "#e9cf9a"), ("#8a6a2f", "#ddc9a0"),
                   ("#5c6b7a", "#c3ccd6"), ("#94641f", "#e6d3ae")],
}


def _tone(product_id: int, category_id: str) -> tuple[str, str]:
    """取该商品的 (主色, 辅色)。

    同品类内按 product_id 轮换配色：没有真实照片时，
    列表里同一品类的商品靠色调 + 尺寸 + 规格角标区分开，
    否则整页卡片看起来像同一张占位图。
    取模保证确定性：同一商品每次渲染得到同一组颜色。
    """
    tones = PRODUCT_TONES.get(category_id) or PRODUCT_TONES["tv"]
    return tones[product_id % len(tones)]


def _spec_text(category_id: str, model: str, size_hint: str | None) -> str:
    """把型号里的关键规格提炼成角标短文案（85" / 3 匹 / 520 L / 10 kg）。

    解析不出来时返回品类兜底词，保证角标永远有内容、不出现 None。
    """
    if category_id == "tv":
        size = tv_size(model, size_hint)
        # 尺寸未知时不写假数字，角标退回品类兜底词。
        return f'{size}"' if size else "智能"
    if category_id == "monitor":
        return f'{monitor_inch(model)}"'
    if category_id == "air_conditioner":
        return f"{ac_power(model)[1]} 匹"
    if category_id == "refrigerator":
        return f"{fridge_liters(model)} L"
    if category_id == "washer":
        return f"{washer_kg(model):g} kg"
    return "智能"


def _defs(accent: str, secondary: str) -> str:
    """一张图共用的渐变定义：机身、屏幕、玻璃、柔光与地面投影。

    全部使用固定的 id（body/screen/glass/halo/floor）：
    每个请求只渲染一张 SVG，不存在同页 id 冲突。
    """
    return f"""<defs>
    <linearGradient id="body" x1="0" y1="0" x2="0.35" y2="1">
      <stop offset="0" stop-color="#ffffff"/>
      <stop offset="0.55" stop-color="#eef3f9"/>
      <stop offset="1" stop-color="#cfd9e6"/>
    </linearGradient>
    <linearGradient id="screen" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0" stop-color="#0a1424"/>
      <stop offset="0.55" stop-color="{accent}"/>
      <stop offset="1" stop-color="{secondary}"/>
    </linearGradient>
    <linearGradient id="glass" x1="0.2" y1="0" x2="0.8" y2="1">
      <stop offset="0" stop-color="#243348"/>
      <stop offset="0.6" stop-color="#0d1726"/>
      <stop offset="1" stop-color="#1b2a3d"/>
    </linearGradient>
    <radialGradient id="halo" cx="0.5" cy="0.42" r="0.55">
      <stop offset="0" stop-color="{accent}" stop-opacity="0.20"/>
      <stop offset="0.6" stop-color="{secondary}" stop-opacity="0.10"/>
      <stop offset="1" stop-color="{secondary}" stop-opacity="0"/>
    </radialGradient>
    <radialGradient id="floor" cx="0.5" cy="0.5" r="0.5">
      <stop offset="0" stop-color="#0b1520" stop-opacity="0.18"/>
      <stop offset="1" stop-color="#0b1520" stop-opacity="0"/>
    </radialGradient>
  </defs>"""


def _backdrop(variant: int, accent: str) -> str:
    """构图底：三种变体各自的环境元素。

    variant 0：棚拍 —— 中心柔光 + 地面投影；
    variant 1：细节 —— 浅色面板托底（参数引线画在左侧留白处）；
    variant 2：场景 —— 墙面、地板、窗与绿植剪影，营造居家感。
    """
    if variant == 1:
        return """
    <rect x="70" y="70" width="860" height="860" rx="36" fill="#ffffff" opacity="0.55"/>
    """
    if variant == 2:
        return f"""
    <rect x="110" y="150" width="780" height="592" rx="18" fill="#ffffff" opacity="0.35"/>
    <rect y="742" width="1000" height="258" fill="#dfe7f1" opacity="0.55"/>
    <rect x="250" y="236" width="170" height="250" rx="12" fill="#eaf3fd" opacity="0.85"/>
    <line x1="335" y1="236" x2="335" y2="486" stroke="#cfdcea" stroke-width="6" opacity="0.8"/>
    <circle cx="826" cy="296" r="74" fill="#fff4dc" opacity="0.75"/>
    <path d="M760 700 C740 640 750 600 770 570" stroke="#a8c3ac" stroke-width="8"
          fill="none" stroke-linecap="round" opacity="0.65"/>
    <ellipse cx="770" cy="566" rx="30" ry="16" fill="#b7cdb9" opacity="0.7"
             transform="rotate(-24 770 566)"/>
    <ellipse cx="742" cy="626" rx="26" ry="13" fill="#c5d8c6" opacity="0.7"
             transform="rotate(28 742 626)"/>
    <rect x="742" y="700" width="56" height="60" rx="10" fill="#c9d6c8" opacity="0.8"/>
    <ellipse cx="500" cy="802" rx="290" ry="44" fill="url(#floor)"/>
    """
    return """
    <circle cx="500" cy="430" r="300" fill="url(#halo)"/>
    """


def _tv_fragment(accent: str, secondary: str, model: str, size_hint: str | None) -> str:
    """电视：屏幕宽高比固定 16:9，尺寸越大画得越大；细边框 + 底座 + 落地投影。

    构图以「底座落在 y=764」为基准向上排布，保证不同尺寸的电视
    都站在同一条地平线上，列表里对比尺寸时视觉一致。
    """
    # 尺寸未知时按 65 英寸画（只影响插画比例，不代表商品规格）。
    size = tv_size(model, size_hint) or 65
    width = max(480.0, min(760.0, 450.0 + (size - 32) * 4.8))
    height = width * 9 / 16
    x = 500 - width / 2
    # 底座总高 58（立柱 30 + 底盘 14 + 余量），屏幕底边落在 706
    y = 706 - height
    bezel = 9.0
    sx, sy = x + bezel, y + bezel
    sw, sh = width - bezel * 2, height - bezel * 2
    stand = y + height
    return f"""
    <ellipse cx="500" cy="778" rx="{width * 0.34:.0f}" ry="18" fill="url(#floor)"/>
    <rect x="{x:.0f}" y="{y:.0f}" width="{width:.0f}" height="{height:.0f}"
          rx="14" fill="#0d1522"/>
    <rect x="{sx:.0f}" y="{sy:.0f}" width="{sw:.0f}" height="{sh:.0f}"
          rx="5" fill="url(#screen)"/>
    <path d="M{sx:.0f} {sy:.0f} L{sx + sw * 0.42:.0f} {sy:.0f}
             L{sx:.0f} {sy + sh * 0.62:.0f} Z" fill="#ffffff" opacity="0.10"/>
    <circle cx="{sx + sw * 0.78:.0f}" cy="{sy + sh * 0.28:.0f}" r="{sh * 0.16:.0f}"
            fill="#ffffff" opacity="0.12"/>
    <rect x="470" y="{stand:.0f}" width="60" height="30" fill="#1a2431"/>
    <rect x="{500 - width * 0.16:.0f}" y="{stand + 30:.0f}"
          width="{width * 0.32:.0f}" height="14" rx="7" fill="#22303f"/>
    """


def _monitor_fragment(accent: str, secondary: str, model: str) -> str:
    """显示器：比电视更薄更小，支架为立柱式，同样以 y=764 为地平线。"""
    inch = monitor_inch(model)
    width = max(500.0, min(660.0, 470.0 + (inch - 24) * 8.0))
    height = width * 0.58
    x = 500 - width / 2
    # 立柱 78 + 底盘 13 → 屏幕底边落在 673
    y = 673 - height
    bezel = 8.0
    sx, sy = x + bezel, y + bezel
    sw, sh = width - bezel * 2, height - bezel * 2
    stand = y + height
    return f"""
    <ellipse cx="500" cy="764" rx="{width * 0.30:.0f}" ry="16" fill="url(#floor)"/>
    <rect x="{x:.0f}" y="{y:.0f}" width="{width:.0f}" height="{height:.0f}"
          rx="10" fill="#0d1522"/>
    <rect x="{sx:.0f}" y="{sy:.0f}" width="{sw:.0f}" height="{sh:.0f}"
          rx="4" fill="url(#screen)"/>
    <path d="M{sx:.0f} {sy:.0f} L{sx + sw * 0.38:.0f} {sy:.0f}
             L{sx:.0f} {sy + sh * 0.66:.0f} Z" fill="#ffffff" opacity="0.10"/>
    <rect x="474" y="{stand:.0f}" width="52" height="78" fill="#1a2431"/>
    <rect x="{500 - width * 0.22:.0f}" y="{stand + 78:.0f}"
          width="{width * 0.44:.0f}" height="13" rx="6.5" fill="#22303f"/>
    """


def _fridge_fragment(accent: str, secondary: str, model: str) -> str:
    """冰箱：容积越大机身越高；上下双门 + 竖向把手 + 门缝分割线。"""
    liters = fridge_liters(model)
    height = max(420.0, min(660.0, 400.0 + (liters - 180) * 0.62))
    # 宽度按 0.60 比例：低于 0.55 会像衣柜，高于 0.65 会像洗衣机
    width = height * 0.60
    x = 500 - width / 2
    y = 764 - height
    split = y + height * 0.60
    return f"""
    <ellipse cx="500" cy="772" rx="{width * 0.52:.0f}" ry="17" fill="url(#floor)"/>
    <rect x="{x:.0f}" y="{y:.0f}" width="{width:.0f}" height="{height:.0f}"
          rx="26" fill="url(#body)" stroke="#cfdbe9" stroke-width="4"/>
    <line x1="{x:.0f}" y1="{split:.0f}" x2="{x + width:.0f}" y2="{split:.0f}"
          stroke="#d7e1ee" stroke-width="4"/>
    <rect x="{x + width - 52:.0f}" y="{y + 46:.0f}" width="12" height="110"
          rx="6" fill="#b6c6d8"/>
    <rect x="{x + width - 52:.0f}" y="{split + 34:.0f}" width="12" height="86"
          rx="6" fill="#b6c6d8"/>
    <rect x="{x + 34:.0f}" y="{y + 40:.0f}" width="96" height="9" rx="4.5"
          fill="{accent}" opacity="0.55"/>
    <circle cx="{x + width - 44:.0f}" cy="{split + 20:.0f}" r="6"
            fill="{secondary}" opacity="0.9"/>
    <rect x="{x + 34:.0f}" y="{split + 40:.0f}" width="70" height="7" rx="3.5"
          fill="#c7d4e2"/>
    """


def _washer_fragment(accent: str, secondary: str, model: str) -> str:
    """洗衣机：前开门滚筒，控制面板在上；公斤数越大机身略大。"""
    kg = washer_kg(model)
    size = max(360.0, min(470.0, 340.0 + (kg - 7) * 16.0))
    height = size * 1.14
    x = 500 - size / 2
    y = 764 - height
    drum_cy = y + height * 0.60
    return f"""
    <ellipse cx="500" cy="772" rx="{size * 0.50:.0f}" ry="17" fill="url(#floor)"/>
    <rect x="{x:.0f}" y="{y:.0f}" width="{size:.0f}" height="{height:.0f}"
          rx="32" fill="url(#body)" stroke="#cfdbe9" stroke-width="4"/>
    <rect x="{x + 30:.0f}" y="{y + 34:.0f}" width="{size - 60:.0f}"
          height="{height * 0.17:.0f}" rx="14" fill="#eef3f9"/>
    <rect x="{x + 48:.0f}" y="{y + 50:.0f}" width="{size * 0.34:.0f}" height="11"
          rx="5.5" fill="{accent}" opacity="0.55"/>
    <circle cx="{x + size - 62:.0f}" cy="{y + height * 0.128:.0f}"
            r="{height * 0.052:.0f}" fill="#ffffff" stroke="#c3d1e0" stroke-width="4"/>
    <circle cx="500" cy="{drum_cy:.0f}" r="{size * 0.31:.0f}"
            fill="{secondary}" opacity="0.35"/>
    <circle cx="500" cy="{drum_cy:.0f}" r="{size * 0.27:.0f}" fill="url(#glass)"/>
    <path d="M{500 - size * 0.17:.0f} {drum_cy - size * 0.13:.0f}
             a{size * 0.24:.0f} {size * 0.24:.0f} 0 0 1 {size * 0.20:.0f} {size * 0.06:.0f}"
          stroke="#ffffff" stroke-width="6" fill="none" opacity="0.22"
          stroke-linecap="round"/>
    <circle cx="{x + size - 62:.0f}" cy="{drum_cy + size * 0.30:.0f}" r="10"
            fill="{accent}" opacity="0.75"/>
    """


def _ac_fragment(accent: str, secondary: str, model: str) -> str:
    """空调：壁挂式室内机。

    用「墙面投影 + 顶面高光 + 细百叶」三层来制造体积感，
    否则一整块浅色圆角矩形挂在正中，看起来像一张空白卡片。
    """
    horses = ac_power(model)[1]
    width = max(560.0, min(680.0, 500.0 + float(horses) * 34.0))
    height = 180.0
    x = 500 - width / 2
    y = 400.0
    # 百叶：出风口里的一组细横线，间距 12，数量随机身高度固定
    louvres = "".join(
        f'<line x1="{x + 40:.0f}" y1="{y + height - 74 + i * 10:.0f}"'
        f' x2="{x + width - 40:.0f}" y2="{y + height - 74 + i * 10:.0f}"'
        f' stroke="#c3d1e0" stroke-width="3" opacity="0.55"/>'
        for i in range(4)
    )
    return f"""
    <rect x="{x - 12:.0f}" y="{y + 14:.0f}" width="{width + 24:.0f}" height="{height + 10:.0f}"
          rx="40" fill="#0b1520" opacity="0.06"/>
    <rect x="{x:.0f}" y="{y:.0f}" width="{width:.0f}" height="{height:.0f}"
          rx="36" fill="url(#body)" stroke="#cfdbe9" stroke-width="4"/>
    <path d="M{x + 36:.0f} {y + 8:.0f} H{x + width - 80:.0f}"
          stroke="#ffffff" stroke-width="8" opacity="0.85" stroke-linecap="round"/>
    {louvres}
    <text x="{x + width - 56:.0f}" y="{y + 62:.0f}" text-anchor="end" font-size="20"
          letter-spacing="4" fill="#9fb0c4"
          font-family="Helvetica, Arial, sans-serif">XINGLAN</text>
    <circle cx="{x + width - 46:.0f}" cy="{y + height - 40:.0f}" r="7"
            fill="{accent}" opacity="0.7"/>
    <path d="M{x + width * 0.16:.0f} {y + height + 26:.0f}
             C{x + width * 0.30:.0f} {y + height + 96:.0f} {x + width * 0.52:.0f} {y + height + 96:.0f} {x + width * 0.62:.0f} {y + height + 26:.0f}"
          stroke="{accent}" stroke-width="7" fill="none" opacity="0.38"
          stroke-linecap="round"/>
    <path d="M{x + width * 0.30:.0f} {y + height + 22:.0f}
             C{x + width * 0.42:.0f} {y + height + 74:.0f} {x + width * 0.60:.0f} {y + height + 74:.0f} {x + width * 0.70:.0f} {y + height + 22:.0f}"
          stroke="{secondary}" stroke-width="7" fill="none" opacity="0.32"
          stroke-linecap="round"/>
    """


def _lock_fragment(accent: str, secondary: str) -> str:
    """智能门锁：竖长锁体 + 指纹环 + 密码键盘 + 把手。"""
    x, y, width, height = 386.0, 164.0, 228.0, 600.0
    rows = []
    for row in range(3):
        for col in range(3):
            rows.append(
                f'<circle cx="{x + 64 + col * 44:.0f}" cy="{y + 250 + row * 46:.0f}"'
                f' r="9" fill="#a9b8c9"/>'
            )
    keypad = "".join(rows)
    return f"""
    <ellipse cx="500" cy="772" rx="120" ry="16" fill="url(#floor)"/>
    <rect x="{x:.0f}" y="{y:.0f}" width="{width:.0f}" height="{height:.0f}"
          rx="34" fill="url(#body)" stroke="#cfdbe9" stroke-width="4"/>
    <circle cx="{x + width / 2:.0f}" cy="{y + 96:.0f}" r="52"
            fill="none" stroke="{accent}" stroke-width="10" opacity="0.55"/>
    <circle cx="{x + width / 2:.0f}" cy="{y + 96:.0f}" r="24"
            fill="{secondary}" opacity="0.55"/>
    <rect x="{x + 40:.0f}" y="{y + 190:.0f}" width="{width - 80:.0f}" height="10"
          rx="5" fill="#c7d4e2"/>
    {keypad}
    <rect x="{x + width - 44:.0f}" y="{y + 400:.0f}" width="16" height="118"
          rx="8" fill="#b6c6d8"/>
    <circle cx="{x + width / 2:.0f}" cy="{y + height - 44:.0f}" r="12"
            fill="{accent}" opacity="0.65"/>
    """


def _appliance_fragment(category_id: str, accent: str, secondary: str,
                        model: str, size_hint: str | None) -> str:
    """按品类分派到具体的家电画法；未知品类画成通用机身。

    所有画法都使用同一套 1000×1000 坐标，商品主体大致落在 x 250–750、
    y 220–760 的范围内，保证三种变体都能套同一份布局。
    """
    if category_id == "tv":
        return _tv_fragment(accent, secondary, model, size_hint)
    if category_id == "monitor":
        return _monitor_fragment(accent, secondary, model)
    if category_id == "refrigerator":
        return _fridge_fragment(accent, secondary, model)
    if category_id == "washer":
        return _washer_fragment(accent, secondary, model)
    if category_id == "air_conditioner":
        return _ac_fragment(accent, secondary, model)
    if category_id == "smart_lock":
        return _lock_fragment(accent, secondary)
    # 未知品类：一个带屏幕的通用机身，避免空白
    return f"""
    <rect x="330" y="290" width="340" height="420" rx="30"
          fill="url(#body)" stroke="#cfdbe9" stroke-width="4"/>
    <rect x="366" y="330" width="268" height="150" rx="14" fill="url(#screen)"/>
    <rect x="366" y="516" width="180" height="12" rx="6" fill="{accent}" opacity="0.5"/>
    <rect x="366" y="552" width="220" height="10" rx="5" fill="#c7d4e2"/>
    """


def render_svg(product_id: int, variant: int = 0) -> str | None:
    """生成商品 SVG 图；product_id 不存在或未播种时返回 None。

    参数：
        product_id  商品主键，决定配色轮换、尺寸与角落的规格角标；
        variant     0 主图（棚拍）/ 1 细节图（参数引线）/ 2 场景图（居家）。

    返回：
        完整 SVG 文本；画布 1000×1000、背景透明，由前端卡片底色透出。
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
    accent, secondary = _tone(product_id, category_id)
    label = CATEGORY_META.get(category_id, {}).get("screen", "品质家电")
    spec = _spec_text(category_id, model, size_hint)
    pill_width = 40 + len(spec) * 16
    pill_x = 936 - pill_width

    # 细节图把商品整体右移并缩小，给左侧参数引线让出空间
    transform = 'translate(96,-14) scale(0.86)' if variant == 1 else ""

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

    font = "Helvetica, Arial, sans-serif"
    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1000 1000"
     width="1000" height="1000" role="img"
     aria-label="{_safe(display_model)} 商品图">
  {_defs(accent, secondary)}
  {_backdrop(variant, accent)}
  <text x="64" y="84" font-size="30" font-weight="800" letter-spacing="6"
        fill="#17233a" font-family="{font}">{BRAND_EN}</text>
  <text x="64" y="118" font-size="18" letter-spacing="4" fill="#6d7b8f"
        font-family="{font}">{_safe(label)}</text>
  <g>
    <rect x="{pill_x:.0f}" y="60" width="{pill_width}" height="46" rx="23"
          fill="{accent}" opacity="0.12"/>
    <text x="{pill_x + pill_width / 2:.0f}" y="92" text-anchor="middle"
          font-size="24" font-weight="700" fill="{accent}"
          font-family="{font}">{_safe(spec)}</text>
  </g>
  <g transform="{transform}">{_appliance_fragment(category_id, accent, secondary, model, size_hint)}</g>
  {callouts}
  <text x="936" y="902" text-anchor="end" font-size="24" font-weight="700"
        fill="#17233a" font-family="{font}">{_safe(display_model)}</text>
  <text x="936" y="934" text-anchor="end" font-size="17" fill="#6d7b8f"
        font-family="{font}">{_safe((subtitle or '')[:26])}</text>
</svg>"""
