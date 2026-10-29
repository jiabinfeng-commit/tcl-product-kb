const API_BASE = import.meta.env.VITE_SHOP_API_BASE || '/api/shop'

async function request(path, params = {}) {
  const url = new URL(`${API_BASE}${path}`, window.location.origin)
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === null || value === '') continue
    url.searchParams.set(key, String(value))
  }
  let response
  try {
    response = await fetch(url, { headers: { Accept: 'application/json' } })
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

async function post(path, body) {
  let response
  try {
    response = await fetch(new URL(`${API_BASE}${path}`, window.location.origin), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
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

export const shopApi = {
  categories: () => request('/categories'),
  products: (params) => request('/products', params),
  product: (productId) => request(`/products/${productId}`),
  stats: () => request('/stats'),
  guide: (message, limit = 3, extractor = 'rule') =>
    post('/guide', { message, limit, extractor }),
  knowledge: (query, categoryId = '', topK = 3) =>
    post('/knowledge', { query, category_id: categoryId, top_k: topK }),
}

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

export function formatPrice(value) {
  return priceFormat.format(Number(value) || 0)
}

export function formatDate(value) {
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return ''
  return new Intl.DateTimeFormat('zh-CN', {
    dateStyle: 'medium',
    timeStyle: 'short',
  }).format(date)
}
