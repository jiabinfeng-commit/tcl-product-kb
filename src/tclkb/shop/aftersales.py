"""P6 售后 Agent：红线前置、排障检索、报修草稿与确认后写单。

三条硬约束（docs/23 §6.2、docs/24 R4）
--------------------------------------
1. **红线命中即停止**：拆机/电路/制冷剂/燃气四类词，纯关键词匹配，
   不走模型、不查库、不给任何自行处置建议，只给固定转人工话术。
2. **排障不做生成式总结**：步骤只能来自说明书原文片段，每步带出处；
   检索不到就拒答，不用常识补答。
   生成层开启时可选 ``mode="llm"``：模型只能**从检索到的原文句子里挑选并改写**，
   不得新增部件、数值或原因；改写结果由 ``narrative`` 逐条校验，
   任何一条不合格就整轮回退原文步骤。红线分支永远不调用模型。
3. **报单必须用户显式确认**：对话只生成 ``ticket_draft``；
   ``svc_order`` 只能由 ``confirm_report(confirmed=True)`` 写入。

故障域隔离（docs/24 D3 / R10）
------------------------------
售后与导购同进程，售后慢查询会拖垮导购。这里不调用 LLM（比超时更彻底），
并且所有售后 DB 操作先 ``apply_timeout()`` 设置 ``statement_timeout``。
"""

from __future__ import annotations

import json
import re
import secrets
from datetime import datetime, timezone

from ..storage import pg
from . import crm, knowledge, narrative, session

# 售后会话状态版本：字段变化时升版本并按版本读时迁移。
STATE_VERSION = 1

# 售后 DB 语句超时（毫秒）：慢查询直接取消，不占住连接拖垮导购。
STATEMENT_TIMEOUT_MS = 3000

# 固定转人工话术里的演示热线；不是真实客服号码。
HANDOFF_PHONE = "400-000-0000"

# 红线四类：key 用于返回给前端做样式，label 用于话术，words 是唯一判据。
# 只按 docs/23 §6.2 列出的词匹配，不扩写近义词——扩写会提高误判率，
# 而这条规则的目的是「宁可多转人工，不可漏判」。
REDLINE_RULES: list[dict] = [
    {"key": "disassemble", "label": "拆机",
     "words": ("拆开", "拆机", "拆下来", "拆掉", "打开外壳", "拆卸面板")},
    {"key": "circuit", "label": "电路", "words": ("电路", "主板", "电容", "继电器", "改线", "接电")},
    {"key": "refrigerant", "label": "制冷剂", "words": ("加氟", "制冷剂", "雪种", "漏氟")},
    {"key": "gas", "label": "燃气", "words": ("燃气", "煤气", "天然气管", "点火针", "气阀")},
]

# 售后入口的识别词：报修/售后类，或典型故障现象。
# 用于三流分派（shopping / aftersales / qa），不影响导购自己的意图判断。
AFTERSALES_WORDS = (
    "报修", "维修", "售后", "工单", "上门", "保修", "退换", "换货", "退货",
    "故障", "坏了", "不制冷", "不制热", "不排水", "不脱水", "漏水", "异响",
    "黑屏", "不开机", "无法启动", "结霜", "报警", "报错", "噪音大", "异味",
)

# 步骤提取线索：说明书排障段落里常见的祈使句开头。
STEP_MARKERS = (
    "请", "检查", "确认", "清理", "更换", "调整", "联系", "关闭", "打开",
    "拔下", "重新", "避免", "保持", "等待", "清洗", "擦拭",
)

# 常见口语现象 → 说明书写法。只用于检索召回，不参与答案生成；
# 每个词都来自实际检索测试（「异响」说明书写作「噪音/声音」）。
SYMPTOM_SYNONYMS: dict[str, tuple[str, ...]] = {
    "异响": ("噪音", "声音"),
    "噪音": ("声音大", "异响"),
    "声音": ("噪音", "异响"),
    "黑屏": ("无图像", "无画面"),
    "不制冷": ("不冷", "制冷"),
    "不制热": ("不热", "制热"),
    "不排水": ("排水", "排水过慢"),
    "不脱水": ("脱水",),
    "结霜": ("霜", "除霜"),
    "漏水": ("排水",),
    "不开机": ("无法开机", "电源"),
    "开不了机": ("无法开机", "电源"),
    "打不开": ("无法打开", "电源"),
}

# 检索相关度门槛（RRF 融合分）：低于它的片段视为「资料里没有」。
# 现在的混合检索用倒数排名融合（RRF，k=60）：单路命中第 1 名约 0.0164，
# 两路同时命中的第 1 名约 0.0328。门槛取 0.015 表示「至少进过一路的前几名」；
# 更细的相关性由检索层自己的余弦门槛（min_similarity / min_query_similarity）
# 负责，这里只挡住「两路都排在很后面」的弱命中。
# 索引/语料变化后需要重新校准；宁可拒答，也不拿无关段落当排障依据。
MIN_RELEVANCE_SCORE = 0.015

