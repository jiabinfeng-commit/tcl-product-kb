// 商城 API 的统一出口。
// 所有页面都通过 shopApi / formatXxx 访问后端，不直接写 fetch，
// 便于统一处理错误文案、基础路径、登录令牌与购物车令牌。

import { cartTokenHeaders } from './cartToken'
import { identityHeaders } from './identity'

const API_BASE = import.meta.env.VITE_SHOP_API_BASE || '/api/shop'

// 产品知识库是另一个页面（FastAPI 根路径 `/`）。
// 开发时商城跑在 Vite 5173，`/` 会被 Vite 接走，必须显式指向后端 8000；
// 构建后由 FastAPI 托管，同源 `/` 即可。
export const knowledgeBaseUrl =
  import.meta.env.VITE_KNOWLEDGE_BASE_URL ||
  (import.meta.env.DEV ? 'http://127.0.0.1:8000/' : '/')

/**
 * 统一请求：拼 URL、带身份头与购物车令牌、把错误转成中文 Error。
 * 所有方法（GET/POST/PATCH/DELETE）共用一份错误处理，页面只展示 err.message。
 *
 * @param {string} method  HTTP 方法
 * @param {string} path    以 / 开头的接口路径，拼在 API_BASE 之后
 * @param {object} options params（只用于 GET 查询串）/ body（JSON 请求体）
 */
async function requestJson(method, path, { params = {}, body } = {}) {
  const url = new URL(`${API_BASE}${path}`, window.location.origin)
  // 空值（undefined / null / 空串）直接跳过，避免发出 category= 这类空参数。
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === null || value === '') continue
    url.searchParams.set(key, String(value))
  }
  const headers = {
    Accept: 'application/json',
    ...identityHeaders(),
    ...cartTokenHeaders(),
  }
  const init = { method, headers }
  if (body !== undefined) {
    headers['Content-Type'] = 'application/json'
    init.body = JSON.stringify(body)
  }
  let response
  try {
    response = await fetch(url, init)
  } catch {
    throw new Error('无法连接商城服务，请确认后端已启动')
  }
  // 后端错误统一是 {detail: "..."}，优先展示 detail，取不到再退回状态码。
  // 204/空响应（例如清空购物车）按空对象返回，页面不需要特判。
  if (!response.ok) {
    let detail = ''
    try {
      detail = (await response.json()).detail || ''
    } catch {
      detail = ''
    }
    throw new Error(detail || `请求失败（HTTP ${response.status}）`)
  }
  if (response.status === 204) return {}
  return response.json()
}

/** GET 简写：params 转查询串。 */
const get = (path, params = {}) => requestJson('GET', path, { params })
/** POST 简写：JSON 请求体。 */
const post = (path, body) => requestJson('POST', path, { body })
/** PATCH 简写：用于改购物车条目数量。 */
const patch = (path, body) => requestJson('PATCH', path, { body })
/** DELETE 简写：删除条目/清空购物车；后端返回当前购物车，便于前端直接覆盖状态。 */
const del = (path) => requestJson('DELETE', path)

