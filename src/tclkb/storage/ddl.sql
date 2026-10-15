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