# 排障段落标记：说明书里「故障分析及排除」「代码释义」「请联系维修」这类
# 段落才有排障价值。营销页、功能说明页同样可能高分命中现象词
# （实测「播放音乐」能拿 28.9 分），所以只靠分数门槛不够，还要再做一次
# 词面判断。通过条件二选一：
#   ① 含故障/排除/维修类词（排障段落）；
#   ② 同时含现象词和「出问题」类词（如「不正确的水平调节会导致较高的噪音」）。
# 只有现象词的片段多半是卖点宣传（「洗涤噪音低至56dB」），一律丢弃。
FAULT_MARKERS = (
    "故障", "排除", "处理", "维修", "检查", "异常", "报警", "代码",
    "无法", "不能", "失灵", "不工作", "没反应",
)
# 现象词：说明书写「噪音」「不排水」，用户说「异响」「排水慢」。
SYMPTOM_MARKERS = (
    "噪音", "声音", "异响", "震动", "抖动", "漏水", "排水", "脱水",
    "不制冷", "不冷", "不制热", "不热", "结霜", "黑屏", "无图像", "无画面",
    "无伴音", "不开机", "无彩色", "重影", "干扰",
)
# 「出问题」类词：判断片段是否在描述不良现象，而不是在夸产品。
TROUBLE_MARKERS = (
    "导致", "现象", "问题", "不正确", "错误", "过高", "较大", "过大", "不当",
)

# 只说了「出问题了」而不说具体现象的表达。这类话检索不到排障段落，
# 先追问具体现象，避免拿安全须知之类的内容冒充排障步骤。
VAGUE_SYMPTOMS = (
    "出问题", "有问题", "坏了", "故障", "不正常", "不好用", "不工作", "不好使",
    "异常", "不对", "看看", "怎么回事",
)

# 「解决了」与「没解决」的口语表达；只用于售后流程推进，不做意图抽取。
RESOLVED_WORDS = ("解决了", "好了", "正常了", "可以了", "已解决", "没问题了")
UNRESOLVED_WORDS = ("没解决", "还是", "不行", "没用", "依然", "没修好", "仍然")
CANCEL_WORDS = ("取消", "先不报", "暂不", "不用了")
REPORT_WORDS = ("报修", "维修", "上门", "工单", "售后", "预约")


class ConfirmationRequired(Exception):
    """没有用户显式确认就试图写工单；HTTP 层转 400。"""


class TicketStateError(Exception):
    """当前会话没有可确认的草稿，或已经提交过；HTTP 层转 409。"""


def _norm(text: str) -> str:
    """红线匹配前的归一化：去掉空白，避免「拆 开」这类分隔写法漏判。"""
    return re.sub(r"\s+", "", text or "")


def redline_hit(message: str) -> dict | None:
    """检查一句话是否命中红线；命中返回 {key,label,word}，否则 None。

    这是整个售后流程最先执行的一步：在设备识别、检索、报单之前。
    即使数据库或索引都不可用，红线依然生效。
    """
    text = _norm(message)
    for rule in REDLINE_RULES:
        for word in rule["words"]:
            if word in text:
                return {"key": rule["key"], "label": rule["label"], "word": word}
    return None


def is_aftersales_question(message: str) -> bool:
    """三流分派用：这句话是否属于售后域（含红线词）。"""
    if redline_hit(message):
        return True
    text = _norm(message)
    return any(word in text for word in AFTERSALES_WORDS)


# ------------------------------------------------------------
# 会话状态
# ------------------------------------------------------------

def _new_state() -> dict:
    """售后会话初始状态。

    字段：
        version    state schema 版本，读时按版本迁移；
        stage      need_device / need_symptom / troubleshoot / asked_resolved
                   / report_confirm / done / redline / refused
        device     已确认的设备 {device_id?, product_id, model, category_id,
                   category_name, warranty_end}
        symptom    用户描述的故障现象（原文，不加工）
        pending_symptom  先说了现象、还没确认型号时暂存的现象；
                  型号确认后直接用它排障，不用让用户重复描述
        sources    最近一次检索到的原文片段
        steps      最近一次给出的步骤（每步带 source）
        ticket     待确认的报修草稿
        reported   已提交的工单（幂等标记）
        turn       已完成的用户轮数
    """
    return {
        "version": STATE_VERSION,
        "stage": "need_device",
        "device": None,
        "symptom": "",
        "pending_symptom": "",
        "sources": [],
        "steps": [],
        "ticket": None,
        "reported": None,
        "turn": 0,
    }


def _migrate_state(raw: dict | None) -> dict:
    """把库里的 state 迁移成当前版本；缺字段补默认值，不丢已有内容。"""
    state = _new_state()
    if isinstance(raw, dict):
        for key in state:
            if key in raw:
                state[key] = raw[key]
        state["version"] = STATE_VERSION
    return state


def apply_timeout(cur, ms: int = STATEMENT_TIMEOUT_MS) -> None:
    """给当前事务设置 statement_timeout；售后每个 DB 事务都先调用。

    ``SET LOCAL`` 只影响当前事务，不影响连接池里的其他请求。
    SET 是工具语句，不接受参数占位符；先把 ms 强制成 int 再拼，
    不存在注入面（类型已经收窄为整数）。
    """
    cur.execute(f"SET LOCAL statement_timeout = {int(ms)}")


