"""
领域模型：用「业务语言」描述这个平台里的东西。

为什么单独一层？
---------------
初学者容易把「数据库行」「API 返回的 dict」「模型输出」混着用，
结果任何一方改字段，全链路都要跟着动。

分层的做法：
    领域模型（本文件）  ← 业务概念，纯 Python，不依赖数据库/框架
        ↑              ↓
    存储层          服务层

领域模型是「合同」，存储层和服务层都按它来。这样换数据库、
换 Web 框架，业务概念不用改。

本项目只有 5 个核心概念：
    Category   品类（电视/空调…）—— 来自配置
    Product    产品（一个具体型号）
    Document   一份原始文档
    Chunk      文档切出来的一个知识块（检索的最小单位）
    ParamValue 一个产品的某个参数的取值（带出处）
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from typing import Any


# ============================================================
# 枚举
# ============================================================

class DocType(str, Enum):
    """文档类型。不同类型走不同的解析与切块策略。"""

    SPEC = "spec"                  # 规格书
    MANUAL = "manual"              # 说明书 / 安装指南
    FAQ = "faq"                    # 常见问题
    SERVICE_SCRIPT = "service_script"   # 客服话术
    FAULT_CODE = "fault_code"      # 故障码表
    POLICY = "policy"              # 售后政策 / 保修
    MARKETING = "marketing"        # 宣传物料
    TRAINING = "training"          # 培训材料
    OTHER = "other"


class DocStatus(str, Enum):
    RAW = "raw"                # 刚进来，未解析
    PARSED = "parsed"          # 已解析
    EXTRACTED = "extracted"    # 已抽取
    INDEXED = "indexed"        # 已建立检索索引（可上线）
    FAILED = "failed"


class ProductStatus(str, Enum):
    ON_SALE = "on_sale"        # 在售
    DISCONTINUED = "discontinued"   # 停产
    UPCOMING = "upcoming"      # 即将上市

    # 注意：这个字段是「知识时效性」的落点。
    # 停产型号的知识不该被当成在售产品推荐 —— 这是内部平台的真实需求。


class ValueSource(str, Enum):
    """参数值的来源通道。用于事后追溯「这个数是怎么来的」。"""

    TABLE = "table"            # 表格抽取
    NER = "ner"                # 序列标注抽取
    LLM = "llm"                # 大模型抽取
    RULE = "rule"              # 规则/正则
    MANUAL = "manual"          # 人工录入


# ============================================================
# 出处（溯源的核心）
# ============================================================

@dataclass(slots=True)
class Provenance:
    """一条信息的出处。

    为什么每个值都要带这个？因为「内部平台答错要背锅」——
    用户必须能点开看到「这个 HDMI 2.1 是从哪份文档第几页读出来的」。
    """

    document_id: int | None = None
    page: int | None = None
    bbox: tuple[float, float, float, float] | None = None   # 坐标，用于画框
    raw_text: str = ""                                      # 原文片段
    source: ValueSource = ValueSource.RULE
    confidence: float = 1.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "document_id": self.document_id,
            "page": self.page,
            "bbox": list(self.bbox) if self.bbox else None,
            "raw_text": self.raw_text,
            "source": self.source.value,
            "confidence": self.confidence,
        }


# ============================================================
# 文档
# ============================================================

@dataclass(slots=True)
class Document:
    id: int | None = None
    category_id: str | None = None          # 可能未知（还没判定）
    doc_type: DocType = DocType.OTHER
    title: str = ""
    source_path: str = ""                    # 本地路径
    source_url: str = ""                     # 若来自网络
    published_at: date | None = None
    checksum: str = ""                       # 用于增量更新：内容没变就不重跑
    status: DocStatus = DocStatus.RAW
    created_at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "category_id": self.category_id,
            "doc_type": self.doc_type.value,
            "title": self.title,
            "source_path": self.source_path,
            "source_url": self.source_url,
            "published_at": self.published_at.isoformat() if self.published_at else None,
            "checksum": self.checksum,
            "status": self.status.value,
        }


@dataclass(slots=True)
class Chunk:
    """检索的最小单位。

    ⚠️ 关键设计：chunk 必须知道自己是「哪个文档的第几块」，
       否则检索出内容也无法溯源。
    """

    id: int | None = None
    document_id: int | None = None
    seq: int = 0                    # 在文档内的顺序
    text: str = ""
    token_count: int = 0
    section: str = ""               # 所属章节标题（structure_aware 切块时有用）
    page: int | None = None
    embedding: list[float] | None = None
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def provenance(self) -> Provenance:
        return Provenance(document_id=self.document_id, page=self.page, raw_text=self.text)


# ============================================================
# 产品与参数
# ============================================================

@dataclass(slots=True)
class Product:
    id: int | None = None
    category_id: str = ""
    model: str = ""                 # 文档里出现的原始写法（保留原样，便于溯源）
    model_normalized: str = ""      # 归一化后的规范型号（用于去重与匹配）
    series: str = ""                # 系列，如 C655 / Q10K
    brand: str = "TCL"
    status: ProductStatus = ProductStatus.ON_SALE
    release_date: date | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "category_id": self.category_id,
            "model": self.model,
            "model_normalized": self.model_normalized,
            "series": self.series,
            "brand": self.brand,
            "status": self.status.value,
        }


@dataclass(slots=True)
class ParamValue:
    """某个产品的某个参数的取值。EAV 里的那条「值」。

    设计要点：
    - value_raw 存原文（"壹佰贰拾万"、"120Hz"）—— 保真、可溯源
    - value_num / value_text 存归一化结果 —— 可比较、可筛选
    - provenance 记出处 —— 可追溯
    三者缺一不可。
    """

    product_id: int | None = None
    parameter_key: str = ""
    value_raw: str = ""                      # 原始写法，一字不改
    value_num: float | None = None           # 数值归一化结果
    value_text: str = ""                     # 文本归一化结果
    provenance: Provenance = field(default_factory=Provenance)

    @property
    def is_empty(self) -> bool:
        return self.value_num is None and not self.value_text

    def to_dict(self) -> dict[str, Any]:
        return {
            "product_id": self.product_id,
            "parameter_key": self.parameter_key,
            "value_raw": self.value_raw,
            "value_num": self.value_num,
            "value_text": self.value_text,
            "provenance": self.provenance.to_dict(),
        }


# ============================================================
# 故障码（独立概念，因为它的结构特殊）
# ============================================================

@dataclass(slots=True)
class FaultCode:
    """故障码条目。售后场景的刚需，结构比普通参数复杂（一码对多步骤）。"""

    id: int | None = None
    category_id: str = ""
    code: str = ""                   # 如 E5、F1、P0
    meaning: str = ""                # 含义
    cause: str = ""                  # 可能原因
    solution: list[str] = field(default_factory=list)   # 处理步骤（有序）
    applies_to: list[str] = field(default_factory=list) # 适用型号
    provenance: Provenance = field(default_factory=Provenance)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "category_id": self.category_id,
            "code": self.code,
            "meaning": self.meaning,
            "cause": self.cause,
            "solution": self.solution,
            "applies_to": self.applies_to,
            "provenance": self.provenance.to_dict(),
        }


# ============================================================
# 查询意图（在线链路的「分流开关」）
# ============================================================

class Intent(str, Enum):
    """用户问题的类型。决定走哪条链路 —— 这是「不做万能 RAG」的落点。"""

    PARAM_QUERY = "param_query"      # 参数查询 → SQL
    DOC_QA = "doc_qa"                # 文档问答 → 混合检索 + RAG
    COMPARE = "compare"              # 参数对比 → SQL ×2 + 表格
    FAULT = "fault"                  # 故障排查 → 键值 + RAG
    CALCULATE = "calculate"          # 需计算 → 规则/工具
    REJECT = "reject"                # 超出范围 → 拒答


@dataclass(slots=True)
class QueryPlan:
    """一次提问被解析后的「执行计划」。

    这个结构就是「意图路由」的产物：把自然语言问题翻译成
    「用什么方式、查什么、查哪个品类」。

    ⚠️ 注意：这一步**不产出答案**，只产出计划。
       把「理解问题」和「回答问题」分开，是让系统可调试的关键 ——
       答错了你能一眼看到是「理解错了」还是「检索错了」。
    """

    intent: Intent = Intent.DOC_QA
    category_id: str | None = None
    models: list[str] = field(default_factory=list)          # 涉及的型号（已归一化）
    parameter_keys: list[str] = field(default_factory=list)  # 涉及的参数
    fault_code: str | None = None
    raw_query: str = ""
    confidence: float = 1.0
    notes: list[str] = field(default_factory=list)   # 路由时的判断依据，便于调试

    def to_dict(self) -> dict[str, Any]:
        return {
            "intent": self.intent.value,
            "category_id": self.category_id,
            "models": self.models,
            "parameter_keys": self.parameter_keys,
            "fault_code": self.fault_code,
            "raw_query": self.raw_query,
            "confidence": self.confidence,
            "notes": self.notes,
        }
