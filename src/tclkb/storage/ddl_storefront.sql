-- ============================================================
-- 商城增强层 DDL · 虚构品牌「星澜 XINGLAN」
-- ------------------------------------------------------------
-- 目标：把 P1–P8 的演示型商城补成可完整走通的电商站点：
--   账户 / 收货地址 / 收藏 / 优惠券 / 评价 / 物流 / 退款。
--
-- 设计约束：
--   ① 只新增表、只加列，不改动原有知识库表与已有列的类型；
--   ② 全部语句幂等，可重复执行（CREATE IF NOT EXISTS / ADD COLUMN IF NOT EXISTS）；
--   ③ 商品参数与出处仍以 products / product_parameters 为唯一真相源，
--      本文件只承载「展示层」与「交易层」数据；
--   ④ 不写入任何真实品牌、真实价格或真实个人信息。
-- ============================================================

-- ------------------------------------------------------------
-- 1. 商品展示内容：标题、卖点、评分、销量、图片
-- ------------------------------------------------------------
-- 为什么不直接改 shop_sku.title：
--   shop_sku 是交易投影（价格/上下架），展示文案会随运营频繁变化；
--   两者分开后，改文案不会触碰价格，也便于按语言/渠道做多版本。
CREATE TABLE IF NOT EXISTS shop_product_content (
    product_id      BIGINT PRIMARY KEY REFERENCES products(id) ON DELETE CASCADE,
    brand           TEXT NOT NULL DEFAULT '星澜',       -- 品牌名；本站为虚构品牌
    brand_en        TEXT NOT NULL DEFAULT 'XINGLAN',    -- 英文品牌名，用于图片角标
    display_model   TEXT NOT NULL,                      -- 对外展示型号（虚构）
    subtitle        TEXT NOT NULL DEFAULT '',           -- 一句话卖点
    description     TEXT NOT NULL DEFAULT '',           -- 详情描述（纯文本段落）
    selling_points  JSONB NOT NULL DEFAULT '[]'::jsonb, -- [{title, text}] 卖点列表
    highlights      JSONB NOT NULL DEFAULT '[]'::jsonb, -- [{label, value}] 核心参数
    tags            JSONB NOT NULL DEFAULT '[]'::jsonb, -- 标签，如「一级能效」
    service_tags    JSONB NOT NULL DEFAULT '[]'::jsonb, -- 服务承诺，如「送装一体」
    rating          NUMERIC(2,1) NOT NULL DEFAULT 0,    -- 平均评分，0–5
    review_count    INTEGER NOT NULL DEFAULT 0,         -- 已展示评价数
    sales_count     INTEGER NOT NULL DEFAULT 0,         -- 累计销量（虚构但稳定）
    warranty        TEXT NOT NULL DEFAULT '整机三年质保', -- 保修文案
    main_image      TEXT NOT NULL DEFAULT '',           -- 主图地址；空时回落到 SKU 图
    gallery         JSONB NOT NULL DEFAULT '[]'::jsonb, -- 画廊图片地址数组
    is_featured     BOOLEAN NOT NULL DEFAULT FALSE,     -- 是否首页推荐
    sort_weight     INTEGER NOT NULL DEFAULT 0,         -- 推荐排序权重，越大越靠前
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_product_content_featured
    ON shop_product_content(is_featured, sort_weight DESC);
CREATE INDEX IF NOT EXISTS idx_product_content_rating
    ON shop_product_content(rating DESC, sales_count DESC);

COMMENT ON TABLE shop_product_content IS '商品展示内容：虚构品牌的标题、卖点、评分、销量与图片';
COMMENT ON COLUMN shop_product_content.product_id IS '对应知识库产品，一对一';
COMMENT ON COLUMN shop_product_content.brand IS '品牌名（虚构）';
COMMENT ON COLUMN shop_product_content.brand_en IS '英文品牌名，用于图片角标与页面标题';
COMMENT ON COLUMN shop_product_content.display_model IS '对外展示型号（虚构，避免使用真实型号）';
COMMENT ON COLUMN shop_product_content.subtitle IS '列表/详情页一句话卖点';
COMMENT ON COLUMN shop_product_content.description IS '详情描述纯文本';
COMMENT ON COLUMN shop_product_content.selling_points IS '卖点数组 [{title,text}]';
COMMENT ON COLUMN shop_product_content.highlights IS '核心参数数组 [{label,value}]';
COMMENT ON COLUMN shop_product_content.tags IS '营销标签数组';
COMMENT ON COLUMN shop_product_content.service_tags IS '服务承诺数组';
COMMENT ON COLUMN shop_product_content.rating IS '平均评分 0–5';
COMMENT ON COLUMN shop_product_content.review_count IS '评价条数';
COMMENT ON COLUMN shop_product_content.sales_count IS '累计销量（虚构）';
COMMENT ON COLUMN shop_product_content.warranty IS '保修文案，如「整机三年质保」；仅用于展示，不参与证据校验';
COMMENT ON COLUMN shop_product_content.main_image IS '主图地址';
COMMENT ON COLUMN shop_product_content.gallery IS '画廊图片地址数组';
COMMENT ON COLUMN shop_product_content.is_featured IS '是否首页推荐';
COMMENT ON COLUMN shop_product_content.sort_weight IS '推荐排序权重';
COMMENT ON COLUMN shop_product_content.updated_at IS '最近更新时间（运营改文案、评分或销量时刷新）';

-- ------------------------------------------------------------
-- 2. 账户与登录会话
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS shop_user (
    id              BIGSERIAL PRIMARY KEY,
    user_id         TEXT NOT NULL UNIQUE,               -- 业务用户标识，购物车/订单/会话共用
    phone           TEXT NOT NULL UNIQUE,               -- 登录手机号（虚构）
    password_hash   TEXT NOT NULL,                      -- PBKDF2-SHA256，格式见 accounts.py
    nickname        TEXT NOT NULL DEFAULT '',           -- 昵称
    avatar_seed     TEXT NOT NULL DEFAULT '',           -- 头像种子，前端据此生成色块
    member_level    TEXT NOT NULL DEFAULT '普通会员',    -- 会员等级文案
    points          INTEGER NOT NULL DEFAULT 0,          -- 积分
    status          TEXT NOT NULL DEFAULT 'active'
                    CHECK (status IN ('active','disabled')),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

COMMENT ON TABLE shop_user IS '商城账户：手机号 + 密码登录，一个账户对应一辆购物车与一组订单';
COMMENT ON COLUMN shop_user.id IS '自增主键；仅库内使用，业务引用一律用 user_id';
COMMENT ON COLUMN shop_user.user_id IS '业务用户标识；与 demo 身份、订单、会话共用同一命名空间';
COMMENT ON COLUMN shop_user.phone IS '登录手机号（唯一）';
COMMENT ON COLUMN shop_user.password_hash IS 'PBKDF2-SHA256 哈希，格式 pbkdf2$iter$salt$hash';
COMMENT ON COLUMN shop_user.nickname IS '昵称';
COMMENT ON COLUMN shop_user.avatar_seed IS '头像色块种子';
COMMENT ON COLUMN shop_user.member_level IS '会员等级文案';
COMMENT ON COLUMN shop_user.points IS '积分余额';
COMMENT ON COLUMN shop_user.status IS '账户状态：active / disabled';
COMMENT ON COLUMN shop_user.created_at IS '注册时间';
COMMENT ON COLUMN shop_user.updated_at IS '最近更新时间（改昵称、积分或会员等级时刷新）';

CREATE TABLE IF NOT EXISTS shop_user_session (
    token           TEXT PRIMARY KEY,                   -- 随机登录令牌
    user_id         TEXT NOT NULL REFERENCES shop_user(user_id) ON DELETE CASCADE,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at      TIMESTAMPTZ NOT NULL,               -- 过期后需重新登录
    last_seen_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_user_session_user ON shop_user_session(user_id, expires_at DESC);

COMMENT ON TABLE shop_user_session IS '登录会话：Bearer token 映射到用户，过期即失效';
COMMENT ON COLUMN shop_user_session.token IS '随机会话令牌';
COMMENT ON COLUMN shop_user_session.user_id IS '所属用户';
COMMENT ON COLUMN shop_user_session.created_at IS '登录时间（令牌签发时间）';
COMMENT ON COLUMN shop_user_session.expires_at IS '过期时间';
COMMENT ON COLUMN shop_user_session.last_seen_at IS '最近一次带该令牌请求的时间，用于判断会话是否仍活跃';

-- ------------------------------------------------------------
-- 3. 收货地址
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS shop_user_address (
    id          BIGSERIAL PRIMARY KEY,
    user_id     TEXT NOT NULL REFERENCES shop_user(user_id) ON DELETE CASCADE,
    receiver    TEXT NOT NULL,
    phone       TEXT NOT NULL,
    province    TEXT NOT NULL DEFAULT '',
    city        TEXT NOT NULL DEFAULT '',
    district    TEXT NOT NULL DEFAULT '',
    detail      TEXT NOT NULL,
    tag         TEXT NOT NULL DEFAULT '家' CHECK (tag IN ('家','公司','学校','其他')),
    is_default  BOOLEAN NOT NULL DEFAULT FALSE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_user_address_user ON shop_user_address(user_id, is_default DESC, id);

COMMENT ON TABLE shop_user_address IS '收货地址簿：每个用户可维护多个地址，默认地址唯一（由应用层保证）';
COMMENT ON COLUMN shop_user_address.id IS '自增主键';
COMMENT ON COLUMN shop_user_address.user_id IS '所属用户';
COMMENT ON COLUMN shop_user_address.receiver IS '收货人';
COMMENT ON COLUMN shop_user_address.phone IS '收货电话';
COMMENT ON COLUMN shop_user_address.province IS '省 / 直辖市';
COMMENT ON COLUMN shop_user_address.city IS '市';
COMMENT ON COLUMN shop_user_address.district IS '区 / 县';
COMMENT ON COLUMN shop_user_address.detail IS '街道门牌等详细地址（不含省市区）';
COMMENT ON COLUMN shop_user_address.tag IS '地址标签：家 / 公司 / 学校 / 其他';
COMMENT ON COLUMN shop_user_address.is_default IS '是否默认地址';
COMMENT ON COLUMN shop_user_address.created_at IS '创建时间';
COMMENT ON COLUMN shop_user_address.updated_at IS '最近更新时间';

-- ------------------------------------------------------------
-- 4. 优惠券领取记录
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS shop_user_coupon (
    id              BIGSERIAL PRIMARY KEY,
    user_id         TEXT NOT NULL REFERENCES shop_user(user_id) ON DELETE CASCADE,
    promotion_id    BIGINT NOT NULL REFERENCES shop_promotion(id) ON DELETE CASCADE,
    status          TEXT NOT NULL DEFAULT 'unused'
                    CHECK (status IN ('unused','used','expired')),
    claimed_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    used_at         TIMESTAMPTZ,
    used_order_id   BIGINT,
    UNIQUE (user_id, promotion_id)
);

CREATE INDEX IF NOT EXISTS idx_user_coupon_status ON shop_user_coupon(user_id, status, claimed_at DESC);

COMMENT ON TABLE shop_user_coupon IS '用户优惠券：领取后进入卡包，下单核销';
COMMENT ON COLUMN shop_user_coupon.id IS '自增主键';
COMMENT ON COLUMN shop_user_coupon.user_id IS '领取人；同一用户同一券只能领一次（UNIQUE 约束）';
COMMENT ON COLUMN shop_user_coupon.promotion_id IS '对应的促销/优惠券定义';
COMMENT ON COLUMN shop_user_coupon.status IS '状态：unused 未使用 / used 已使用 / expired 已过期';
COMMENT ON COLUMN shop_user_coupon.claimed_at IS '领取时间';
COMMENT ON COLUMN shop_user_coupon.used_at IS '核销时间，未使用为 NULL';
COMMENT ON COLUMN shop_user_coupon.used_order_id IS '核销的订单 id；只记录不建外键，订单删除后仍保留核销痕迹';

-- ------------------------------------------------------------
-- 5. 收藏
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS shop_favorite (
    user_id     TEXT NOT NULL REFERENCES shop_user(user_id) ON DELETE CASCADE,
    product_id  BIGINT NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, product_id)
);

COMMENT ON TABLE shop_favorite IS '商品收藏：用户与产品多对多';
COMMENT ON COLUMN shop_favorite.user_id IS '收藏人';
COMMENT ON COLUMN shop_favorite.product_id IS '被收藏的知识库产品';
COMMENT ON COLUMN shop_favorite.created_at IS '收藏时间';

-- ------------------------------------------------------------
-- 6. 评价
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS shop_review (
    id              BIGSERIAL PRIMARY KEY,
    product_id      BIGINT NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    user_id         TEXT,                               -- 可空：种子评价没有真实用户
    order_id        BIGINT,                             -- 可空：真实购买评价关联订单
    author_name     TEXT NOT NULL DEFAULT '匿名用户',     -- 展示昵称（脱敏）
    rating          SMALLINT NOT NULL CHECK (rating BETWEEN 1 AND 5),
    content         TEXT NOT NULL,
    images          JSONB NOT NULL DEFAULT '[]'::jsonb,
    anonymous       BOOLEAN NOT NULL DEFAULT FALSE,
    is_seed         BOOLEAN NOT NULL DEFAULT FALSE,      -- 种子评价：重跑种子时可重建
    reply           TEXT NOT NULL DEFAULT '',            -- 商家回复
    reply_at        TIMESTAMPTZ,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_review_product ON shop_review(product_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_review_order ON shop_review(order_id);

COMMENT ON TABLE shop_review IS '商品评价：种子评价与真实购买评价共用一张表，以 is_seed 区分';
COMMENT ON COLUMN shop_review.id IS '自增主键';
COMMENT ON COLUMN shop_review.product_id IS '被评价的知识库产品';
COMMENT ON COLUMN shop_review.user_id IS '评价用户；种子评价没有真实用户，为 NULL';
COMMENT ON COLUMN shop_review.order_id IS '关联订单；只有真实购买评价才有值';
COMMENT ON COLUMN shop_review.author_name IS '展示昵称（已脱敏）';
COMMENT ON COLUMN shop_review.rating IS '1–5 星';
COMMENT ON COLUMN shop_review.content IS '评价正文';
COMMENT ON COLUMN shop_review.images IS '晒图地址数组（JSONB）';
COMMENT ON COLUMN shop_review.anonymous IS '是否匿名展示（前端隐去昵称）';
COMMENT ON COLUMN shop_review.is_seed IS '是否为种子评价；重跑种子时只重建这些行';
COMMENT ON COLUMN shop_review.reply IS '商家回复';
COMMENT ON COLUMN shop_review.reply_at IS '商家回复时间，未回复为 NULL';
COMMENT ON COLUMN shop_review.created_at IS '评价时间';

-- ------------------------------------------------------------
-- 7. 物流轨迹
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS shop_logistics_event (
    id          BIGSERIAL PRIMARY KEY,
    order_id    BIGINT NOT NULL REFERENCES shop_order(id) ON DELETE CASCADE,
    happened_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    status      TEXT NOT NULL,                          -- 节点状态，如 picked_up / in_transit / delivered
    title       TEXT NOT NULL,                          -- 节点标题
    detail      TEXT NOT NULL DEFAULT ''                -- 节点说明
);

CREATE INDEX IF NOT EXISTS idx_logistics_order ON shop_logistics_event(order_id, happened_at, id);

COMMENT ON TABLE shop_logistics_event IS '订单物流轨迹：支付后生成，按时间正序展示';
COMMENT ON COLUMN shop_logistics_event.id IS '自增主键；同一订单内也用作同秒节点的稳定排序依据';
COMMENT ON COLUMN shop_logistics_event.order_id IS '所属订单，外键指向 shop_order.id';
COMMENT ON COLUMN shop_logistics_event.happened_at IS '节点发生时间（演示数据按相对下单时间的偏移估算）';
COMMENT ON COLUMN shop_logistics_event.status IS '节点状态：picked_up 已揽收 / in_transit 运输中 / out_for_delivery 派送中 / delivered 已签收';
COMMENT ON COLUMN shop_logistics_event.title IS '节点标题（展示用）';
COMMENT ON COLUMN shop_logistics_event.detail IS '节点说明（展示用，可为空串）';

-- ------------------------------------------------------------
-- 8. 退款记录
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS shop_refund (
    id              BIGSERIAL PRIMARY KEY,
    order_id        BIGINT NOT NULL REFERENCES shop_order(id) ON DELETE CASCADE,
    user_id         TEXT NOT NULL,
    amount          NUMERIC(10,2) NOT NULL CHECK (amount >= 0),
    reason          TEXT NOT NULL DEFAULT '',
    status          TEXT NOT NULL DEFAULT 'completed'
                    CHECK (status IN ('processing','completed','rejected')),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at     TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_refund_order ON shop_refund(order_id);
CREATE INDEX IF NOT EXISTS idx_refund_user ON shop_refund(user_id, created_at DESC);

COMMENT ON TABLE shop_refund IS '退款记录：当前演示为即时原路退回，保留申请原因与金额';
COMMENT ON COLUMN shop_refund.id IS '自增主键';
COMMENT ON COLUMN shop_refund.order_id IS '被退款的订单，外键指向 shop_order.id';
COMMENT ON COLUMN shop_refund.user_id IS '申请退款的用户标识';
COMMENT ON COLUMN shop_refund.amount IS '退款金额（元），不超过订单实付金额';
COMMENT ON COLUMN shop_refund.reason IS '退款原因（用户填写，可为空串）';
COMMENT ON COLUMN shop_refund.status IS '退款状态：processing 处理中 / completed 已退回 / rejected 已驳回';
COMMENT ON COLUMN shop_refund.created_at IS '申请时间';
COMMENT ON COLUMN shop_refund.finished_at IS '退款完成或驳回的时间，处理中为 NULL';

-- ------------------------------------------------------------
-- 9. 购物车与订单：补充交易字段
-- ------------------------------------------------------------
-- 购物车条目是否参与本次结算。真实电商允许勾选部分商品结算。
ALTER TABLE shop_cart_item
    ADD COLUMN IF NOT EXISTS selected BOOLEAN NOT NULL DEFAULT TRUE;

-- 订单主表：支付方式、配送方式、优惠、收货人快照、物流与各阶段时间。
ALTER TABLE shop_order ADD COLUMN IF NOT EXISTS subtotal_amount NUMERIC(10,2) NOT NULL DEFAULT 0;
ALTER TABLE shop_order ADD COLUMN IF NOT EXISTS item_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE shop_order ADD COLUMN IF NOT EXISTS payment_method TEXT;
ALTER TABLE shop_order ADD COLUMN IF NOT EXISTS pay_channel TEXT;
ALTER TABLE shop_order ADD COLUMN IF NOT EXISTS shipping_method TEXT;
ALTER TABLE shop_order ADD COLUMN IF NOT EXISTS shipping_fee NUMERIC(10,2) NOT NULL DEFAULT 0;
ALTER TABLE shop_order ADD COLUMN IF NOT EXISTS discount_amount NUMERIC(10,2) NOT NULL DEFAULT 0;
ALTER TABLE shop_order ADD COLUMN IF NOT EXISTS coupon_code TEXT;
ALTER TABLE shop_order ADD COLUMN IF NOT EXISTS coupon_amount NUMERIC(10,2) NOT NULL DEFAULT 0;
ALTER TABLE shop_order ADD COLUMN IF NOT EXISTS receiver JSONB NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE shop_order ADD COLUMN IF NOT EXISTS remark TEXT NOT NULL DEFAULT '';
ALTER TABLE shop_order ADD COLUMN IF NOT EXISTS logistics_no TEXT;
ALTER TABLE shop_order ADD COLUMN IF NOT EXISTS carrier TEXT;
ALTER TABLE shop_order ADD COLUMN IF NOT EXISTS shipped_at TIMESTAMPTZ;
ALTER TABLE shop_order ADD COLUMN IF NOT EXISTS completed_at TIMESTAMPTZ;
ALTER TABLE shop_order ADD COLUMN IF NOT EXISTS cancelled_at TIMESTAMPTZ;
ALTER TABLE shop_order ADD COLUMN IF NOT EXISTS refunded_at TIMESTAMPTZ;

-- 订单明细：商品图、SKU 编码与规格快照，避免商品下架后订单页无法展示。
ALTER TABLE shop_order_item ADD COLUMN IF NOT EXISTS image_url TEXT;
ALTER TABLE shop_order_item ADD COLUMN IF NOT EXISTS sku_code TEXT;
ALTER TABLE shop_order_item ADD COLUMN IF NOT EXISTS specs JSONB NOT NULL DEFAULT '{}'::jsonb;

-- 订单状态集合：在 P5 六种状态后追加退款两种。
-- 约束名在不同环境可能不同，先按定义内容找到全部 status CHECK 再重建。
DO $$
DECLARE
    name TEXT;
BEGIN
    FOR name IN
        SELECT conname FROM pg_constraint
         WHERE conrelid = 'shop_order'::regclass
           AND contype = 'c'
           AND pg_get_constraintdef(oid) ILIKE '%status%'
    LOOP
        EXECUTE format('ALTER TABLE shop_order DROP CONSTRAINT %I', name);
    END LOOP;
    ALTER TABLE shop_order ADD CONSTRAINT shop_order_status_check
        CHECK (status IN ('created','paid','shipped','completed','cancelled','expired',
                          'refunding','refunded'));
END $$;

COMMENT ON COLUMN shop_order.subtotal_amount IS '商品小计（元），不含运费与优惠';
COMMENT ON COLUMN shop_order.item_count IS '商品件数合计';
COMMENT ON COLUMN shop_order.payment_method IS '支付方式：wechat / alipay / unionpay / cod';
COMMENT ON COLUMN shop_order.pay_channel IS '支付渠道细分（如 native / h5 / miniapp），配合 payment_method 定位流水';
COMMENT ON COLUMN shop_order.shipping_method IS '配送方式：standard / express / install';
COMMENT ON COLUMN shop_order.shipping_fee IS '运费（元）';
COMMENT ON COLUMN shop_order.discount_amount IS '优惠合计（元），含券与活动';
COMMENT ON COLUMN shop_order.coupon_code IS '使用的优惠券编码';
COMMENT ON COLUMN shop_order.coupon_amount IS '优惠券抵扣金额（元），已包含在 discount_amount 内';
COMMENT ON COLUMN shop_order.receiver IS '收货人快照（JSONB）';
COMMENT ON COLUMN shop_order.remark IS '买家下单备注（可为空串）';
COMMENT ON COLUMN shop_order.logistics_no IS '物流单号';
COMMENT ON COLUMN shop_order.carrier IS '承运商';
COMMENT ON COLUMN shop_order.shipped_at IS '发货时间，未发货为 NULL';
COMMENT ON COLUMN shop_order.completed_at IS '完成时间（演示为发货后自动完成）';
COMMENT ON COLUMN shop_order.cancelled_at IS '取消时间，未取消为 NULL';
COMMENT ON COLUMN shop_order.refunded_at IS '退款完成时间，未退款为 NULL';
COMMENT ON COLUMN shop_order_item.image_url IS '下单时的商品图快照，商品图后续变化不影响历史订单';
COMMENT ON COLUMN shop_order_item.sku_code IS '下单时的商品编码快照';
COMMENT ON COLUMN shop_order_item.specs IS '下单时的规格快照（JSONB，如颜色/尺寸）';
COMMENT ON COLUMN shop_cart_item.selected IS '是否参与本次结算';

-- ------------------------------------------------------------
-- 10. 商品主图：统一改为渲染图接口
-- ------------------------------------------------------------
-- 存相对路径，由前端按 API_BASE 拼接；不写入本地绝对路径。
-- ?r=2 是渲染图版本号：图片响应带 24h 缓存，改画法后必须换 URL 才能让浏览器拿到新图。
-- 升级画法时把这里的 r 值与 storefront.RENDER_URL_VERSION 一起 +1。
UPDATE shop_sku
   SET image_url = '/api/shop/render/' || product_id || '.svg?r=2',
       updated_at = now()
 WHERE image_url IS NULL
    OR image_url = ''
    OR image_url LIKE '/api/shop/media/%'
    OR image_url LIKE '/api/shop/render/%.svg';

-- 商品内容表的主图/画廊与上面保持同一版本号（三张图分别是主图、细节图、场景图）。
UPDATE shop_product_content
   SET main_image = '/api/shop/render/' || product_id || '.svg?r=2',
       gallery = jsonb_build_array(
           '/api/shop/render/' || product_id || '.svg?v=1&r=2',
           '/api/shop/render/' || product_id || '.svg?v=2&r=2')
 WHERE main_image NOT LIKE '%?r=2'
    OR gallery::text NOT LIKE '%r=2%';