def _save_turn(cur, session_id: str, user_message: str, reply: str,
               payload: dict, state: dict) -> None:
    """一轮对话落库：用户消息、助手回复、会话状态，一次事务内完成。

    先写消息再更新状态；两者在同一事务里，不会出现「消息有了、状态没变」。
    """
    cur.execute("""
        INSERT INTO conv_message (session_id, role, content, payload)
        VALUES (%s, 'user', %s, '{}'::jsonb)
    """, (session_id, user_message))
    cur.execute("""
        INSERT INTO conv_message (session_id, role, content, payload)
        VALUES (%s, 'assistant', %s, %s::jsonb)
    """, (session_id, reply, json.dumps(payload, ensure_ascii=False)))
    cur.execute("""
        UPDATE conv_session
           SET state = %s::jsonb, updated_at = now()
         WHERE id = %s
    """, (json.dumps(state, ensure_ascii=False), session_id))


# ------------------------------------------------------------
# 事实查询
# ------------------------------------------------------------

def _category_name(cur, category_id: str | None) -> str | None:
    """品类 id → 中文名；品类不存在时返回 id 本身，便于排查配置漂移。"""
    if not category_id:
        return None
    cur.execute("SELECT display_name FROM categories WHERE id=%s", (category_id,))
    row = cur.fetchone()
    return row[0] if row else category_id


def _match_model(cur, message: str) -> dict | None:
    """从用户话里识别一个在售型号。

    做法：把库里 56 个型号按长度从长到短，看是否出现在原话里。
    比正则猜型号更稳：型号里可能有 - / 空格等字符，直接子串匹配不会漏。
    """
    text = (message or "").upper()
    cur.execute("""
        SELECT p.id, p.model, p.category_id, c.display_name
          FROM products p JOIN categories c ON c.id = p.category_id
    """)
    rows = cur.fetchall()
    # 长型号优先，避免短型号恰好是长型号的子串
    for product_id, model, category_id, category_name in sorted(
            rows, key=lambda row: len(row[1] or ""), reverse=True):
        if model and model.upper() in text:
            return {"product_id": product_id, "model": model,
                    "category_id": category_id, "category_name": category_name}
    return None


def _device_for_product(user_id: str, product_id: int) -> dict | None:
    """用户名下是否有这台机器；有则带上 device_id 与保修截止。"""
    for device in crm.devices(user_id):
        if device["product_id"] == product_id:
            return device
    return None


def _fault_code_rows(symptom: str, category_id: str) -> list[dict]:
    """按故障码（如 E5）查知识库 fault_codes；没有就返回空列表。

    故障码表当前为空，这里保留实现而不是写死 None：以后补数据时
    排障会自动多一条「故障码含义」证据，不需要改流程。
    """
    codes = re.findall(r"(?<![A-Za-z0-9])E\d{1,2}(?![0-9])", symptom.upper())
    if not codes:
        return []
    with pg.connect() as conn, conn.cursor() as cur:
        apply_timeout(cur)
        cur.execute("""
            SELECT code, meaning, cause, solution, source_doc_id, source_page
              FROM fault_codes
             WHERE code = ANY(%s) AND (category_id = %s OR category_id IS NULL)
             ORDER BY id
        """, (codes, category_id))
        rows = cur.fetchall()
    found = []
    for code, meaning, cause, solution, doc_id, page in rows:
        found.append({"code": code, "meaning": meaning, "cause": cause,
                      "solution": solution, "source_page": page,
                      "source_doc_id": str(doc_id) if doc_id else None})
    return found


def _expand_symptom(symptom: str) -> str:
    """把口语现象补上说明书写法；命中才追加，且每个同义词只加一次。

    例：「洗衣机有异响」→「洗衣机有异响 噪音 声音」。
    这不是改写用户问题，只是扩充检索词，回复里仍然引用原文。
    """
    extra: list[str] = []
    for word, synonyms in SYMPTOM_SYNONYMS.items():
        if word and word in symptom:
            for synonym in synonyms:
                if synonym not in extra:
                    extra.append(synonym)
    return " ".join([symptom, *extra]).strip()


def _is_vague_symptom(text: str) -> bool:
    """判断这句话是不是「只说出问题、没说现象」。

    规则：含含糊表达（见 VAGUE_SYMPTOMS），且不含任何具体现象词
    （SYMPTOM_SYNONYMS 的口语词 + SYMPTOM_MARKERS 的说明书写法）。
    带字母数字代码（如 E3、F21）的一律不算含糊——那本身就是可查的现象。
    """
    if re.search(r"[A-Za-z]\d", text):
        return False
    if not any(word in text for word in VAGUE_SYMPTOMS):
        return False
    specific = set(SYMPTOM_SYNONYMS) | set(SYMPTOM_MARKERS)
    return not any(word in text for word in specific)


def _looks_like_troubleshooting(text: str) -> bool:
    """判断片段是不是排障内容（见 FAULT_MARKERS 注释里的两条规则）。

    只做词面判断，不理解语义；宁可漏掉一段真排障，也不把卖点页当步骤源。
    """
    if any(word in text for word in FAULT_MARKERS):
        return True
    return (any(word in text for word in SYMPTOM_MARKERS)
            and any(word in text for word in TROUBLE_MARKERS))


