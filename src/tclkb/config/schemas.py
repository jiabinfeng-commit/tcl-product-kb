"""
配置的「数据模型」与「校验规则」。

为什么需要这个文件？
-------------------
配置文件（YAML）是纯文本，写错了没人拦你：
    - 把 value_type 写成 "Number"（大写）→ 运行时才发现
    - 漏了 required 字段           → 跑到一半才崩
    - 参数 key 重复                → 静默覆盖，莫名其妙

用 Pydantic 定义 schema 后，**加载配置的那一刻**就会校验：
    配置写错 = 启动就报错，且告诉你是哪一行哪个字段。

这就是工程和脚本的区别：错误要早暴露，而且要有指向性。
"""

from __future__ import annotations

import re
from enum import Enum
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, field_validator, model_validator


# ============================================================
# 本地模型地址判定
# ============================================================

# 单标签主机名：不含点，公网 DNS 无法解析，只可能来自本机 / 容器网络 / 局域网。
_SINGLE_LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")


def is_private_model_host(hostname: str | None) -> bool:
    """模型服务地址是否只能从本机或容器内网访问。

    允许两类：
      1. loopback：127.0.0.1 / localhost / ::1
      2. 单标签主机名：Docker Compose 服务名、K8s Service 名（如 ollama、db）

    为什么不只允许 loopback：容器里 Ollama 只能通过 compose 服务名访问，
    写成 127.0.0.1 会指向应用容器自己。单标签名无法从公网 DNS 解析，
    明文 HTTP 的风险与 loopback 等价；公网地址与局域网 IP 仍强制 HTTPS。
    """
    if not hostname:
        return False
    host = hostname.strip("[]").lower()
    if host in {"127.0.0.1", "localhost", "::1"}:
        return True
    return bool(_SINGLE_LABEL.fullmatch(host))


# ============================================================
# 枚举
# ============================================================

class ValueType(str, Enum):
    """参数值的类型。决定后续怎么归一化、怎么存、怎么比。"""

    NUMBER = "number"      # 连续数值，可带单位（120Hz、518L）
    INTEGER = "integer"    # 整数（背光分区数）
    ENUM = "enum"          # 有限取值（一级能效、4K）
    BOOLEAN = "boolean"    # 有/无（是否支持 VRR）
    TEXT = "text"          # 自由文本（接口列表、面板类型）


# ============================================================
# 型号识别规则
# ============================================================

class ModelPattern(BaseModel):
    """一条型号识别规则。用正则从非结构化文本里捞候选型号。"""

    name: str = Field(..., min_length=2)
    description: str = ""
    regex: str = Field(..., min_length=2)
    normalize_order: list[int] = Field(
        default_factory=list,
        description="按此顺序拼接正则的捕获组，得到归一化型号。空则用第 1 组。",
    )
    size_group: int = Field(
        0,
        description=(
            "捕获组序号：该组是「尺寸」。**尺寸是产品身份的一部分**，"
            "所以它要参与 normalize_order（进 normalized），"
            "同时被单独取出记到 size_hint，并从 normalized 里扣掉得到 series。"
            "\n\n"
            "为什么尺寸必须进 normalized：55C11 与 85C11 的**参数不同**"
            "（背光分区数、功耗、尺寸参数都不一样），是两个不同的产品。"
            "若把尺寸剥掉，两者会塌缩成一个产品，查 55C11 的分区数会查到 85C11 的。"
            "\n\n"
            "（早期版本把尺寸排除在型号身份之外，是个错误决定，已修正。）"
        ),
    )
    examples: list[str] = Field(default_factory=list)
    caveat: str = Field("", description="已知局限，提醒接入真实数据时要收紧")

    @field_validator("regex")
    @classmethod
    def _regex_must_compile(cls, v: str) -> str:
        # 正则在加载时就编译一次。非法正则 = 启动报错，不留到抽取时炸。
        import re

        try:
            re.compile(v)
        except re.error as e:
            raise ValueError(f"正则无法编译: {e}") from e
        return v

    @model_validator(mode="after")
    def _size_group_in_order(self) -> "ModelPattern":
        """尺寸组**必须**在 normalize_order 里 —— 尺寸是产品身份的一部分。"""
        if self.size_group and self.normalize_order and self.size_group not in self.normalize_order:
            raise ValueError(
                f"size_group={self.size_group} 必须在 normalize_order 里"
                f"（尺寸是产品身份的一部分，不能剥掉）"
            )
        return self

    @field_validator("examples")
    @classmethod
    def _examples_should_match(cls, v: list[str], info: Any) -> list[str]:
        """自检：examples 必须能被自己的正则匹配到。

        这是一个很便宜但很值的一致性检查 —— 它能在配置阶段就发现
        「写的示例和写的正则对不上」这种低级错误。
        """
        regex = info.data.get("regex")
        if not regex or not v:
            return v
        import re

        compiled = re.compile(regex)
        bad = [ex for ex in v if not compiled.search(ex)]
        if bad:
            raise ValueError(f"examples 与 regex 不匹配: {bad}")
        return v


