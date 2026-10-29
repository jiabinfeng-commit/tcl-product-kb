-- ============================================================
-- 数据模型 DDL · TCL 产品知识平台
-- ------------------------------------------------------------
-- 设计决策见 docs/00-技术思路.md §四「决策 1」。
--
-- 核心取舍：参数存储用 EAV 而不是「每品类一张表」，
--          因为加品类不能改 schema。EAV 的查询劣势用物化视图补。
-- ============================================================

-- ------------------------------------------------------------
-- 1. 品类字典（从 config/categories/*.yaml 同步过来）
-- ------------------------------------------------------------
-- 配置是「源」，数据库是「副本」。同步方向永远 配置 → 数据库。
CREATE TABLE IF NOT EXISTS categories (
    id              TEXT PRIMARY KEY,            -- 如 tv / air_conditioner
    name            TEXT NOT NULL,
    display_name    TEXT NOT NULL,
    compare_group   TEXT,                        -- 同组可跨品类对比
    sort_order      INTEGER DEFAULT 0,
    synced_at       TIMESTAMPTZ DEFAULT now()
);

-- ------------------------------------------------------------
-- 2. 参数维度字典（也从 YAML 同步）
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS parameters (
    id              BIGSERIAL PRIMARY KEY,
    category_id     TEXT NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
    key             TEXT NOT NULL,               -- appliance 内的稳定标识
    name            TEXT NOT NULL,               -- 展示名
    value_type      TEXT NOT NULL,               -- number|integer|enum|boolean|text
    unit            TEXT,
    normalized_unit TEXT,
    aliases         JSONB DEFAULT '[]'::jsonb,   -- 别名数组，便于检索时反查
    allowed_values  JSONB DEFAULT '[]'::jsonb,   -- enum 取值域
    is_required     BOOLEAN DEFAULT FALSE,
    comparable      BOOLEAN DEFAULT TRUE,
    UNIQUE (category_id, key)
);

CREATE INDEX IF NOT EXISTS idx_parameters_category ON parameters(category_id);

-- ------------------------------------------------------------
-- 3. 原始文档
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS documents (
    id              BIGSERIAL PRIMARY KEY,
    category_id     TEXT REFERENCES categories(id) ON DELETE SET NULL,
    doc_type        TEXT NOT NULL DEFAULT 'other',
    title           TEXT,
    source_path     TEXT,
    source_url      TEXT,
    published_at    DATE,
    -- checksum 是「增量更新」的开关：内容没变就跳过整条流水线，
    -- 避免每次重跑都白算几小时的抽取。
    checksum        TEXT,
    status          TEXT NOT NULL DEFAULT 'raw',  -- raw|parsed|extracted|indexed|failed
    meta            JSONB DEFAULT '{}'::jsonb,
    created_at      TIMESTAMPTZ DEFAULT now(),
    updated_at      TIMESTAMPTZ DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_documents_category ON documents(category_id);
CREATE INDEX IF NOT EXISTS idx_documents_status ON documents(status);
CREATE UNIQUE INDEX IF NOT EXISTS uq_documents_checksum ON documents(checksum)
    WHERE checksum IS NOT NULL;

-- ------------------------------------------------------------
-- 4. 产品（型号是主键级别的存在）
-- ------------------------------------------------------------
-- ------------------------------------------------------------
-- 型号采用【两级粒度】——这是修过的一个设计错误，别再回到单级
-- ------------------------------------------------------------
--   series           = 系列，如 C11            → 回答「C11 系列有哪些型号」
--   model_normalized = 完整型号（尺寸+系列），如 85C11  → 参数查询的唯一键
--
-- ❌ 错误做法（早期版本）：把尺寸剥掉，只用 series 当键。
--    后果：55C11 与 85C11 塌缩成同一个产品。
--    但两者参数不同（背光分区数/功耗/尺寸参数都不一样），
--    于是「查 55C11 的分区数」会返回 85C11 的值 —— 而且看起来完全正常。
--
-- ⚠️ 注意：尺寸并不总是型号的一部分。电视/显示器的型号是「尺寸+系列」结构，
--    但冰箱 BCD-182KZ50、洗衣机 G100T9-D、门锁 K7G 的型号本身就是完整的。
--    所以 series 只在「型号里含尺寸」的品类上有意义，其他品类 series 留空。
CREATE TABLE IF NOT EXISTS products (
    id                BIGSERIAL PRIMARY KEY,
    category_id       TEXT NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
    model             TEXT NOT NULL,             -- 文档里的原始写法（保真，用于展示）
    model_normalized  TEXT NOT NULL,             -- 完整型号（尺寸+系列）＝查询键
    series            TEXT,                      -- 系列（扣掉尺寸）；无尺寸概念时留空
    size_hint         TEXT,                      -- 尺寸（如 85）；同上
    brand             TEXT DEFAULT 'TCL',
    status            TEXT NOT NULL DEFAULT 'on_sale',  -- on_sale|discontinued|upcoming
    release_date      DATE,
    extra             JSONB DEFAULT '{}'::jsonb,
    created_at        TIMESTAMPTZ DEFAULT now(),
    updated_at        TIMESTAMPTZ DEFAULT now(),
    -- 同一个品类下，归一化型号必须唯一
    UNIQUE (category_id, model_normalized)
);

CREATE INDEX IF NOT EXISTS idx_products_category ON products(category_id);
CREATE INDEX IF NOT EXISTS idx_products_model_norm ON products(model_normalized);
-- 支持「某系列有哪些型号」这类聚合查询（如「C11 系列都有哪些尺寸」）
CREATE INDEX IF NOT EXISTS idx_products_series ON products(category_id, series)
    WHERE series IS NOT NULL;
-- 支持「型号模糊搜索」（用户可能只记得一半型号）
CREATE INDEX IF NOT EXISTS idx_products_model_trgm ON products
    USING gin (model_normalized gin_trgm_ops);

-- ------------------------------------------------------------
-- 5. 型号别名（同一产品的不同写法）
-- ------------------------------------------------------------
-- 为什么单独一张表：文档里同一型号写法五花八门，
-- 抽取时看到任何写法都要能映射回同一个 product。
CREATE TABLE IF NOT EXISTS product_aliases (
    id              BIGSERIAL PRIMARY KEY,
    product_id      BIGINT NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    alias           TEXT NOT NULL,
    alias_normalized TEXT NOT NULL,
    UNIQUE (product_id, alias_normalized)
);

CREATE INDEX IF NOT EXISTS idx_product_aliases_norm ON product_aliases(alias_normalized);

-- ------------------------------------------------------------
-- 6. 产品参数值（EAV 核心表）
-- ------------------------------------------------------------
-- value_raw  保真（可溯源）
-- value_num  数值归一化（可筛选、可排序、可比较）
-- value_text 文本归一化（可精确匹配）
-- 三列并存不是冗余，是三种用途。
CREATE TABLE IF NOT EXISTS product_parameters (
    id              BIGSERIAL PRIMARY KEY,
    product_id      BIGINT NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    category_id     TEXT NOT NULL,               -- 冗余一份，避免 EAV 查询频繁 join
    parameter_key   TEXT NOT NULL,
    value_raw       TEXT,
    value_num       DOUBLE PRECISION,
    value_text      TEXT,
    -- 溯源字段（内联而不另开表，因为每个值都必须有，且一对一）
    source_doc_id   BIGINT REFERENCES documents(id) ON DELETE SET NULL,
    source_page     INTEGER,
    source_bbox     JSONB,                       -- [x1,y1,x2,y2]
    source_excerpt  TEXT,                        -- 原文片段
    value_source    TEXT DEFAULT 'rule',         -- table|ner|llm|rule|manual
    confidence      REAL DEFAULT 1.0,
    created_at      TIMESTAMPTZ DEFAULT now(),
    UNIQUE (product_id, parameter_key)
);

CREATE INDEX IF NOT EXISTS idx_pp_product ON product_parameters(product_id);
CREATE INDEX IF NOT EXISTS idx_pp_key_value ON product_parameters(parameter_key, value_num);
CREATE INDEX IF NOT EXISTS idx_pp_text ON product_parameters(parameter_key, value_text);

-- ------------------------------------------------------------
-- 7. 文档知识块（供检索；向量存 Milvus，这里只存元数据与原文）
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS chunks (
    id              BIGSERIAL PRIMARY KEY,
    document_id     BIGINT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    seq             INTEGER NOT NULL,            -- 文档内顺序
    section         TEXT,                        -- 所属章节（structure_aware 切块）
    page            INTEGER,
    text            TEXT NOT NULL,
    token_count     INTEGER,
    -- 与 Milvus 里的向量一一对应
    vector_id       BIGINT,
    meta            JSONB DEFAULT '{}'::jsonb,
    UNIQUE (document_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(document_id);

-- ------------------------------------------------------------
-- 8. 故障码
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS fault_codes (
    id              BIGSERIAL PRIMARY KEY,
    category_id     TEXT REFERENCES categories(id) ON DELETE SET NULL,
    code            TEXT NOT NULL,
    meaning         TEXT,
    cause           TEXT,
    solution        JSONB DEFAULT '[]'::jsonb,   -- 有序步骤数组
    applies_to      JSONB DEFAULT '[]'::jsonb,   -- 适用型号
    source_doc_id   BIGINT REFERENCES documents(id) ON DELETE SET NULL,
    source_page     INTEGER,
    UNIQUE (category_id, code)
);

CREATE INDEX IF NOT EXISTS idx_fault_codes_code ON fault_codes(code);

-- ------------------------------------------------------------
-- 9. 售后政策
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS policies (
    id              BIGSERIAL PRIMARY KEY,
    category_id     TEXT REFERENCES categories(id) ON DELETE SET NULL,
    policy_type     TEXT,                        -- warranty|return|repair|...
    title           TEXT,
    content         TEXT,
    effective_from  DATE,
    effective_to    DATE,                        -- 关心「这条政策现在还有效吗」
    source_doc_id   BIGINT REFERENCES documents(id) ON DELETE SET NULL,
    meta            JSONB DEFAULT '{}'::jsonb
);

-- ------------------------------------------------------------
-- 10. 反馈与评测（human-in-the-loop 的落点）
-- ------------------------------------------------------------
-- 用户对答案的反馈 + 人工复核结论，回流成训练数据。
-- 没有这张表，系统就永远是「上线即巅峰」。
CREATE TABLE IF NOT EXISTS feedbacks (
    id              BIGSERIAL PRIMARY KEY,
    query           TEXT NOT NULL,
    answer          TEXT,
    intent          TEXT,
    rating          SMALLINT,                    -- 用户评分
    is_wrong        BOOLEAN DEFAULT FALSE,
    corrected       TEXT,                        -- 人工修正后的正确答案
    reviewer        TEXT,
    created_at      TIMESTAMPTZ DEFAULT now(),
    -- 是否已被吸收进训练集
    used_in_training BOOLEAN DEFAULT FALSE
);

CREATE INDEX IF NOT EXISTS idx_feedbacks_wrong ON feedbacks(is_wrong) WHERE is_wrong;

-- ============================================================
-- 物化视图：把 EAV 转成宽表，补 EAV 的查询性能短板
-- ------------------------------------------------------------
-- 思路：写入走 EAV（灵活），查询走宽表（快）。
-- 每个品类一个视图，因为列不同。
-- 刷新：REFRESH MATERIALIZED VIEW CONCURRENTLY ...（在离线流水线结束时触发）
-- ============================================================

-- 示例：电视参数宽表（其他品类照此模式，由代码按配置生成）
CREATE MATERIALIZED VIEW IF NOT EXISTS mv_tv_params AS
SELECT
    p.model_normalized,
    p.model,
    p.status,
    MAX(CASE WHEN pp.parameter_key = 'screen_size'     THEN pp.value_num  END) AS screen_size,
    MAX(CASE WHEN pp.parameter_key = 'resolution'      THEN pp.value_text END) AS resolution,
    MAX(CASE WHEN pp.parameter_key = 'panel_type'      THEN pp.value_text END) AS panel_type,
    MAX(CASE WHEN pp.parameter_key = 'refresh_rate'    THEN pp.value_num  END) AS refresh_rate,
    MAX(CASE WHEN pp.parameter_key = 'hdmi_version'    THEN pp.value_text END) AS hdmi_version,
    MAX(CASE WHEN pp.parameter_key = 'backlight_zones' THEN pp.value_num  END) AS backlight_zones
FROM products p
LEFT JOIN product_parameters pp ON pp.product_id = p.id
WHERE p.category_id = 'tv'
GROUP BY p.model_normalized, p.model, p.status;

CREATE UNIQUE INDEX IF NOT EXISTS uq_mv_tv_params ON mv_tv_params(model_normalized);

-- ============================================================
-- 表与字段注释 · 写入数据库元数据
-- ------------------------------------------------------------
-- 上面的 -- 注释只存在于本文件；COMMENT ON 才会写进 PostgreSQL
-- 系统目录，psql \d+、BI 工具和后续接手的人都能直接看到。
-- 全部语句幂等：重复执行只是覆盖为同样的文字。
-- ============================================================

-- 1. categories 品类字典
COMMENT ON TABLE categories IS '品类字典：config/categories/*.yaml 为源，本表为同步副本';
COMMENT ON COLUMN categories.id IS '品类主键，英文短名，如 tv / air_conditioner';
COMMENT ON COLUMN categories.name IS '品类英文名，与配置文件和代码保持一致';
COMMENT ON COLUMN categories.display_name IS '品类中文名，页面与导购回复展示用';
COMMENT ON COLUMN categories.compare_group IS '对比分组：同组品类可复用参数对比逻辑；NULL 表示不参与';
COMMENT ON COLUMN categories.sort_order IS '导航排序值，越小越靠前';
COMMENT ON COLUMN categories.synced_at IS '最近一次从 YAML 同步的时间';

-- 2. parameters 参数维度字典
COMMENT ON TABLE parameters IS '参数维度字典：每个品类有哪些参数、类型与取值域，随 YAML 同步';
COMMENT ON COLUMN parameters.id IS '自增主键';
COMMENT ON COLUMN parameters.category_id IS '所属品类，外键指向 categories.id';
COMMENT ON COLUMN parameters.key IS '参数稳定标识，品类内唯一，如 screen_size';
COMMENT ON COLUMN parameters.name IS '参数中文展示名，如「屏幕尺寸」';
COMMENT ON COLUMN parameters.value_type IS '值类型：number / integer / enum / boolean / text';
COMMENT ON COLUMN parameters.unit IS '原始单位，如 英寸 / W / L';
COMMENT ON COLUMN parameters.normalized_unit IS '归一化后的单位，用于跨来源比较';
COMMENT ON COLUMN parameters.aliases IS '别名数组（JSONB），检索与抽取时反查用，如 ["尺寸","寸"]';
COMMENT ON COLUMN parameters.allowed_values IS '枚举类参数的合法取值（JSONB 数组）';
COMMENT ON COLUMN parameters.is_required IS '是否必备参数：缺失时商品页标注「暂未收录」';
COMMENT ON COLUMN parameters.comparable IS '是否参与型号对比；FALSE 表示仅供展示';

-- 3. documents 原始文档
COMMENT ON TABLE documents IS '原始文档登记表：每份说明书 / 政策 / 网页一行，是抽取与索引的入口';
COMMENT ON COLUMN documents.id IS '自增主键';
COMMENT ON COLUMN documents.category_id IS '所属品类，可为空（通用文档）';
COMMENT ON COLUMN documents.doc_type IS '文档类型：manual / policy / faq / other';
COMMENT ON COLUMN documents.title IS '文档标题，展示与出处引用用';
COMMENT ON COLUMN documents.source_path IS '本地文件路径（原始 PDF / HTML）';
COMMENT ON COLUMN documents.source_url IS '原始在线地址，前端「打开原文」优先使用';
COMMENT ON COLUMN documents.published_at IS '文档发布日期，可空';
COMMENT ON COLUMN documents.checksum IS '内容校验和：未变化则跳过抽取流水线；唯一索引防止重复入库';
COMMENT ON COLUMN documents.status IS '处理状态：raw / parsed / extracted / indexed / failed';
COMMENT ON COLUMN documents.meta IS '扩展元信息（JSONB），如页数、抓取来源';
COMMENT ON COLUMN documents.created_at IS '入库时间';
COMMENT ON COLUMN documents.updated_at IS '最近更新时间';

-- 4. products 产品
COMMENT ON TABLE products IS '产品（型号）：知识库的核心实体，一个可查询的完整型号一行';
COMMENT ON COLUMN products.id IS '自增主键，商城表通过 product_id 引用';
COMMENT ON COLUMN products.category_id IS '所属品类，外键指向 categories.id';
COMMENT ON COLUMN products.model IS '文档中的原始型号写法，保真展示用，如 85C11';
COMMENT ON COLUMN products.model_normalized IS '归一化完整型号（尺寸+系列），参数查询的唯一键';
COMMENT ON COLUMN products.series IS '系列名（已扣掉尺寸），如 C11；无尺寸概念的品类为 NULL';
COMMENT ON COLUMN products.size_hint IS '型号中的尺寸片段，如 85；无尺寸概念时为空';
COMMENT ON COLUMN products.brand IS '品牌，默认 TCL';
COMMENT ON COLUMN products.status IS '销售状态：on_sale / discontinued / upcoming';
COMMENT ON COLUMN products.release_date IS '上市日期，可空';
COMMENT ON COLUMN products.extra IS '扩展属性（JSONB），放不适合建列的补充信息';
COMMENT ON COLUMN products.created_at IS '入库时间';
COMMENT ON COLUMN products.updated_at IS '最近更新时间';

-- 5. product_aliases 型号别名
COMMENT ON TABLE product_aliases IS '型号别名表：把文档里的各种写法映射回同一个产品';
COMMENT ON COLUMN product_aliases.id IS '自增主键';
COMMENT ON COLUMN product_aliases.product_id IS '所属产品，外键指向 products.id';
COMMENT ON COLUMN product_aliases.alias IS '别名原始写法，如 "85C11 电视"';
COMMENT ON COLUMN product_aliases.alias_normalized IS '别名归一化结果，用于大小写/符号无关的匹配';

-- 6. product_parameters 产品参数值（EAV）
COMMENT ON TABLE product_parameters IS '产品参数值（EAV 核心表）：一行一个产品的一个参数，带字段级溯源';
COMMENT ON COLUMN product_parameters.id IS '自增主键';
COMMENT ON COLUMN product_parameters.product_id IS '所属产品，外键指向 products.id';
COMMENT ON COLUMN product_parameters.category_id IS '冗余的品类 id，避免 EAV 查询频繁 join products';
COMMENT ON COLUMN product_parameters.parameter_key IS '参数标识，与 parameters.key 对应';
COMMENT ON COLUMN product_parameters.value_raw IS '原文取值，保真展示与溯源用，如 "85英寸"';
COMMENT ON COLUMN product_parameters.value_num IS '数值归一化结果，用于筛选、排序、比较';
COMMENT ON COLUMN product_parameters.value_text IS '文本归一化结果，用于精确匹配枚举/文本参数';
COMMENT ON COLUMN product_parameters.source_doc_id IS '出处文档，外键指向 documents.id';
COMMENT ON COLUMN product_parameters.source_page IS '出处页码，前端展示「第 N 页」';
COMMENT ON COLUMN product_parameters.source_bbox IS '原文坐标 [x1,y1,x2,y2]，用于回定位到 PDF 区域';
COMMENT ON COLUMN product_parameters.source_excerpt IS '原文片段，供核对与展示';
COMMENT ON COLUMN product_parameters.value_source IS '取值方式：table / ner / llm / rule / manual';
COMMENT ON COLUMN product_parameters.confidence IS '抽取置信度，0–1；人工录入固定 1.0';
COMMENT ON COLUMN product_parameters.created_at IS '写入时间';

-- 7. chunks 文档知识块
COMMENT ON TABLE chunks IS '文档知识块：检索的最小单位，原文与页码在这里，向量存 Milvus';
COMMENT ON COLUMN chunks.id IS '自增主键';
COMMENT ON COLUMN chunks.document_id IS '所属文档，外键指向 documents.id';
COMMENT ON COLUMN chunks.seq IS '文档内顺序号，同一文档内唯一';
COMMENT ON COLUMN chunks.section IS '所属章节标题（结构感知切块的结果）';
COMMENT ON COLUMN chunks.page IS '起始页码，用于出处展示';
COMMENT ON COLUMN chunks.text IS '知识块原文';
COMMENT ON COLUMN chunks.token_count IS 'token 数，用于控制上下文长度';
COMMENT ON COLUMN chunks.vector_id IS '对应 Milvus 中的向量主键';
COMMENT ON COLUMN chunks.meta IS '扩展元信息（JSONB），如切块策略、标题层级';

-- 8. fault_codes 故障码
COMMENT ON TABLE fault_codes IS '故障码表：错误代码的含义、原因与处理步骤';
COMMENT ON COLUMN fault_codes.id IS '自增主键';
COMMENT ON COLUMN fault_codes.category_id IS '适用品类，外键指向 categories.id，可为空';
COMMENT ON COLUMN fault_codes.code IS '故障代码，如 E1，与品类组合唯一';
COMMENT ON COLUMN fault_codes.meaning IS '代码含义的简明说明';
COMMENT ON COLUMN fault_codes.cause IS '可能原因';
COMMENT ON COLUMN fault_codes.solution IS '处理步骤（JSONB 有序数组）';
COMMENT ON COLUMN fault_codes.applies_to IS '适用的具体型号列表（JSONB 数组）';
COMMENT ON COLUMN fault_codes.source_doc_id IS '出处文档，外键指向 documents.id';
COMMENT ON COLUMN fault_codes.source_page IS '出处页码';

-- 9. policies 售后政策
COMMENT ON TABLE policies IS '售后政策：保修 / 退换 / 维修等条款，按生效时间管理';
COMMENT ON COLUMN policies.id IS '自增主键';
COMMENT ON COLUMN policies.category_id IS '适用品类，NULL 表示通用政策';
COMMENT ON COLUMN policies.policy_type IS '政策类型：warranty / return / repair / other';
COMMENT ON COLUMN policies.title IS '政策标题';
COMMENT ON COLUMN policies.content IS '政策正文';
COMMENT ON COLUMN policies.effective_from IS '生效开始日期';
COMMENT ON COLUMN policies.effective_to IS '生效结束日期，NULL 表示长期有效';
COMMENT ON COLUMN policies.source_doc_id IS '出处文档，外键指向 documents.id';
COMMENT ON COLUMN policies.meta IS '扩展元信息（JSONB）';

-- 10. feedbacks 反馈与评测
COMMENT ON TABLE feedbacks IS '反馈与评测：用户评分 + 人工复核结论，用于回流改进';
COMMENT ON COLUMN feedbacks.id IS '自增主键';
COMMENT ON COLUMN feedbacks.query IS '用户原始问题';
COMMENT ON COLUMN feedbacks.answer IS '系统当时的回答';
COMMENT ON COLUMN feedbacks.intent IS '识别出的意图标签';
COMMENT ON COLUMN feedbacks.rating IS '用户评分（1–5，可空）';
COMMENT ON COLUMN feedbacks.is_wrong IS '是否被判定为错误答案';
COMMENT ON COLUMN feedbacks.corrected IS '人工修正后的正确答案';
COMMENT ON COLUMN feedbacks.reviewer IS '复核人标识';
COMMENT ON COLUMN feedbacks.created_at IS '反馈时间';
COMMENT ON COLUMN feedbacks.used_in_training IS '是否已被吸收进评测/训练集';

-- 11. mv_tv_params 电视参数宽表
COMMENT ON MATERIALIZED VIEW mv_tv_params IS '电视参数宽表：由 EAV 透视而来，查询快；流水线结束后刷新';
COMMENT ON COLUMN mv_tv_params.model_normalized IS '归一化完整型号，唯一键';
COMMENT ON COLUMN mv_tv_params.model IS '原始型号写法';
COMMENT ON COLUMN mv_tv_params.status IS '销售状态';
COMMENT ON COLUMN mv_tv_params.screen_size IS '屏幕尺寸（英寸）';
COMMENT ON COLUMN mv_tv_params.resolution IS '分辨率，如 4K';
COMMENT ON COLUMN mv_tv_params.panel_type IS '面板类型，如 QD-Mini LED';
COMMENT ON COLUMN mv_tv_params.refresh_rate IS '刷新率（Hz）';
COMMENT ON COLUMN mv_tv_params.hdmi_version IS 'HDMI 版本';
COMMENT ON COLUMN mv_tv_params.backlight_zones IS '背光分区数';