def _source_text(source: dict) -> str:
    """取出片段正文；知识检索返回的字段名在不同版本里叫 text 或 content。"""
    return str(source.get("text") or source.get("content") or "")


def _source_key(source: dict) -> str:
    """去重键：文档 id + 正文前 80 字，避免同一段被不同查询重复收进候选池。"""
    return f"{source.get('doc_id') or source.get('document_id') or ''}|" \
           f"{_source_text(source)[:80]}"


def _has_fault_signal(symptom: str) -> bool:
    """判断用户这句话里有没有「故障/异常」信号。

    售后排障只处理机器出问题的描述。像「播放音乐」这种功能请求本身不是故障，
    但说明书里恰好有大量音乐播放章节，检索引擎会照常给出高分片段；
    如果只靠词面过滤，就会把功能说明当成排障步骤。因此先要求原句含有
    至少一个故障信号（具体现象词、故障词，或「不/没」类否定），
    没有信号就直接返回空结果，由上层拒答。
    """
    text = (symptom or "").strip()
    if not text:
        return False
    # 带字母数字的代码（E3、F21）本身就是可查的故障现象。
    if re.search(r"[A-Za-z]\d", text):
        return True
    if any(word in text for word in SYMPTOM_SYNONYMS):
        return True
    if any(word in text for word in SYMPTOM_MARKERS):
        return True
    if any(word in text for word in FAULT_MARKERS):
        return True
    # 中文故障描述常以「不…」「没…」开头（不制冷/没反应）；单字只作兜底，
    # 放在最后，避免把「播放音乐」这类功能请求误判成故障。
    return any(word in text for word in ("不", "没"))


def _search_sources(model: str, symptom: str, category_id: str) -> list[dict]:
    """检索说明书片段，合并多个查询的候选后统一过滤、排序。

    流程：
        ① 原句没有任何故障信号（如「播放音乐」）时直接返回空，避免把
           功能说明当成排障步骤；
        ② 三条查询（现象+同义词+故障处理 / 现象+同义词 / 型号+现象）各取
           top_k=3，合并去重，同段保留最高分；
        ③ 丢弃分数低于 MIN_RELEVANCE_SCORE 的片段；
        ④ 丢弃不像排障内容的片段（营销页、功能说明页）；
        ⑤ 按分数从高到低取前 3 条。

    为什么合并而不是「第一条有结果就用」：实测「洗衣机异响」的第一条查询
    命中营销页，而排障内容在另一条查询里；合并后按分数排序才能挑对。
    全部被过滤时返回 []，由上层拒答，不用常识补答。
    """
    if not _has_fault_signal(symptom):
        return []
    expanded = _expand_symptom(symptom)
    # 实测：说明书排障段落标题多是「故障处理」，带上这两个词更准；
    # 型号 + 现象反而容易命中前言里的通用安全提示。
    attempts = [f"{expanded} 故障 处理".strip(), expanded.strip(),
                f"{model} {symptom}".strip()]
    pool: dict[str, dict] = {}
    for query in attempts:
        if not query:
            continue
        for source in knowledge.search_docs(query, category_id, top_k=3):
            if float(source.get("score") or 0) < MIN_RELEVANCE_SCORE:
                continue
            if not _looks_like_troubleshooting(_source_text(source)):
                continue
            key = _source_key(source)
            kept = pool.get(key)
            if kept is None or float(source.get("score") or 0) > float(kept.get("score") or 0):
                pool[key] = source
    return sorted(pool.values(), key=lambda item: float(item.get("score") or 0),
                  reverse=True)[:3]


# 句首可剥离的前缀：序号、问答标记、列表符号、说明书里的换行标记 n。
_STEP_PREFIX_RE = re.compile(r"^(?:[0-9]+[、.．)）]|[①-⑩]|答[:：]|[●•·\-—n\s])+")


def _clean_step_line(raw_line: str) -> str:
    """去掉句首的序号/「答：」/列表符号/残留标点，返回可直接判断的句子。"""
    line = raw_line.strip(" ·•●-—\t")
    line = _STEP_PREFIX_RE.sub("", line)
    return line.strip(" ·•●-—\t，,、：:；;")


def _is_step_line(line: str) -> bool:
    """判断一句话能不能当步骤引用（只做形式判断，不改写内容）。

    两种情况放行：
        ① 祈使句：句首就是「请/检查/调整/联系…」；
        ② 短句里明确要求用户操作（含「请」「检查」「确认」），
           且不是故障代码表碎片（含「故障」或「请联系维修」的整行多半是
           「X 故障 请联系维修」的表格拼接，截出来没有意义）。
    """
    if any(line.startswith(marker) for marker in STEP_MARKERS):
        return True
    if len(line) > 40 or "故障" in line or "请联系维修" in line:
        return False
    return any(word in line for word in ("请", "检查", "确认"))