// 页面调用的全部接口。方法名对应 REST 语义，参数用 camelCase，
// 发送前在这里转成后端的 snake_case。
export const shopApi = {
  /** 品类导航：[{id, name, product_count, price_min, price_max}] */
  categories: () => get('/categories'),
  /** 分页商品列表：params 可含 category/q/min_price/max_price/in_stock/limit/offset/sort */
  products: (params) => get('/products', params),
  /** 商品详情：价格、库存、促销、参数与出处 */
  product: (productId) => get(`/products/${productId}`),
  /** 首页聚合：横幅、品类、推荐、限时优惠、高分与新品 */
  home: () => get('/home'),
  /** 商品评价分页；rating 可选，只看某个星级 */
  reviews: (productId, page = 1, size = 6, rating = null) =>
    get(`/products/${productId}/reviews`, { page, size, rating }),
  /** 提交真实购买评价；必须已完成订单且包含该商品 */
  createReview: (body) => post('/reviews', body),
  /** 商城概览 */
  stats: () => get('/stats'),
  /**
   * 自然语言导购。
   * extractor='rule' 用规则解析；'llm' 让模型先解析、失败自动回退规则。
   * 返回值里的 reply 已带出处，sources/relaxations 供页面做辅助展示。
   */
  guide: (message, limit = 3, extractor = 'rule') =>
    post('/guide', { message, limit, extractor }),
  /** 说明书原文检索：返回片段与出处，不做生成式改写 */
  knowledge: (query, categoryId = '', topK = 3) =>
    post('/knowledge', { query, category_id: categoryId, top_k: topK }),

  /** 新建多轮会话：返回 session_id、初始状态与欢迎语 */
  createSession: () => post('/sessions', {}),
  /** 读取会话与最近消息，用于刷新页面后恢复对话 */
  session: (sessionId) => get(`/sessions/${sessionId}`),
  /**
   * 推进一轮多轮导购。
   * 后端会继承上一轮约束，并可能返回 clarification（结构化追问）。
   */
  sessionMessage: (sessionId, message, limit = 3, extractor = 'rule') =>
    post(`/sessions/${sessionId}/messages`, { message, limit, extractor }),

  // ---- 账户 / 地址 / 收藏 / 优惠券 ----
  /** 注册并直接登录：返回 {token, user} */
  register: (phone, password, nickname = '') =>
    post('/auth/register', { phone, password, nickname }),
  /** 手机号 + 密码登录：返回 {token, user} */
  login: (phone, password) => post('/auth/login', { phone, password }),
  /** 注销当前令牌 */
  logout: () => post('/auth/logout', {}),
  /** 当前登录用户；游客返回 authenticated=false */
  me: () => get('/auth/me'),
  /** 修改昵称 / 头像种子 */
  updateProfile: (body) => patch('/auth/me', body),
  /** 地址簿 */
  addresses: () => get('/addresses'),
  createAddress: (body) => post('/addresses', body),
  updateAddress: (id, body) => patch(`/addresses/${id}`, body),
  deleteAddress: (id) => del(`/addresses/${id}`),
  /** 收藏列表 / 收藏切换 */
  favorites: () => get('/favorites'),
  toggleFavorite: (productId) => post(`/favorites/${productId}`, {}),
  /** 可领取优惠券 + 我的卡包 */
  coupons: () => get('/coupons'),
  claimCoupon: (code) => post(`/coupons/${encodeURIComponent(code)}/claim`, {}),

  // ---- 购物车 / 订单 ----
  /** 读取当前身份购物车；没有令牌时返回空车，不创建数据库行 */
  cart: () => get('/cart'),
  /** 加购：首次调用创建购物车并返回 cart_token，超出可用库存返回 409 */
  addCartItem: (skuId, quantity = 1) =>
    post('/cart/items', { sku_id: skuId, quantity }),
  /** 改数量：quantity=0 等价删除 */
  updateCartItem: (itemId, quantity) =>
    patch(`/cart/items/${itemId}`, { quantity }),
  /** 删除条目；后端返回删除后的购物车 */
  removeCartItem: (itemId) => del(`/cart/items/${itemId}`),
  /** 清空条目，保留购物车令牌 */
  clearCart: () => del('/cart'),
  /** 勾选 / 取消勾选单个条目 */
  selectCartItem: (itemId, selected) =>
    patch(`/cart/items/${itemId}/select`, { selected }),
  /** 全选 / 全不选 */
  selectAllCart: (selected) => post('/cart/select-all', { selected }),
  /** 登录后合并游客购物车 */
  mergeCart: (cartToken) => post('/cart/merge', { cart_token: cartToken }),
  /** 结算预览：小计、运费、优惠券、应付总额与默认地址 */
  checkoutSummary: (params) => get('/checkout/summary', params),
  /**
   * 下单：预留库存、写订单快照、清空已选条目；幂等键 5 分钟防连点。
   * options 可含 address_id / coupon_code / payment_method / shipping_method / remark。
   */
  createOrder: (cartToken, options = {}) =>
    post('/orders', { cart_token: cartToken, ...options }),
  /** 订单列表；status 用于订单中心分页签 */
  orders: (limit = 20, offset = 0, status = '') =>
    get('/orders', { limit, offset, status }),
  /** 单笔订单详情；不属于当前身份返回 404 */
  order: (orderId) => get(`/orders/${orderId}`),
  /** 支付：created → paid，预留转实扣 */
  payOrder: (orderId, method = null, channel = null) =>
    post(`/orders/${orderId}/pay`, { method, channel }),
  /** 取消未支付订单并释放预留；已支付订单 409 */
  cancelOrder: (orderId) => post(`/orders/${orderId}/cancel`, {}),
  /** 物流轨迹 */
  logistics: (orderId) => get(`/orders/${orderId}/logistics`),
  /** 提醒发货：待发货 → 待收货 */
  shipOrder: (orderId) => post(`/orders/${orderId}/ship`, {}),
  /** 确认收货：待收货 → 已完成 */
  confirmOrder: (orderId) => post(`/orders/${orderId}/confirm`, {}),
  /** 申请退款：原路退回并恢复库存与优惠券 */
  refundOrder: (orderId, reason = '') =>
    post(`/orders/${orderId}/refund`, { reason }),

  // ---- P6 售后接口 ----
  /** 三流分派：返回 {stream, intent, reason}，用于排查一句话该进哪个入口 */
  route: (q) => get('/route', { q }),
  /** 新建售后会话：返回 session_id、欢迎语与名下设备 */
  createAftersalesSession: () => post('/aftersales/sessions', {}),
  /** 读取售后会话与最近消息，刷新页面后恢复对话 */
  aftersalesSession: (sessionId) => get(`/aftersales/sessions/${sessionId}`),
  /**
   * 推进一轮售后对话：红线 → 确认型号 → 排障步骤 → 报修草稿。
   * mode：'llm'（默认，演示走真实模型整理步骤，校验不过后端自动回退原文）
   *       / 'rule'（纯原文步骤，不调用模型）。
   */
  aftersalesMessage: (sessionId, message, mode = 'llm') =>
    post(`/aftersales/sessions/${sessionId}/messages`, { message, mode }),
  /**
   * 确认报修：必须显式传 confirmed=true，否则后端 400。
   * 重复调用幂等返回同一张工单，不会重复写库。
   */
  createServiceOrder: (sessionId) =>
    post('/service-orders', { session_id: sessionId, confirmed: true }),

  // ---- P7 线下导流 ----
  /** 按城市匹配门店；city 为空时只返回可选城市列表 */
  stores: (city, categoryId = '', limit = 5) =>
    get('/stores', { city, category_id: categoryId, limit }),
  /**
   * 提交到店留资。手机号可留空（后端按固定规则生成可复现的 mock 号码）；
   * 城市不在门店覆盖范围、手机号格式错误时返回 400。
   */
  createLead: ({ city, phone = '', categoryId = '', sourceSession = '', name = '' }) =>
    post('/leads', {
      city,
      phone,
      category_id: categoryId,
      source_session: sourceSession,
      name,
    }),
  /** 只读留资工作台：手机号已脱敏 */
  adminLeads: (city = '', limit = 50, offset = 0) =>
    get('/admin/leads', { city, limit, offset }),
}