# ============================================================
# 参数维度
# ============================================================

class ParameterDef(BaseModel):
    """一个参数维度的定义。品类之间靠这个结构「统一描述、各自取值」。"""

    key: str = Field(..., pattern=r"^[a-z][a-z0-9_]*$",
                     description="稳定标识，代码里用它，不用中文名")
    name: str = Field(..., min_length=1, description="展示名，中文")
    value_type: ValueType
    unit: str = Field("", description="原始单位（如「英寸」）")
    normalized_unit: str = Field("", description="归一化单位（如 inch）")
    dimensionless: bool = Field(
        False,
        description="无量纲数值（如 APF 能效比）。显式声明，避免和「忘了写单位」混淆",
    )
    aliases: list[str] = Field(default_factory=list, description="文本里可能的叫法")
    allowed_values: list[str] = Field(default_factory=list, description="enum 类型的取值域")
    required: bool = False
    comparable: bool = Field(True, description="是否参与跨产品参数对比")

    @model_validator(mode="after")
    def _check_consistency(self) -> "ParameterDef":
        if self.value_type is ValueType.ENUM and not self.allowed_values:
            raise ValueError(f"参数 {self.key}: enum 类型必须给 allowed_values")
        if self.value_type is not ValueType.ENUM and self.allowed_values:
            raise ValueError(f"参数 {self.key}: 只有 enum 类型才该有 allowed_values")

        if self.value_type in (ValueType.NUMBER, ValueType.INTEGER):
            if self.dimensionless:
                # 显式声明无量纲：不该有单位，避免自相矛盾
                if self.unit or self.normalized_unit:
                    raise ValueError(
                        f"参数 {self.key}: 声明了 dimensionless 就不该再给 unit/normalized_unit"
                    )
            else:
                # 有量纲的数值：必须给单位，否则不同写法无法换算比较
                if not self.unit or not self.normalized_unit:
                    raise ValueError(
                        f"参数 {self.key}: 数值型必须给 unit 和 normalized_unit；"
                        f"确实无量纲就显式写 dimensionless: true"
                    )
        return self


# ============================================================
# 品类
# ============================================================