def _steps_from_sources(sources: list[dict], limit: int = 4) -> list[dict]:
    """从原文片段里抽取「像操作步骤」的句子，每步保留出处。

    只做切句与筛选，不改写文字；一句话原文就是一步，用户能回查。
    找不到祈使句时退回前几段原文，并把 kind 标成 excerpt，
    前端据此提示「这是原文摘录，不是提炼后的步骤」。
    """
    steps: list[dict] = []
    seen: set[str] = set()
    for source in sources:
        # 说明书排障段常用问号列举检查项（「是否打开了水龙头？」），
        # 问号也必须算句末，否则一整段会被当成一步。
        for raw_line in re.split(r"[\n。；;？?！!]+", source.get("text") or ""):
            line = _clean_step_line(raw_line)
            if len(line) < 8:
                continue
            if not _is_step_line(line):
                continue
            key = line[:40]
            if key in seen:
                continue
            seen.add(key)
            steps.append({
                "index": len(steps) + 1,
                "text": line[:140],
                "kind": "instruction",
                "source": {
                    "doc_title": source.get("doc_title"),
                    "page": source.get("page"),
                    "open_url": source.get("open_url") or source.get("source_url"),
                },
            })
            if len(steps) >= limit:
                return steps
    if steps:
        return steps
    # 没有识别出祈使句：如实陈列原文，不假装是步骤。
    for source in sources[:3]:
        text = (source.get("text") or "").strip().replace("\n", " ")[:140]
        if not text or text[:40] in seen:
            continue
        seen.add(text[:40])
        steps.append({
            "index": len(steps) + 1,
            "text": text,
            "kind": "excerpt",
            "source": {
                "doc_title": source.get("doc_title"),
                "page": source.get("page"),
                "open_url": source.get("open_url") or source.get("source_url"),
            },
        })
    return steps


def _draft(user_id: str, state: dict, category_name: str | None,
           session_id: str) -> dict:
    """按 CRM 档案与已确认设备生成报修草稿；不写库。

    地址、电话、姓名来自 crm_profile；游客没有档案时留空，
    由用户在真实业务里补全。草稿本身也不是工单，只是待确认数据。
    """
    from . import identity
    profile = identity.profile(user_id) or {}
    device = state.get("device") or {}
    return {
        "session_id": session_id,
        "name": profile.get("name") or "",
        "phone": profile.get("phone") or "",
        "address": profile.get("address") or {},
        "device_id": device.get("device_id"),
        "product_id": device.get("product_id"),
        "model": device.get("model"),
        "category_id": device.get("category_id"),
        "category_name": category_name,
        "warranty_end": device.get("warranty_end"),
        "symptom": state.get("symptom") or "",
        "is_mock": True,
        "status_text": "待确认",
    }


def _handoff(reason: dict) -> str:
    """固定转人工话术：不同红线类别只换类别名，其余一字不改。"""
    return (
        f"你描述的情况涉及【{reason['label']}】类专业操作，出于安全考虑，"
        "我不能在这里给出任何自行处置建议。请立即停止操作，"
        f"并联系售后工程师上门处理。客服热线：{HANDOFF_PHONE}。"
    )


def _device_prompt(devices: list[dict]) -> str:
    """询问型号的话术：有设备就列出来，没有就请用户报型号。"""
    if devices:
        options = "；".join(
            f"{index}. {d['model']}（{'保修至 ' + d['warranty_end'] if d['warranty_end'] else '保修期未知'}）"
            for index, d in enumerate(devices, 1))
        return (f"请先确认是哪台机器。你名下登记过：{options}。"
                "回复型号即可；如果是别的机器，也可以直接说完整型号。")
    return "请先告诉我机器的完整型号（例如 KFR-35GW/…、BCD-…、XQG…），再说具体现象。"


# ------------------------------------------------------------
# 对外入口
# ------------------------------------------------------------

def create_session(user_id: str) -> dict:
    """新建售后会话，返回会话、欢迎语与名下设备。"""
    devices = crm.devices(user_id)
    greeting = ("你好，我是售后助手。我会先确认型号，再只按说明书原文给排障步骤；"
                "涉及拆机、电路、制冷剂或燃气的问题，会直接转人工。")
    if devices:
        greeting += " 你名下登记过：" + "、".join(d["model"] for d in devices) + "。"
    created = session.create_session(
        user_id=user_id, agent="aftersales",
        state=_new_state(), greeting=greeting)
    created["stage"] = "need_device"
    created["devices"] = devices
    return created


def get_session(session_id: str, user_id: str) -> dict | None:
    """读取售后会话；不是售后会话或不属于该身份都返回 None。"""
    found = session.get_session(session_id, user_id=user_id)
    if found is None or found.get("agent") != "aftersales":
        return None
    found["state"] = _migrate_state(found.get("state"))
    return found


