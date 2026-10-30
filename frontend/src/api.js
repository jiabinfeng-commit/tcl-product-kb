// 商城 API 的统一出口（P1–P4 只读 + P5 交易写）。
// 所有页面都通过 shopApi / formatXxx 访问后端，不直接写 fetch，
// 便于统一处理错误文案、基础路径、身份头与购物车令牌。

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
  /** 分页商品列表：params 可含 category/q/min_price/max_price/in_stock/limit/offset */
  products: (params) => get('/products', params),
  /** 商品详情：价格、库存、促销、参数与出处 */
  product: (productId) => get(`/products/${productId}`),
  /** 演示数据概览 */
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

  // ---- P5 交易写接口 ----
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
  /** 下单：预留库存、写订单快照、清空购物车；幂等键 5 分钟防连点 */
  createOrder: (cartToken, address = null) =>
    post('/orders', { cart_token: cartToken, address }),
  /** 当前身份订单列表（后端读取前先惰性清理超时订单） */
  orders: (limit = 20, offset = 0) => get('/orders', { limit, offset }),
  /** 单笔订单详情；不属于当前身份返回 404 */
  order: (orderId) => get(`/orders/${orderId}`),
  /** mock 支付：created → paid，预留转实扣 */
  payOrder: (orderId) => post(`/orders/${orderId}/pay`, {}),
  /** 取消未支付订单并释放预留；已支付订单 409 */
  cancelOrder: (orderId) => post(`/orders/${orderId}/cancel`, {}),

  // ---- P6 售后接口 ----
  /** 三流分派：返回 {stream, intent, reason}，用于排查一句话该进哪个入口 */
  route: (q) => get('/route', { q }),
  /** 新建售后会话：返回 session_id、欢迎语与名下设备 */
  createAftersalesSession: () => post('/aftersales/sessions', {}),
  /** 读取售后会话与最近消息，刷新页面后恢复对话 */
  aftersalesSession: (sessionId) => get(`/aftersales/sessions/${sessionId}`),
  /** 推进一轮售后对话：红线 → 确认型号 → 排障步骤 → 报修草稿 */
  aftersalesMessage: (sessionId, message) =>
    post(`/aftersales/sessions/${sessionId}/messages`, { message }),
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

/** 日期格式化：后端给 ISO 字符串；无法解析时返回空串，由页面决定如何占位 */
export function formatDate(value) {
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return ''
  return new Intl.DateTimeFormat('zh-CN', {
    dateStyle: 'medium',
    timeStyle: 'short',
  }).format(date)
}
