"""线下导流：门店匹配与到店留资（P7）。

对应 docs/23 §七：
    · 门店只按**城市**匹配，不做定位（不引入定位权限）；
    · 留资字段：城市、手机号、意向品类、来源会话；
    · mock PII 用固定规则生成，可复现（同一身份 + 同一条件永远得到同一串号码）；
    · 工作台只读，手机号脱敏展示。

写库边界：本模块只写 `shop_lead`（演示留资单），不写订单、不写工单，
也不碰知识库 10 张表。所有返回值带 `is_mock` 语义，前端必须展示演示标记。
"""

from __future__ import annotations

import hashlib
import re

from ..storage import pg

# 手机号格式：11 位、1 开头、第二位 3–9。宽松到只挡明显错误，
# 不做运营商号段校验——演示环境不需要，真实接入时换成短信验证码。
PHONE_RE = re.compile(r"^1[3-9]\d{9}$")

# 留资单备注：写明这是演示数据与匹配口径，工作台与导出都能看到。
LEAD_NOTE = "演示留资：按城市匹配门店，不做定位；手机号为提交值或固定规则生成的 mock 数据"


class LeadError(ValueError):
    """留资入参不合法；HTTP 层转 400，消息可直接展示给用户。"""


def cities() -> list[str]:
    """有 mock 门店的城市列表，按首个门店 id 排序，保证输出稳定。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT city FROM shop_store
             GROUP BY city ORDER BY min(id)
        """)
        return [row[0] for row in cur.fetchall()]


def match_stores(city: str, category_id: str = "", limit: int = 5) -> list[dict]:
    """按城市匹配门店；有品类时把经营该品类的门店排在前面。

    这是「导流」而不是「选店」：不排序距离（没有定位），不返回其他城市，
    避免让用户误以为系统知道他在哪。
    """
    city = (city or "").strip()
    if not city:
        return []
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT id, name, city, district, address, phone, categories
              FROM shop_store WHERE city=%s ORDER BY id
        """, (city,))
        rows = cur.fetchall()
    stores = [{
        "store_id": row[0],
        "name": row[1],
        "city": row[2],
        "district": row[3],
        "address": row[4],
        "phone": row[5],
        "categories": list(row[6] or []),
    } for row in rows]
    if category_id:
        # 经营该品类的门店优先；同类内部保持 id 顺序，结果可复现。
        stores.sort(key=lambda item: (category_id not in item["categories"], item["store_id"]))
    return stores[:limit]


def mock_phone(seed: str, index: int = 0) -> str:
    """按固定规则生成手机号：同一 seed + index 永远得到同一串号码。

    规则：sha256(seed|index) → 首位固定 1，第二位取 3/5/7/8/9，
    后 9 位取摘要整数。合计 11 位，能通过留资表单的格式校验。
    不做去重（演示数据允许重复），也不参与任何真实短信发送。
    """
    digest = hashlib.sha256(f"{seed}|{index}".encode("utf-8")).digest()
    second = (3, 5, 7, 8, 9)[digest[0] % 5]
    tail = int.from_bytes(digest[1:9], "big") % 1_000_000_000
    return f"1{second}{tail:09d}"


def mock_phone_sequence(seed: str, count: int) -> list[str]:
    """连续生成 count 个手机号；用于验收「连续两次序列一致」。"""
    return [mock_phone(seed, index) for index in range(max(0, count))]


def mask_phone(phone: str) -> str:
    """手机号脱敏：保留前 3 后 4，中间用 4 个星号；长度异常时整体打码。"""
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) != 11:
        return "****"
    return f"{digits[:3]}****{digits[-4:]}"


def _category_exists(category_id: str) -> bool:
    """意向品类必须是知识库 categories 里已有的 id。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT 1 FROM categories WHERE id=%s", (category_id,))
        return cur.fetchone() is not None


def create_lead(user_id: str, city: str, phone: str = "",
                category_id: str = "", source_session: str = "",
                name: str = "") -> dict:
    """写一张演示留资单，返回脱敏后的记录。

    参数：
        user_id         当前演示身份（来源身份，不写入表，仅参与 mock 号码生成）；
        city            城市，必须是有门店的城市；
        phone           可选。空串时按固定规则生成可复现的 mock 号码；
        category_id     可选。意向品类，必须在 categories 里；
        source_session  可选。来源会话 id（导购/售后），便于回溯「从哪句话来的」；
        name            可选。空串时回落为「演示访客」（真实接入时接 CRM 档案）。

    校验失败抛 LeadError（ValueError 子类），HTTP 层统一 400。
    """
    city = (city or "").strip()
    if not city:
        raise LeadError("请选择城市")
    if city not in cities():
        raise LeadError(f"「{city}」暂无线下门店，请选择有门店的城市")

    category_id = (category_id or "").strip()
    if category_id and not _category_exists(category_id):
        raise LeadError("意向品类不存在")

    phone = (phone or "").strip()
    if phone:
        if not PHONE_RE.fullmatch(phone):
            raise LeadError("手机号格式不正确（11 位，1 开头）")
    else:
        # 固定规则生成：同一身份 + 城市 + 品类 + 来源会话 → 同一串号码。
        phone = mock_phone(f"{user_id}|{city}|{category_id}|{source_session}")

    name = (name or "").strip() or "演示访客"
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute("""
            INSERT INTO shop_lead
                (name, phone, city, category_id, source_session, note,
                 status, is_mock)
            VALUES (%s, %s, %s, %s, %s, %s, 'new', TRUE)
            RETURNING id, created_at
        """, (name, phone, city, category_id or None,
              source_session or None, LEAD_NOTE))
        lead_id, created_at = cur.fetchone()
        # 顺手返回该城市的门店，前端提交成功后可以直接展示「去哪家店」。
        stores = match_stores(city, category_id, limit=3)
    return {
        "lead_id": lead_id,
        "name": name,
        "phone_masked": mask_phone(phone),
        "city": city,
        "category_id": category_id or None,
        "source_session": source_session or None,
        "status": "new",
        "status_text": "待跟进",
        "is_mock": True,
        "created_at": created_at.isoformat(),
        "stores": stores,
    }


def list_leads(city: str = "", limit: int = 50, offset: int = 0) -> dict:
    """工作台只读列表：手机号脱敏，按 id 倒序。

    不做鉴权（演示工作台），但也不返回完整手机号与任何订单/会话正文。
    """
    where = "WHERE city=%s" if city else ""
    args: list = [city] if city else []
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute(f"SELECT count(*) FROM shop_lead {where}", args)
        total = int(cur.fetchone()[0])
        cur.execute(f"""
            SELECT id, name, phone, city, category_id, source_session,
                   status, created_at
              FROM shop_lead {where}
             ORDER BY id DESC LIMIT %s OFFSET %s
        """, [*args, limit, offset])
        rows = cur.fetchall()
    status_text = {"new": "待跟进", "contacted": "已联系", "closed": "已关闭"}
    return {
        "leads": [{
            "lead_id": row[0],
            "name": row[1],
            "phone_masked": mask_phone(row[2]),
            "city": row[3],
            "category_id": row[4],
            "source_session": row[5],
            "status": row[6],
            "status_text": status_text.get(row[6], row[6]),
            "created_at": row[7].isoformat(),
            "is_mock": True,
        } for row in rows],
        "total": total,
        "cities": cities(),
    }
