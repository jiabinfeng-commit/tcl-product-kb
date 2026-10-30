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
COMMENT ON COLUMN shop_product_content.main_image IS '主图地址';
COMMENT ON COLUMN shop_product_content.gallery IS '画廊图片地址数组';
COMMENT ON COLUMN shop_product_content.is_featured IS '是否首页推荐';
COMMENT ON COLUMN shop_product_content.sort_weight IS '推荐排序权重';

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
COMMENT ON COLUMN shop_user.user_id IS '业务用户标识；与 demo 身份、订单、会话共用同一命名空间';
COMMENT ON COLUMN shop_user.phone IS '登录手机号（唯一）';
COMMENT ON COLUMN shop_user.password_hash IS 'PBKDF2-SHA256 哈希，格式 pbkdf2$iter$salt$hash';
COMMENT ON COLUMN shop_user.nickname IS '昵称';
COMMENT ON COLUMN shop_user.avatar_seed IS '头像色块种子';
COMMENT ON COLUMN shop_user.member_level IS '会员等级文案';
COMMENT ON COLUMN shop_user.points IS '积分余额';
COMMENT ON COLUMN shop_user.status IS '账户状态：active / disabled';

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
COMMENT ON COLUMN shop_user_session.expires_at IS '过期时间';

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
COMMENT ON COLUMN shop_user_address.user_id IS '所属用户';
COMMENT ON COLUMN shop_user_address.receiver IS '收货人';
COMMENT ON COLUMN shop_user_address.phone IS '收货电话';
COMMENT ON COLUMN shop_user_address.tag IS '地址标签：家 / 公司 / 学校 / 其他';
COMMENT ON COLUMN shop_user_address.is_default IS '是否默认地址';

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
COMMENT ON COLUMN shop_user_coupon.promotion_id IS '对应的促销/优惠券定义';
COMMENT ON COLUMN shop_user_coupon.status IS '状态：unused 未使用 / used 已使用 / expired 已过期';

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
COMMENT ON COLUMN shop_review.author_name IS '展示昵称（已脱敏）';
COMMENT ON COLUMN shop_review.rating IS '1–5 星';
COMMENT ON COLUMN shop_review.is_seed IS '是否为种子评价；重跑种子时只重建这些行';
COMMENT ON COLUMN shop_review.reply IS '商家回复';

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
COMMENT ON COLUMN shop_order.shipping_method IS '配送方式：standard / express / install';
COMMENT ON COLUMN shop_order.shipping_fee IS '运费（元）';
COMMENT ON COLUMN shop_order.discount_amount IS '优惠合计（元），含券与活动';
COMMENT ON COLUMN shop_order.coupon_code IS '使用的优惠券编码';
COMMENT ON COLUMN shop_order.receiver IS '收货人快照（JSONB）';
COMMENT ON COLUMN shop_order.logistics_no IS '物流单号';
COMMENT ON COLUMN shop_order.carrier IS '承运商';
COMMENT ON COLUMN shop_cart_item.selected IS '是否参与本次结算';

-- ------------------------------------------------------------
-- 10. 商品主图：统一改为渲染图接口
-- ------------------------------------------------------------
-- 存相对路径，由前端按 API_BASE 拼接；不写入本地绝对路径。
UPDATE shop_sku
   SET image_url = '/api/shop/render/' || product_id || '.svg',
       updated_at = now()
 WHERE image_url IS NULL OR image_url = '' OR image_url LIKE '/api/shop/media/%';