// ---- P10 智能客服（SSE） ----
// 为什么单独一组而不是塞进 shopApi：这三个接口返回流，错误处理方式
// 与普通 JSON 请求完全不同（不能先 await json()），混在一起容易误用。
export const agentApi = {
  /** 新建会话：返回 {session_id, thread_id, greeting, messages} */
  createSession: () => post('/agent/sessions', {}),
  /** 读取会话投影，用于刷新页面后恢复对话 */
  session: (sessionId) => get(`/agent/sessions/${sessionId}`),
  /**
   * 发一条消息并按 SSE 逐条回调。
   * 参数：
   *   sessionId  会话 id
   *   message    用户原话
   *   onEvent    (eventName, payload) => void
   * 例外：网络断了会抛错；HTTP 非 2xx 会把后端 detail 抛成中文 Error。
   */
  sendMessage: async (sessionId, message, onEvent) => {
    let response
    try {
      response = await fetch(`${API_BASE}/agent/sessions/${sessionId}/messages`, {
        method: 'POST',
        headers: {
          Accept: 'text/event-stream',
          'Content-Type': 'application/json',
          ...identityHeaders(),
          ...cartTokenHeaders(),
        },
        body: JSON.stringify({ message }),
      })
    } catch {
      throw new Error('无法连接商城服务，请确认后端已启动')
    }
    if (!response.ok || !response.body) {
      let detail = ''
      try {
        detail = (await response.json()).detail || ''
      } catch {
        detail = ''
      }
      throw new Error(detail || `请求失败（HTTP ${response.status}）`)
    }
    const reader = response.body.getReader()
    const decoder = new TextDecoder()
    let buffer = ''
    while (true) {
      const { value, done } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })
      // SSE 以空行分帧；不完整的尾帧留在 buffer 里等下一次
      let index = buffer.indexOf('\n\n')
      while (index >= 0) {
        const raw = buffer.slice(0, index)
        buffer = buffer.slice(index + 2)
        let name = ''
        let data = ''
        for (const line of raw.split('\n')) {
          if (line.startsWith('event: ')) name = line.slice(7).trim()
          else if (line.startsWith('data: ')) data += line.slice(6)
        }
        if (name) {
          let payload = {}
          try {
            payload = data ? JSON.parse(data) : {}
          } catch {
            payload = {}
          }
          onEvent(name, payload)
        }
        index = buffer.indexOf('\n\n')
      }
    }
  },
}

// 人民币价格格式化：整数元、千分位，例如 ¥4,999
const priceFormat = new Intl.NumberFormat('zh-CN', {
  style: 'currency',
  currency: 'CNY',
  maximumFractionDigits: 0,
})

// 商品图可能是后端返回的 /api/shop/media/... 路径；部署到其他域名时
// 需要跟着 API_BASE 走，外链图片则原样使用。
export function mediaUrl(value) {
  if (!value) return ''
  if (/^https?:\/\//i.test(value)) return value
  const marker = '/api/shop/'
  if (value.startsWith(marker)) {
    return `${API_BASE.replace(/\/$/, '')}/${value.slice(marker.length)}`
  }
  return value
}

/** 价格格式化；非数字传入按 0 处理，避免页面出现 ¥NaN */
export function formatPrice(value) {
  return priceFormat.format(Number(value) || 0)
}

/** 数量格式化：超过 1 万显示「1.2万」，用于销量与评价数。 */
export function formatCount(value) {
  const number = Number(value) || 0
  if (number >= 10000) return `${(number / 10000).toFixed(1).replace(/\.0$/, '')}万`
  return String(number)
}

/** 日期格式化：后端给 ISO 字符串；无法解析时返回空串，由页面决定如何占位 */
export function formatDate(value) {
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return ''
  return new Intl.DateTimeFormat('zh-CN', {
    dateStyle: 'medium',
    timeStyle: 'short',
  }).format(date)
}
