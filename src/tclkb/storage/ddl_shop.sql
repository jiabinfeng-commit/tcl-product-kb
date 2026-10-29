-- ============================================================
-- 电商域 DDL · TCL 产品知识平台
-- ------------------------------------------------------------
-- 设计约束（见 docs/16 电商导购改造计划书）：
--   ① 只新建表，不改动原有 10 张知识库表；
--   ② 所有 mock 商业数据必须带 is_mock 标记，前端据此展示「演示数据」；
--   ③ 外键指向现有 products / categories，商品知识仍是唯一真相源；
--   ④ 全部语句幂等（CREATE ... IF NOT EXISTS），可重复执行。
--
-- 分期：P1 建表并播种 shop_sku / shop_inventory / shop_promotion /
--       shop_store；crm / svc / conv 表先建结构，数据在其对应 Phase 播种。
-- ============================================================

-- ------------------------------------------------------------
-- 1. SKU：现有 products 的「可售商品」投影
-- ------------------------------------------------------------
-- 为什么单独一张表而不是给 products 加价格列：
--   价格/上下架是商业属性，会随促销和渠道变化；
--   products 是知识实体（型号+参数），两者生命周期不同。
-- 本期一个产品对应一个 SKU；将来同型号多颜色/套装再放开 UNIQUE。
CREATE TABLE IF NOT EXISTS shop_sku (
    id              BIGSERIAL PRIMARY KEY,
    product_id      BIGINT NOT NULL UNIQUE REFERENCES products(id) ON DELETE CASCADE,
    category_id     TEXT NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
    sku_code        TEXT NOT NULL UNIQUE,        -- 展示用商品编码，非真实 ERP 编码
    title           TEXT NOT NULL,               -- 商品标题（真实型号 + 品类展示名）
    list_price      NUMERIC(10,2) NOT NULL CHECK (list_price >= 0),
    sale_price      NUMERIC(10,2) NOT NULL CHECK (sale_price >= 0),
    currency        TEXT NOT NULL DEFAULT 'CNY',
    -- mined = 从已抓取官网产品页挖到的真实价格；mock = 种子生成
    price_source    TEXT NOT NULL DEFAULT 'mock' CHECK (price_source IN ('mined','mock')),
    is_mock         BOOLEAN NOT NULL DEFAULT TRUE,
    status          TEXT NOT NULL DEFAULT 'on_sale' CHECK (status IN ('on_sale','off_shelf')),
    image_url       TEXT,                        -- 缺失时前端用占位图，不伪造
    meta            JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (sale_price <= list_price)
);

CREATE INDEX IF NOT EXISTS idx_shop_sku_category ON shop_sku(category_id, status);
CREATE INDEX IF NOT EXISTS idx_shop_sku_price ON shop_sku(sale_price);

-- ------------------------------------------------------------
-- 2. 库存（按 SKU + 区域）
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS shop_inventory (
    id          BIGSERIAL PRIMARY KEY,
    sku_id      BIGINT NOT NULL REFERENCES shop_sku(id) ON DELETE CASCADE,
    region      TEXT NOT NULL DEFAULT '全国',
    quantity    INTEGER NOT NULL CHECK (quantity >= 0),
    is_mock     BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (sku_id, region)
);

CREATE INDEX IF NOT EXISTS idx_shop_inventory_sku ON shop_inventory(sku_id);

-- ------------------------------------------------------------
-- 3. 促销
-- ------------------------------------------------------------
-- 品类级促销 sku_id 为空；单品促销 sku_id 有值。
CREATE TABLE IF NOT EXISTS shop_promotion (
    id          BIGSERIAL PRIMARY KEY,
    code        TEXT NOT NULL UNIQUE,
    title       TEXT NOT NULL,
    kind        TEXT NOT NULL CHECK (kind IN ('discount','threshold','coupon')),
    category_id TEXT REFERENCES categories(id) ON DELETE CASCADE,
    sku_id      BIGINT REFERENCES shop_sku(id) ON DELETE CASCADE,
    threshold   NUMERIC(10,2),                   -- 满减门槛 / 券门槛
    amount      NUMERIC(10,2) NOT NULL CHECK (amount >= 0),
    starts_at   TIMESTAMPTZ NOT NULL,
    ends_at     TIMESTAMPTZ NOT NULL,
    is_mock     BOOLEAN NOT NULL DEFAULT TRUE,
    meta        JSONB NOT NULL DEFAULT '{}'::jsonb,
    CHECK (ends_at > starts_at),
    CHECK (category_id IS NOT NULL OR sku_id IS NOT NULL)
);

CREATE INDEX IF NOT EXISTS idx_shop_promotion_category ON shop_promotion(category_id, starts_at, ends_at);
CREATE INDEX IF NOT EXISTS idx_shop_promotion_sku ON shop_promotion(sku_id);

