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
    -- P5：下单即预留，支付时才把预留转成实扣；可用库存 = quantity - reserved。
    reserved    INTEGER NOT NULL DEFAULT 0 CHECK (reserved >= 0),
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
                 CHECK (status IN ('created','paid','shipped','completed','cancelled','expired')),
    total_amount NUMERIC(10,2) NOT NULL CHECK (total_amount >= 0),
    address      JSONB NOT NULL DEFAULT '{}'::jsonb,
    is_mock      BOOLEAN NOT NULL DEFAULT TRUE,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    paid_at      TIMESTAMPTZ,
    -- P5：created 订单的超时时间；过期由惰性清理改成 expired 并释放预留。
    expire_at    TIMESTAMPTZ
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

-- ============================================================
-- 表与字段注释 · 写入数据库元数据
-- ------------------------------------------------------------
-- 上面的 -- 注释只存在于本文件；COMMENT ON 才会落进 PostgreSQL
-- 系统目录，psql \d+ / BI 工具 / 后续接手的人都看得到。
-- 全部语句幂等；商业数据均为 mock，is_mock 字段原样透出给前端。
-- ============================================================

-- 1. shop_sku 可售商品
COMMENT ON TABLE shop_sku IS 'SKU 表：products 的可售投影，承载价格与上下架状态（演示数据）';
COMMENT ON COLUMN shop_sku.id IS '自增主键，库存/购物车/订单通过 sku_id 引用';
COMMENT ON COLUMN shop_sku.product_id IS '对应的知识库产品，外键指向 products.id，一对一';
COMMENT ON COLUMN shop_sku.category_id IS '品类 id，冗余存储便于按品类筛选';
COMMENT ON COLUMN shop_sku.sku_code IS '展示用商品编码，非真实 ERP 编码';
COMMENT ON COLUMN shop_sku.title IS '商品标题，由型号与品类展示名组成';
COMMENT ON COLUMN shop_sku.list_price IS '划线价 / 原价（元，演示）';
COMMENT ON COLUMN shop_sku.sale_price IS '实际售价（元，演示），必须不高于 list_price';
COMMENT ON COLUMN shop_sku.currency IS '币种，默认 CNY';
COMMENT ON COLUMN shop_sku.price_source IS '价格来源：mined=官网页面挖取 / mock=种子生成';
COMMENT ON COLUMN shop_sku.is_mock IS '是否模拟数据；前端据此展示「演示价」标识';
COMMENT ON COLUMN shop_sku.status IS '销售状态：on_sale 在售 / off_shelf 下架';
COMMENT ON COLUMN shop_sku.image_url IS '商品图路径（/api/shop/media/...）；缺失时前端用占位图';
COMMENT ON COLUMN shop_sku.meta IS '扩展信息（JSONB）';
COMMENT ON COLUMN shop_sku.created_at IS '创建时间';
COMMENT ON COLUMN shop_sku.updated_at IS '最近更新时间';

-- 2. shop_inventory 库存
COMMENT ON TABLE shop_inventory IS '库存表：按 SKU + 区域记录可售数量（演示数据）';
COMMENT ON COLUMN shop_inventory.id IS '自增主键';
COMMENT ON COLUMN shop_inventory.sku_id IS '所属 SKU，外键指向 shop_sku.id';
COMMENT ON COLUMN shop_inventory.region IS '仓库/区域名称，默认「全国」';
COMMENT ON COLUMN shop_inventory.quantity IS '该区域实际库存数量，不能为负';
COMMENT ON COLUMN shop_inventory.reserved IS '已下单未支付的预留数量；可用库存 = quantity - reserved';
COMMENT ON COLUMN shop_inventory.is_mock IS '是否模拟数据';
COMMENT ON COLUMN shop_inventory.updated_at IS '库存最近更新时间';

-- 3. shop_promotion 促销
COMMENT ON TABLE shop_promotion IS '促销表：直降 / 满减 / 优惠券，按有效时间窗生效（演示数据）';
COMMENT ON COLUMN shop_promotion.id IS '自增主键';
COMMENT ON COLUMN shop_promotion.code IS '促销编码，唯一';
COMMENT ON COLUMN shop_promotion.title IS '促销文案，如「年货节直降 300 元」';
COMMENT ON COLUMN shop_promotion.kind IS '促销类型：discount 直降 / threshold 满减 / coupon 优惠券';
COMMENT ON COLUMN shop_promotion.category_id IS '品类级促销的品类；与 sku_id 至少有一个非空';
COMMENT ON COLUMN shop_promotion.sku_id IS '单品促销的 SKU；NULL 表示品类级';
COMMENT ON COLUMN shop_promotion.threshold IS '满减/券的使用门槛金额（元），直降可为空';
COMMENT ON COLUMN shop_promotion.amount IS '优惠金额（元）';
COMMENT ON COLUMN shop_promotion.starts_at IS '生效开始时间';
COMMENT ON COLUMN shop_promotion.ends_at IS '生效结束时间，必须晚于 starts_at';
COMMENT ON COLUMN shop_promotion.is_mock IS '是否模拟数据';
COMMENT ON COLUMN shop_promotion.meta IS '扩展信息（JSONB），如适用渠道';