def handle_message(session_id: str, user_id: str, message: str,
                   mode: str = "rule") -> dict | None:
    """推进一轮售后对话；会话不存在/不属于该身份返回 None。

    参数：
        session_id  售后会话 id；
        user_id     当前身份，必须与会话属主一致；
        message     用户原话（1–500 字，HTTP 层已校验）；
        mode        rule = 原文步骤（默认，确定性、零网络）；
                    llm  = 模型从原文里挑选并改写步骤，校验不过自动回退原文。
                    红线与「已转人工」分支不看这个参数，永远不调用模型。

    执行顺序（顺序本身就是约束）：
        ① 红线 → ② 读会话并迁移状态 → ③ 识别设备/报修意图
        → ④ 决定阶段动作 → ⑤ 同事务写消息与状态。
    """
    message = (message or "").strip()
    if not message:
        raise ValueError("消息不能为空")

    # ① 红线必须最先执行：不依赖会话是否存在之外的东西。
    reason = redline_hit(message)

    with pg.connect() as conn, conn.cursor() as cur:
        apply_timeout(cur)
        cur.execute("""
            SELECT user_id, agent, state FROM conv_session WHERE id=%s
        """, (session_id,))
        row = cur.fetchone()
        if row is None or row[0] != user_id or row[1] != "aftersales":
            return None
        state = _migrate_state(row[2])

        if reason:
            # 红线：固定话术、固定 stage；不再排障，后续消息继续转人工。
            state["stage"] = "redline"
            state["turn"] += 1
            reply = _handoff(reason)
            payload = {
                "kind": "redline",
                "stage": "redline",
                "redline": reason,
                "sources": [],
                "steps": [],
                "ticket_draft": None,
                "reported": state.get("reported"),
            }
            _save_turn(cur, session_id, message, reply, payload, state)
            return {"session_id": session_id, "reply": reply, **payload,
                    "turn": state["turn"], "devices": crm.devices(user_id)}

        if state["stage"] == "redline":
            # 一次红线之后，本会话不再恢复排障；固定话术兜底。
            reason = {"key": "latched", "label": "安全相关", "word": ""}
            reply = _handoff(reason)
            state["turn"] += 1
            payload = {
                "kind": "redline", "stage": "redline", "redline": reason,
                "sources": [], "steps": [], "ticket_draft": None,
                "reported": state.get("reported"),
            }
            _save_turn(cur, session_id, message, reply, payload, state)
            return {"session_id": session_id, "reply": reply, **payload,
                    "turn": state["turn"], "devices": crm.devices(user_id)}

        reply, payload = _advance(cur, user_id, message, state, session_id, mode)
        state["turn"] += 1
        payload.setdefault("stage", state["stage"])
        payload.setdefault("devices", crm.devices(user_id))
        _save_turn(cur, session_id, message, reply, payload, state)
        return {"session_id": session_id, "reply": reply,
                "turn": state["turn"], **payload}