class CategoryDef(BaseModel):
    """一个品类的完整定义。加品类 = 加一份这个结构的 YAML。"""

    id: str = Field(..., pattern=r"^[a-z][a-z0-9_]*$")
    name: str = Field(..., min_length=1)
    display_name: str = ""
    aliases: list[str] = Field(default_factory=list)
    compare_group: str = Field("", description="同组品类可做参数对比")
    model_patterns: list[ModelPattern] = Field(default_factory=list)
    # 品类级排除词：这些**看起来像型号但不是产品型号**。
    #
    # ⚠️ 为什么需要（实测踩的坑）：
    #   制冷剂型号 R32 / R410A / R134a 的形态是「字母+数字」，
    #   和电视系列名 C11 / X11 / Q10K **完全同形**。
    #   于是 tv 的正则 `([A-Z]{1,3})(\d{1,3})` 把 R32 当成型号命中
    #   → 表格里 `R32制冷剂` 这格的"型号"被识别成 R32
    #   → 参数挂到了错误的型号上。
    #
    #   正则收紧不了（C11 和 R32 在字符层面确实没区别），
    #   所以用**排除词**在配置层解决。
    model_excludes: list[str] = Field(
        default_factory=list,
        description="品类级排除词：看起来像型号但不是产品型号（如制冷剂型号 R32/R410A）",
    )
    quantity_hints: list[str] = Field(default_factory=list)

    # ★ Step 2 新增：上下文线索
    #
    # 为什么需要它？—— Step 2 用真实数据验证后发现：
    #   门锁的 C10/X9  与  电视的 C11/X11  形态完全相同，
    #   纯靠型号正则**在原理上不可能**区分品类。
    #
    # 所以正则只负责「召回候选」，品类判定必须靠上下文。
    # 这里的词就是上下文证据，优先级从高到低：
    #   ① URL 分区（/tvs/… 最可靠，由 sitemap 决定，不在这里配）
    #   ② 文本里的品类词（本字段）
    #   ③ 参数名线索（参数识别命中哪些维度的参数）
    context_hints: list[str] = Field(
        default_factory=list,
        description="文本中出现这些词时，倾向判定为本品类（用于型号同形时的消歧）",
    )

    parameters: list[ParameterDef] = Field(...)

    @model_validator(mode="after")
    def _check_category(self) -> "CategoryDef":
        if not self.parameters:
            raise ValueError(f"品类 {self.id}: 至少要定义 1 个参数")

        # 参数 key 不能重复 —— 否则会静默覆盖
        seen: dict[str, int] = {}
        for p in self.parameters:
            seen[p.key] = seen.get(p.key, 0) + 1
        dup = [k for k, c in seen.items() if c > 1]
        if dup:
            raise ValueError(f"品类 {self.id}: 参数 key 重复 {dup}")

        # key 不能和别名撞（别名是给文本匹配用的，撞了会产生歧义）
        keys = {p.key for p in self.parameters}
        alias_all = [a for p in self.parameters for a in p.aliases]
        overlap = keys & set(alias_all)
        if overlap:
            raise ValueError(f"品类 {self.id}: 参数 key 与别名冲突 {overlap}")

        return self

    # ---------- 便捷访问 ----------

    @property
    def all_names(self) -> list[str]:
        """品类名 + 所有别名，用于从文本里匹配品类。"""
        return [self.name, *self.aliases]

    @property
    def comparable_keys(self) -> list[str]:
        return [p.key for p in self.parameters if p.comparable]

    def get_parameter(self, key: str) -> ParameterDef | None:
        return next((p for p in self.parameters if p.key == key), None)

    def match_alias(self, text: str) -> str | None:
        """在文本里找参数别名，命中则返回对应 param key。

        注意：这里用「最长别名优先」——否则 "屏幕尺寸" 会被 "屏幕" 抢先匹配。
        这个细节很容易被忽略，但它是「抽不准」的常见原因之一。
        """
        hits: list[tuple[int, str]] = []
        for p in self.parameters:
            for a in p.aliases:
                if a in text:
                    hits.append((len(a), p.key))
        if not hits:
            return None
        hits.sort(reverse=True)
        return hits[0][1]


# ============================================================
# 全局设置
# ============================================================

class StorageConfig(BaseModel):
    postgres: dict[str, Any] = Field(default_factory=dict)
    milvus: dict[str, Any] = Field(default_factory=dict)


class ModelConfig(BaseModel):
    name: str
    # local = 本机推理服务（如 Ollama）。只允许 loopback 明文 HTTP，不需要 api_key。
    provider: Literal["cloud", "local", "disabled"] = "disabled"
    base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    api_key_env: str = "DASHSCOPE_API_KEY"
    dimensions: int = Field(1024, ge=1)
    batch_size: int = Field(20, ge=1, le=20)
    timeout: float = Field(60.0, gt=0)
    # Kept only for old config compatibility; no runtime loads local weights.
    local_path: str = ""
    device: Literal["auto", "cpu", "mps", "cuda"] = "auto"

    @model_validator(mode="before")
    @classmethod
    def _reject_removed_budget(cls, data):
        """额度限制已整体移除，残留的键必须报错而不是被静默忽略。

        pydantic 默认 extra='ignore'，若只是删字段，配置里写着
        `token_budget: 1000000` 也不会报错——使用者会以为它还在管事。
        """
        if isinstance(data, dict):
            stale = sorted({"token_budget", "budget_scope", "budget_ledger"} & set(data))
            if stale:
                raise ValueError(
                    f"嵌入额度限制已移除，请从配置中删除 {', '.join(stale)}；"
                    "现在不设任何用量上限"
                )
        return data

    @model_validator(mode="after")
    def _cloud_endpoint(self) -> "ModelConfig":
        if self.provider == "cloud" and (not self.name or not self.api_key_env
                                          or not self.base_url.startswith("https://")):
            raise ValueError("云模型需配置 name、HTTPS base_url 与 api_key_env")
        if self.provider == "local":
            # 放行本机/容器内网的明文 HTTP，是为了不强迫给 Ollama 配 TLS；
            # 但公网地址不能借这个口子绕过 HTTPS。
            if not self.name:
                raise ValueError("本地模型需配置 name")
            if not is_private_model_host(urlsplit(self.base_url).hostname):
                raise ValueError(
                    "本地模型 base_url 必须指向 loopback、容器内服务名或私有网段"
                )
        return self