-- 4. shop_cart / shop_cart_item 购物车
COMMENT ON TABLE shop_cart IS '购物车：匿名令牌 + mock 用户，一个令牌一辆车';
COMMENT ON COLUMN shop_cart.id IS '自增主键';
COMMENT ON COLUMN shop_cart.token IS '前端匿名购物车令牌，全局唯一';
COMMENT ON COLUMN shop_cart.user_id IS 'mock 登录用户标识';
COMMENT ON COLUMN shop_cart.created_at IS '创建时间';
COMMENT ON COLUMN shop_cart.updated_at IS '最近更新时间';

COMMENT ON TABLE shop_cart_item IS '购物车条目：车与 SKU 的组合，同车同 SKU 只允许一行';
COMMENT ON COLUMN shop_cart_item.id IS '自增主键';
COMMENT ON COLUMN shop_cart_item.cart_id IS '所属购物车，外键指向 shop_cart.id';
COMMENT ON COLUMN shop_cart_item.sku_id IS '商品 SKU，外键指向 shop_sku.id';
COMMENT ON COLUMN shop_cart_item.quantity IS '购买数量，必须大于 0';
COMMENT ON COLUMN shop_cart_item.added_at IS '加入时间';

-- 5. shop_order / shop_order_item 订单
COMMENT ON TABLE shop_order IS '订单主表：金额与地址为下单时快照（演示数据，未接支付）';
COMMENT ON COLUMN shop_order.id IS '自增主键';
COMMENT ON COLUMN shop_order.order_no IS '对外订单号，唯一';
COMMENT ON COLUMN shop_order.user_id IS '下单用户标识（mock）';
COMMENT ON COLUMN shop_order.status IS '订单状态：created / paid / shipped / completed / cancelled / expired';
COMMENT ON COLUMN shop_order.expire_at IS 'created 订单的超时时间；超时后变为 expired 并释放预留库存';
COMMENT ON COLUMN shop_order.total_amount IS '订单总金额（元）';
COMMENT ON COLUMN shop_order.address IS '收货地址快照（JSONB）';
COMMENT ON COLUMN shop_order.is_mock IS '是否模拟数据';
COMMENT ON COLUMN shop_order.created_at IS '下单时间';
COMMENT ON COLUMN shop_order.paid_at IS '支付时间，未支付为 NULL';

COMMENT ON TABLE shop_order_item IS '订单明细：下单时的商品快照，改价/下架不影响历史订单';
COMMENT ON COLUMN shop_order_item.id IS '自增主键';
COMMENT ON COLUMN shop_order_item.order_id IS '所属订单，外键指向 shop_order.id';
COMMENT ON COLUMN shop_order_item.sku_id IS '商品 SKU；SKU 删除后置空，保留快照字段';
COMMENT ON COLUMN shop_order_item.title IS '下单时的商品标题快照';
COMMENT ON COLUMN shop_order_item.unit_price IS '下单时的单价（元）快照';
COMMENT ON COLUMN shop_order_item.quantity IS '购买数量';

-- 6. shop_store / shop_lead 门店与留资
COMMENT ON TABLE shop_store IS '线下门店：城市/区县/地址与联系电话（全部为 mock 数据）';
COMMENT ON COLUMN shop_store.id IS '自增主键';
COMMENT ON COLUMN shop_store.name IS '门店名称';
COMMENT ON COLUMN shop_store.city IS '所在城市';
COMMENT ON COLUMN shop_store.district IS '所在区县';
COMMENT ON COLUMN shop_store.address IS '门店地址（mock，不指向真实门牌）';
COMMENT ON COLUMN shop_store.phone IS '联系电话（mock 号码）';
COMMENT ON COLUMN shop_store.lat IS '纬度，用于地图展示';
COMMENT ON COLUMN shop_store.lng IS '经度，用于地图展示';
COMMENT ON COLUMN shop_store.categories IS '门店经营的品类 id 数组（JSONB）';
COMMENT ON COLUMN shop_store.is_mock IS '是否模拟数据';
COMMENT ON COLUMN shop_store.meta IS '扩展信息（JSONB），如营业时间';