def _advance(cur, user_id: str, message: str, state: dict,
             session_id: str, mode: str = "rule") -> tuple[str, dict]:
    """非红线分支：根据当前阶段与这句话决定回复与下一状态。

    参数：
        mode  仅影响「排障步骤」这一处：rule 直接用原文句子；
              llm 先让模型从同一批原文句子里挑选并改写，校验不过回退原文。
              其它阶段（型号确认、报修草稿、放弃）与规则完全相同。

    返回 (reply, payload)。payload 会被写进 conv_message 与接口响应，
    前端据此渲染步骤、出处与报修草稿。
    """
    devices = crm.devices(user_id)
    matched = _match_model(cur, message)
    report_intent = any(word in message for word in REPORT_WORDS)

    # 任何阶段都可以补充/更换型号；识别到就更新设备。
    if matched:
        device = _device_for_product(user_id, matched["product_id"])
        state["device"] = {
            "device_id": device["device_id"] if device else None,
            "product_id": matched["product_id"],
            "model": matched["model"],
            "category_id": matched["category_id"],
            "category_name": matched["category_name"],
            "warranty_end": device["warranty_end"] if device else None,
        }

    category_name = state["device"]["category_name"] if state.get("device") else None

    # ---- 已解决：关闭流程，不写工单 ----
    if state["stage"] == "asked_resolved" and any(w in message for w in RESOLVED_WORDS):
        state["stage"] = "done"
        reply = "好的，问题已解决，就不创建报修了。如果之后再次出现，可以重新描述现象。"
        return reply, {"kind": "resolved", "stage": "done", "sources": [],
                       "steps": [], "ticket_draft": None,
                       "reported": state.get("reported")}

    # ---- 未解决 / 明确报修：生成报修草稿，等待按钮确认 ----
    unresolved = any(w in message for w in UNRESOLVED_WORDS)
    if (state["stage"] == "asked_resolved" and unresolved) or report_intent:
        if not state.get("device"):
            state["stage"] = "need_device"
            reply = _device_prompt(devices)
            return reply, {"kind": "need_device", "stage": "need_device",
                           "sources": [], "steps": [], "ticket_draft": None,
                           "reported": state.get("reported")}
        if not state.get("symptom"):
            # 用户直接说要报修但还没说现象：先问现象，不凭空生成工单。
            state["stage"] = "need_symptom"
            reply = f"型号已确认：{state['device']['model']}。请描述具体现象，例如「不制冷」「不排水」「开机黑屏」。"
            return reply, {"kind": "need_symptom", "stage": "need_symptom",
                           "sources": [], "steps": [], "ticket_draft": None,
                           "reported": state.get("reported")}
        draft = _draft(user_id, state, category_name, session_id)
        state["stage"] = "report_confirm"
        state["ticket"] = draft
        reply = (
            "我已按你的档案预填了报修信息："
            f"联系人 {draft['name'] or '（未登记）'}，电话 {draft['phone'] or '（未登记）'}，"
            f"型号 {draft['model']}，现象「{draft['symptom']}」。"
            "确认无误请点击下方「确认报修」提交；回复「取消」可以放弃。"
        )
        return reply, {"kind": "ticket_draft", "stage": "report_confirm",
                       "sources": state.get("sources", []),
                       "steps": state.get("steps", []),
                       "ticket_draft": draft,
                       "reported": state.get("reported")}

    # ---- 放弃报修 ----
    if state["stage"] == "report_confirm" and any(w in message for w in CANCEL_WORDS):
        state["stage"] = "done"
        state["ticket"] = None
        reply = "已放弃这次报修，没有创建工单。需要时随时可以重新描述现象。"
        return reply, {"kind": "cancelled", "stage": "done", "sources": [],
                       "steps": [], "ticket_draft": None,
                       "reported": state.get("reported")}

    # ---- 还在确认草稿：不重复生成，提示按钮 ----
    if state["stage"] == "report_confirm":
        draft = state.get("ticket") or {}
        reply = (
            f"报修草稿还在等你确认：型号 {draft.get('model')}，"
            f"现象「{draft.get('symptom')}」。请点击「确认报修」提交，或回复「取消」。"
        )
        return reply, {"kind": "ticket_draft", "stage": "report_confirm",
                       "sources": state.get("sources", []),
                       "steps": state.get("steps", []),
                       "ticket_draft": draft,
                       "reported": state.get("reported")}

    # ---- 还没确认型号 ----
    if not state.get("device"):
        # 用户先描述现象、后报型号时，把现象暂存下来；
        # 否则确认型号后还得让用户把同一句话再说一遍。
        if not report_intent and len(message) >= 4:
            state["pending_symptom"] = message
        state["stage"] = "need_device"
        # _device_prompt 里已经包含「也可以说别的型号」，不再追加，避免重复。
        reply = _device_prompt(devices)
        return reply, {"kind": "need_device", "stage": "need_device",
                       "sources": [], "steps": [], "ticket_draft": None,
                       "reported": state.get("reported")}

    # ---- 型号已确认，判断这句话是现象还是别的 ----
    # 用户刚报完型号、还没说现象时，这句话本身可能只是型号（例如直接回复 model）。
    model_only = matched and _norm(message).upper() == _norm(matched["model"]).upper()
    if model_only and not state.get("symptom"):
        if state.get("pending_symptom"):
            # 之前说过现象：直接用它排障，不要求用户重复描述。
            symptom_text = state["pending_symptom"]
        else:
            state["stage"] = "need_symptom"
            reply = f"型号已确认：{state['device']['model']}。请描述具体现象，例如「不制冷」「不排水」「开机黑屏」。"
            return reply, {"kind": "need_symptom", "stage": "need_symptom",
                           "sources": [], "steps": [], "ticket_draft": None,
                           "reported": state.get("reported")}
    else:
        # 去掉话里的型号再检索，避免「型号 型号 现象」的重复查询。
        symptom_text = message
        if matched:
            symptom_text = re.sub(re.escape(matched["model"]), "",
                                  symptom_text, flags=re.IGNORECASE)
            symptom_text = symptom_text.strip(" ，,。.、") or message

    # 新现象覆盖旧现象（用户可能换了描述）；保留原文，不改写。
    state["symptom"] = symptom_text
    state["pending_symptom"] = ""
    state["stage"] = "troubleshoot"

    # 「出问题了」「坏了」这类说法检索不出排障段落，强行检索只会命中
    # 安全须知之类的无关内容。先问清具体现象，再进检索。
    if _is_vague_symptom(symptom_text):
        state["stage"] = "need_symptom"
        state["pending_symptom"] = symptom_text
        reply = (
            f"型号已确认：{state['device']['model']}。具体是什么现象？"
            "例如「黑屏」「不制冷」「不排水」「有异响」。"
            "说明书写到的现象，我才能给出对应步骤。"
        )
        return reply, {"kind": "need_symptom", "stage": "need_symptom",
                       "sources": [], "steps": [], "ticket_draft": None,
                       "reported": state.get("reported")}

    fault_rows = _fault_code_rows(symptom_text, state["device"]["category_id"])
    sources = _search_sources(state["device"]["model"], symptom_text,
                              state["device"]["category_id"])
    if fault_rows and not sources:
        # 只有故障码表、没有说明书片段时，把故障码含义作为证据来源。
        sources = [{
            "doc_title": f"故障码 {row['code']}",
            "page": row.get("source_page"),
            "text": f"{row['meaning']}；可能原因：{row.get('cause') or '未标注'}",
            "open_url": None,
        } for row in fault_rows]

    # 步骤来源：默认逐句引用原文；mode=llm 时才让模型从同一批原文句子里
    # 挑选并改写。narrative 会校验编号、数字、危险动作词与热线句，
    # 任何一条不合格就返回 None，这里整体回退原文步骤——步骤永远有出处。
    composed_steps = None
    if mode == "llm":
        composed_steps = narrative.compose_aftersales_steps(
            model=state["device"]["model"], symptom=symptom_text, sources=sources)
    steps = composed_steps or _steps_from_sources(sources)
    compose_mode = "llm" if composed_steps else "rule"
    state["sources"] = sources
    state["steps"] = steps

    if not steps:
        # 无资料：明确拒答，不用常识补；给出报修作为下一步。
        state["stage"] = "refused"
        reply = (
            f"说明书里没有检索到和「{symptom_text}」直接相关的处理步骤，我不会用常识补答。"
            "可以换个说法描述现象，或回复「报修」由工程师判断。"
        )
        return reply, {"kind": "refused", "stage": "refused",
                       "sources": [], "steps": [], "ticket_draft": None,
                       "reported": state.get("reported")}

    state["stage"] = "asked_resolved"
    if compose_mode == "llm":
        # 改写后的步骤仍逐条绑定原文出处，话术必须如实说明「整理」而不是「原创」。
        header = (f"型号 {state['device']['model']}，以下步骤由模型从说明书原文中"
                  "挑选整理，每步都标了出处：")
    else:
        header = f"型号 {state['device']['model']}，以下步骤全部来自说明书原文，每步都标了出处："
    lines = [header]
    for step in steps:
        page = f"第 {step['source']['page']} 页" if step["source"].get("page") else "页码未标注"
        lines.append(f"{step['index']}. {step['text']}（《{step['source'].get('doc_title') or '产品资料'}》{page}）")
    if any(step["kind"] == "excerpt" for step in steps):
        lines.append("说明：以上是原文摘录，没有提炼成步骤，请以说明书原文为准。")
    lines.append("按上面步骤试过后，问题解决了吗？回复「解决了」或「没解决」。")
    reply = "\n".join(lines)
    return reply, {"kind": "troubleshoot", "stage": "asked_resolved",
                   "sources": sources, "steps": steps,
                   "compose": compose_mode,
                   "ticket_draft": None, "reported": state.get("reported")}