-- ------------------------------------------------------------
-- 4. 购物车
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS shop_cart (
    id          BIGSERIAL PRIMARY KEY,
    token       TEXT NOT NULL UNIQUE,            -- 前端匿名购物车令牌
    user_id     TEXT NOT NULL,                   -- mock 登录身份
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS shop_cart_item (
    id          BIGSERIAL PRIMARY KEY,
    cart_id     BIGINT NOT NULL REFERENCES shop_cart(id) ON DELETE CASCADE,
    sku_id      BIGINT NOT NULL REFERENCES shop_sku(id) ON DELETE CASCADE,
    quantity    INTEGER NOT NULL CHECK (quantity > 0),
    added_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (cart_id, sku_id)
);

-- ------------------------------------------------------------
-- 5. 订单
-- ------------------------------------------------------------
-- 金额与标题都是下单时快照：后续改价/下架不能改变历史订单。
CREATE TABLE IF NOT EXISTS shop_order (
    id           BIGSERIAL PRIMARY KEY,
    order_no     TEXT NOT NULL UNIQUE,
    user_id      TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'created'
                 CHECK (status IN ('created','paid','shipped','completed','cancelled')),
    total_amount NUMERIC(10,2) NOT NULL CHECK (total_amount >= 0),
    address      JSONB NOT NULL DEFAULT '{}'::jsonb,
    is_mock      BOOLEAN NOT NULL DEFAULT TRUE,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    paid_at      TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_shop_order_user ON shop_order(user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS shop_order_item (
    id          BIGSERIAL PRIMARY KEY,
    order_id    BIGINT NOT NULL REFERENCES shop_order(id) ON DELETE CASCADE,
    sku_id      BIGINT REFERENCES shop_sku(id) ON DELETE SET NULL,
    title       TEXT NOT NULL,
    unit_price  NUMERIC(10,2) NOT NULL CHECK (unit_price >= 0),
    quantity    INTEGER NOT NULL CHECK (quantity > 0),
    UNIQUE (order_id, sku_id)
);

-- ------------------------------------------------------------
-- 6. 线下门店与留资
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS shop_store (
    id          BIGSERIAL PRIMARY KEY,
    name        TEXT NOT NULL,
    city        TEXT NOT NULL,
    district    TEXT NOT NULL,
    address     TEXT NOT NULL,                   -- mock 地址，不指向真实门牌
    phone       TEXT NOT NULL,                   -- mock 号码
    lat         DOUBLE PRECISION,
    lng         DOUBLE PRECISION,
    categories  JSONB NOT NULL DEFAULT '[]'::jsonb,
    is_mock     BOOLEAN NOT NULL DEFAULT TRUE,
    meta        JSONB NOT NULL DEFAULT '{}'::jsonb,
    UNIQUE (name, city)
);

CREATE INDEX IF NOT EXISTS idx_shop_store_city ON shop_store(city);

CREATE TABLE IF NOT EXISTS shop_lead (
    id          BIGSERIAL PRIMARY KEY,
    name        TEXT NOT NULL,
    phone       TEXT NOT NULL,                   -- mock PII，仅演示
    city        TEXT NOT NULL,
    sku_id      BIGINT REFERENCES shop_sku(id) ON DELETE SET NULL,
    note        TEXT,
    status      TEXT NOT NULL DEFAULT 'new' CHECK (status IN ('new','contacted','closed')),
    is_mock     BOOLEAN NOT NULL DEFAULT TRUE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_shop_lead_status ON shop_lead(status, created_at DESC);

-- ------------------------------------------------------------
-- 7. mock CRM：用户档案与已购设备（P6 售后使用）
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS crm_profile (
    id          BIGSERIAL PRIMARY KEY,
    user_id     TEXT NOT NULL UNIQUE,
    name        TEXT NOT NULL,
    phone       TEXT NOT NULL,                   -- mock PII
    address     JSONB NOT NULL DEFAULT '{}'::jsonb,
    is_mock     BOOLEAN NOT NULL DEFAULT TRUE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS crm_device (
    id            BIGSERIAL PRIMARY KEY,
    profile_id    BIGINT NOT NULL REFERENCES crm_profile(id) ON DELETE CASCADE,
    product_id    BIGINT REFERENCES products(id) ON DELETE SET NULL,
    model         TEXT NOT NULL,
    serial_no     TEXT NOT NULL,                 -- mock 序列号
    purchased_at  DATE,
    warranty_end  DATE,
    is_mock       BOOLEAN NOT NULL DEFAULT TRUE
);

CREATE INDEX IF NOT EXISTS idx_crm_device_profile ON crm_device(profile_id);

-- ------------------------------------------------------------
-- 8. 维修服务单（P6）
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS svc_order (
    id          BIGSERIAL PRIMARY KEY,
    order_no    TEXT NOT NULL UNIQUE,
    profile_id  BIGINT REFERENCES crm_profile(id) ON DELETE SET NULL,
    device_id   BIGINT REFERENCES crm_device(id) ON DELETE SET NULL,
    category_id TEXT REFERENCES categories(id) ON DELETE SET NULL,
    model       TEXT,
    symptom     TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'new'
                CHECK (status IN ('new','assigned','done','cancelled')),
    address     JSONB NOT NULL DEFAULT '{}'::jsonb,
    is_mock     BOOLEAN NOT NULL DEFAULT TRUE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_svc_order_status ON svc_order(status, created_at DESC);

-- ------------------------------------------------------------
-- 9. 多轮会话（P3 导购 / P6 售后）
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS conv_session (
    id          TEXT PRIMARY KEY,                -- UUID 字符串
    user_id     TEXT NOT NULL,
    agent       TEXT NOT NULL DEFAULT 'shopping'
                CHECK (agent IN ('shopping','aftersales','qa')),
    state       JSONB NOT NULL DEFAULT '{}'::jsonb,  -- 约束/已问轮数/候选等状态机数据
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_conv_session_user ON conv_session(user_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS conv_message (
    id          BIGSERIAL PRIMARY KEY,
    session_id  TEXT NOT NULL REFERENCES conv_session(id) ON DELETE CASCADE,
    role        TEXT NOT NULL CHECK (role IN ('user','assistant','tool','system')),
    content     TEXT NOT NULL,
    payload     JSONB NOT NULL DEFAULT '{}'::jsonb,  -- 工具调用/结构化卡片
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_conv_message_session ON conv_message(session_id, id);