COMMENT ON TABLE shop_lead IS '留资线索：用户预约到店/咨询的记录（mock PII，仅演示）';
COMMENT ON COLUMN shop_lead.id IS '自增主键';
COMMENT ON COLUMN shop_lead.name IS '联系人姓名（mock）';
COMMENT ON COLUMN shop_lead.phone IS '联系电话（mock）';
COMMENT ON COLUMN shop_lead.city IS '意向城市';
COMMENT ON COLUMN shop_lead.sku_id IS '意向商品 SKU，可为空';
COMMENT ON COLUMN shop_lead.note IS '备注';
COMMENT ON COLUMN shop_lead.status IS '跟进状态：new / contacted / closed';
COMMENT ON COLUMN shop_lead.is_mock IS '是否模拟数据';
COMMENT ON COLUMN shop_lead.created_at IS '创建时间';

-- 7. crm_profile / crm_device mock CRM
COMMENT ON TABLE crm_profile IS 'CRM 用户档案：售后场景使用（mock PII）';
COMMENT ON COLUMN crm_profile.id IS '自增主键';
COMMENT ON COLUMN crm_profile.user_id IS '用户标识，唯一';
COMMENT ON COLUMN crm_profile.name IS '姓名（mock）';
COMMENT ON COLUMN crm_profile.phone IS '电话（mock）';
COMMENT ON COLUMN crm_profile.address IS '地址（JSONB，mock）';
COMMENT ON COLUMN crm_profile.is_mock IS '是否模拟数据';
COMMENT ON COLUMN crm_profile.created_at IS '创建时间';

COMMENT ON TABLE crm_device IS 'CRM 已购设备：用户名下的具体机器，用于保修与报修';
COMMENT ON COLUMN crm_device.id IS '自增主键';
COMMENT ON COLUMN crm_device.profile_id IS '所属用户档案，外键指向 crm_profile.id';
COMMENT ON COLUMN crm_device.product_id IS '对应知识库产品，可为空（型号未入库时）';
COMMENT ON COLUMN crm_device.model IS '设备型号';
COMMENT ON COLUMN crm_device.serial_no IS '设备序列号（mock）';
COMMENT ON COLUMN crm_device.purchased_at IS '购买日期';
COMMENT ON COLUMN crm_device.warranty_end IS '保修截止日期';
COMMENT ON COLUMN crm_device.is_mock IS '是否模拟数据';

-- 8. svc_order 维修服务单
COMMENT ON TABLE svc_order IS '维修服务单：售后报修流程的主表（演示数据）';
COMMENT ON COLUMN svc_order.id IS '自增主键';
COMMENT ON COLUMN svc_order.order_no IS '服务单号，唯一';
COMMENT ON COLUMN svc_order.profile_id IS '报修用户档案，可为空';
COMMENT ON COLUMN svc_order.device_id IS '报修设备，可为空';
COMMENT ON COLUMN svc_order.category_id IS '品类，便于按品类派单';
COMMENT ON COLUMN svc_order.model IS '用户描述的型号（冗余，便于展示）';
COMMENT ON COLUMN svc_order.symptom IS '故障描述';
COMMENT ON COLUMN svc_order.status IS '服务单状态：new / assigned / done / cancelled';
COMMENT ON COLUMN svc_order.address IS '上门地址（JSONB）';
COMMENT ON COLUMN svc_order.is_mock IS '是否模拟数据';
COMMENT ON COLUMN svc_order.created_at IS '创建时间';
COMMENT ON COLUMN svc_order.updated_at IS '最近更新时间';

-- 9. conv_session / conv_message 多轮会话
COMMENT ON TABLE conv_session IS '多轮会话：导购 / 售后 / 问答 Agent 的会话状态';
COMMENT ON COLUMN conv_session.id IS '会话 id（UUID 字符串）';
COMMENT ON COLUMN conv_session.user_id IS '用户标识';
COMMENT ON COLUMN conv_session.agent IS 'Agent 类型：shopping / aftersales / qa';
COMMENT ON COLUMN conv_session.state IS '状态机数据（JSONB）：约束、已问轮数、候选等';
COMMENT ON COLUMN conv_session.created_at IS '创建时间';
COMMENT ON COLUMN conv_session.updated_at IS '最近更新时间';

COMMENT ON TABLE conv_message IS '会话消息：按时间顺序保存用户/助手/工具消息';
COMMENT ON COLUMN conv_message.id IS '自增主键，同时也是会话内顺序';
COMMENT ON COLUMN conv_message.session_id IS '所属会话，外键指向 conv_session.id';
COMMENT ON COLUMN conv_message.role IS '消息角色：user / assistant / tool / system';
COMMENT ON COLUMN conv_message.content IS '消息正文';
COMMENT ON COLUMN conv_message.payload IS '结构化负载（JSONB）：工具调用参数/结果、卡片数据';
COMMENT ON COLUMN conv_message.created_at IS '消息时间';