def _ticket_no() -> str:
    """工单号：SV + UTC 秒级时间 + 6 位随机，避免并发重号。"""
    return f"SV{datetime.now(timezone.utc):%Y%m%d%H%M%S}{secrets.randbelow(1_000_000):06d}"


def confirm_report(session_id: str, user_id: str, confirmed: bool) -> dict:
    """用户显式确认后写 svc_order；重复调用返回已有工单，不重复插入。

    参数：
        confirmed  必须为 True。为 False 时直接抛 ConfirmationRequired——
                    这是 docs/24 §3.4「必须携带显式确认标记」的落地点，
                    不接受「会话里说过」这种隐式判断。
    """
    if not confirmed:
        raise ConfirmationRequired("必须由用户显式确认后才能创建维修工单")

    with pg.connect() as conn, conn.cursor() as cur:
        apply_timeout(cur)
        # 锁会话行：双击确认时第二笔排队，看到 reported 已存在就幂等返回。
        cur.execute("""
            SELECT user_id, agent, state FROM conv_session
             WHERE id=%s FOR UPDATE
        """, (session_id,))
        row = cur.fetchone()
        if row is None or row[0] != user_id or row[1] != "aftersales":
            raise LookupError("未找到这个售后会话")
        state = _migrate_state(row[2])

        if state.get("reported"):
            return {"already": True, "ticket": state["reported"]}

        if state.get("stage") != "report_confirm" or not state.get("ticket"):
            raise TicketStateError("当前没有待确认的报修草稿")
        draft = state["ticket"]

        cur.execute("""
            SELECT id FROM crm_profile WHERE user_id=%s
        """, (user_id,))
        profile_row = cur.fetchone()
        profile_id = profile_row[0] if profile_row else None

        order_no = _ticket_no()
        cur.execute("""
            INSERT INTO svc_order
                (order_no, profile_id, device_id, category_id, model,
                 symptom, status, address, is_mock)
            VALUES (%s, %s, %s, %s, %s, %s, 'new', %s::jsonb, TRUE)
            RETURNING id, created_at
        """, (order_no, profile_id, draft.get("device_id"),
              draft.get("category_id"), draft.get("model"),
              draft.get("symptom") or "",
              json.dumps(draft.get("address") or {}, ensure_ascii=False)))
        ticket_id, created_at = cur.fetchone()

        ticket = {
            "id": ticket_id,
            "order_no": order_no,
            "profile_id": profile_id,
            "device_id": draft.get("device_id"),
            "category_id": draft.get("category_id"),
            "category_name": draft.get("category_name"),
            "model": draft.get("model"),
            "symptom": draft.get("symptom"),
            "address": draft.get("address") or {},
            "status": "new",
            "status_text": "待受理",
            "is_mock": True,
            "created_at": created_at.isoformat(),
        }
        state["stage"] = "done"
        state["reported"] = ticket
        state["ticket"] = None
        reply = (f"已创建维修工单 {order_no}，状态：待受理。"
                 "工程师会按预留电话联系你，请保持电话畅通。")
        _save_turn(cur, session_id, "（用户点击确认报修）", reply,
                   {"kind": "reported", "stage": "done", "ticket_draft": None,
                    "reported": ticket, "sources": [], "steps": []}, state)
        return {"already": False, "ticket": ticket}
