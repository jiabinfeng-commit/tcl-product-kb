// 商城只读 API 的统一出口。
// 所有页面都通过 shopApi / formatXxx 访问后端，不直接写 fetch，
// 便于统一处理错误文案、基础路径和开发/生产差异。

import { identityHeaders } from './identity'

const API_BASE = import.meta.env.VITE_SHOP_API_BASE || '/api/shop'

// 产品知识库是另一个页面（FastAPI 根路径 `/`）。
// 开发时商城跑在 Vite 5173，`/` 会被 Vite 接走，必须显式指向后端 8000；
// 构建后由 FastAPI 托管，同源 `/` 即可。
export const knowledgeBaseUrl =
  import.meta.env.VITE_KNOWLEDGE_BASE_URL ||
  (import.meta.env.DEV ? 'http://127.0.0.1:8000/' : '/')

/**
 * GET 请求：把 params 转成 query string 后请求 `${API_BASE}${path}`。
 * 空值（undefined / null / 空串）直接跳过，避免发出 category= 这类空参数。
 * 网络失败与 HTTP 错误都转成 Error(中文文案)，页面只需展示 err.message。
 */
async function request(path, params = {}) {
  const url = new URL(`${API_BASE}${path}`, window.location.origin)
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === null || value === '') continue
    url.searchParams.set(key, String(value))
  }
  let response
  try {
    response = await fetch(url, {
      headers: { Accept: 'application/json', ...identityHeaders() },
    })
  } catch {
    throw new Error('无法连接商城服务，请确认后端已启动')
  }
  // 后端错误统一是 {detail: "..."}，优先展示 detail，取不到再退回状态码
  if (!response.ok) {
    let detail = ''
    try {
      detail = (await response.json()).detail || ''
    } catch {
      detail = ''
    }
    throw new Error(detail || `请求失败（HTTP ${response.status}）`)
  }
  return response.json()
}

/**
 * POST 请求：JSON body，错误处理与 request 一致。
 * 导购、知识库检索、对比这类带结构化入参的接口走这里。
 */
async function post(path, body) {
  let response
  try {
    response = await fetch(new URL(`${API_BASE}${path}`, window.location.origin), {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Accept: 'application/json',
        ...identityHeaders(),
      },
      body: JSON.stringify(body),
    })
  } catch {
    throw new Error('无法连接商城服务，请确认后端已启动')
  }
  if (!response.ok) {
    let detail = ''
    try {
      detail = (await response.json()).detail || ''
    } catch {
      detail = ''
    }
    throw new Error(detail || `请求失败（HTTP ${response.status}）`)
  }
  return response.json()
}

// 页面调用的全部接口。方法名对应 REST 语义，参数用 camelCase，
// 发送前在这里转成后端的 snake_case。
export const shopApi = {
  /** 品类导航：[{id, name, product_count, price_min, price_max}] */
  categories: () => request('/categories'),
  /** 分页商品列表：params 可含 category/q/min_price/max_price/in_stock/limit/offset */
  products: (params) => request('/products', params),
  /** 商品详情：价格、库存、促销、参数与出处 */
  product: (productId) => request(`/products/${productId}`),
  /** 演示数据概览 */
  stats: () => request('/stats'),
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
  session: (sessionId) => request(`/sessions/${sessionId}`),
  /**
   * 推进一轮多轮导购。
   * 后端会继承上一轮约束，并可能返回 clarification（结构化追问）。
   */
  sessionMessage: (sessionId, message, limit = 3, extractor = 'rule') =>
    post(`/sessions/${sessionId}/messages`, { message, limit, extractor }),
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