class ModelsConfig(BaseModel):
    embedding: ModelConfig
    ner: ModelConfig
    generator: ModelConfig


class RetrievalConfig(BaseModel):
    bm25_top_k: int = Field(40, ge=1)
    vector_top_k: int = Field(40, ge=1)
    fusion: Literal["rrf"] = "rrf"
    rrf_k: int = Field(60, ge=1)
    rerank_top_k: int = Field(5, ge=1)
    min_relevance_score: float = Field(0.35, ge=0.0, le=1.0)
    min_similarity: float = Field(0.50, ge=-1.0, le=1.0)
    min_query_similarity: float = Field(0.60, ge=-1.0, le=1.0)


class ChunkingConfig(BaseModel):
    strategy: Literal["structure_aware", "fixed", "semantic"] = "structure_aware"
    chunk_size: int = Field(512, ge=64)
    chunk_overlap: int = Field(64, ge=0)

    @model_validator(mode="after")
    def _overlap_must_be_smaller(self) -> "ChunkingConfig":
        if self.chunk_overlap >= self.chunk_size:
            raise ValueError("chunk_overlap 必须小于 chunk_size，否则切块会死循环")
        return self


class AgentConfig(BaseModel):
    """P10 Agent 的运行参数（docs/31 §5.2、§12）。

    字段：
        enabled                   总开关；关掉后 /api/shop/agent/* 返回 503，
                                  旧接口不受影响（灰度回退用）
        max_steps                 单轮最多几次工具调用；用尽后强制作答，
                                  防止模型在「再查一次」里循环烧钱
        turn_timeout              单轮超时（秒）；超时直接降级到确定性管线
        recursion_limit           图级递归上限，兜住条件边成环
        max_messages              上下文条数上限，超出后更早的内容压成 summary
        model_decision            决策模型名；空串 = 沿用 models.generator
        model_compose             表达模型名；空串 = 沿用 models.generator
        checkpoint                持久化后端：memory（M1）/ postgres（M2）
        checkpoint_retention_days 预留字段：当前不直接读取。检查点按「所属会话
                                  是否仍存在」清理，保留期由 conv_session 统一决定
    """

    enabled: bool = True
    max_steps: int = Field(6, ge=1, le=12)
    turn_timeout: float = Field(20.0, gt=0, le=120)
    recursion_limit: int = Field(20, ge=4, le=60)
    max_messages: int = Field(12, ge=4, le=40)
    model_decision: str = ""
    model_compose: str = ""
    checkpoint: Literal["memory", "postgres"] = "memory"
    checkpoint_retention_days: int = Field(7, ge=1, le=90)


class Settings(BaseModel):
    project: dict[str, Any] = Field(default_factory=dict)
    # 兼容层开关：false 时 /api/ask、/shop/guide 等旧编排接口返回 410。
    # 默认 true 保证离线回归脚本零改动；容器部署在 compose 里设为 false。
    legacy_api_enabled: bool = True
    categories_dir: str = "config/categories"
    paths: dict[str, str] = Field(default_factory=dict)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    models: ModelsConfig
    retrieval: RetrievalConfig = Field(default_factory=RetrievalConfig)
    chunking: ChunkingConfig = Field(default_factory=ChunkingConfig)
    runtime: dict[str, Any] = Field(default_factory=dict)
    # 带默认值：老的 settings.yaml 没有 agent 段也能启动，配置缺失不阻塞现有功能。
    agent: AgentConfig = Field(default_factory=AgentConfig)
