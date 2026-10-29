// 购物车与订单的本地演示实现。P5 接入后端交易接口后会替换本文件，
// 页面组件只依赖这里导出的函数，届时无需重写页面。
import { computed, reactive, watch } from 'vue'

// localStorage 键名带版本号：以后结构变化时换 v2，避免旧数据把新页面弄坏。
const CART_KEY = 'tclshop.cart.v1'
const ORDERS_KEY = 'tclshop.orders.v1'

/** 读取并解析本机缓存；任何异常（无数据/坏 JSON/非数组）都按空列表处理。 */
function read(key) {
  try {
    const raw = window.localStorage.getItem(key)
    const parsed = raw ? JSON.parse(raw) : []
    return Array.isArray(parsed) ? parsed : []
  } catch {
    return []
  }
}

/** 写回本机缓存；写失败（隐私模式、配额满）时静默忽略，不中断演示流程。 */
function write(key, value) {
  try {
    window.localStorage.setItem(key, JSON.stringify(value))
  } catch {
    // 隐私模式下 localStorage 可能不可写；演示流程不因此中断。
  }
}

/**
 * 把商品详情裁剪成购物车条目快照。
 * 只存展示与结算需要的字段，不把整份详情（参数/出处/促销）塞进 localStorage。
 */
function snapshot(sku, quantity) {
  return {
    sku_id: sku.sku_id,
    product_id: sku.product_id,
    sku_code: sku.sku_code,
    title: sku.title,
    model: sku.model,
    category_name: sku.category_name,
    price: { ...sku.price },
    image_url: sku.image_url,
    quantity,
  }
}

// 购物车与订单都是响应式对象，页面直接绑定 items
export const cart = reactive({ items: read(CART_KEY) })
export const orders = reactive({ items: read(ORDERS_KEY) })

// 深度监听自动持久化：页面只改对象，不用关心什么时候写 localStorage
watch(() => cart.items, (items) => write(CART_KEY, items), { deep: true })
watch(() => orders.items, (items) => write(ORDERS_KEY, items), { deep: true })

/** 导航栏角标：所有条目的数量之和（同一 SKU 合并过，不会重复计数） */
export const cartCount = computed(() =>
  cart.items.reduce((sum, item) => sum + item.quantity, 0),
)

/** 购物车小计：按演示价 × 数量累加，不含促销与运费 */
export const cartSubtotal = computed(() =>
  cart.items.reduce((sum, item) => sum + item.price.sale * item.quantity, 0),
)

/**
 * 加入购物车：数量夹在 1–99；已有同一 SKU 就累加，否则新增快照。
 * 同一 SKU 只占一行，避免购物车里出现重复商品。
 */
export function addToCart(sku, quantity = 1) {
  const amount = Math.max(1, Math.min(99, Number(quantity) || 1))
  const existing = cart.items.find((item) => item.sku_id === sku.sku_id)
  if (existing) {
    existing.quantity = Math.min(99, existing.quantity + amount)
    return
  }
  cart.items.push(snapshot(sku, amount))
}

/** 修改数量：0 表示删除；其余夹在 1–99。不存在的 SKU 静默忽略。 */
export function setQuantity(skuId, quantity) {
  const item = cart.items.find((entry) => entry.sku_id === skuId)
  if (!item) return
  const next = Math.max(0, Math.min(99, Number(quantity) || 0))
  if (next === 0) {
    removeFromCart(skuId)
  } else {
    item.quantity = next
  }
}

/** 从购物车移除指定 SKU；移除后由 watch 自动写回缓存。 */
export function removeFromCart(skuId) {
  const index = cart.items.findIndex((item) => item.sku_id === skuId)
  if (index >= 0) cart.items.splice(index, 1)
}

/** 清空购物车（原地清空，保持响应式数组引用不变） */
export function clearCart() {
  cart.items.splice(0, cart.items.length)
}

/**
 * 演示结算：把购物车内容拷成一条本地订单，然后清空购物车。
 * 不调用后端、不产生真实交易；订单 id 用时间戳的 36 进制生成。
 */
export function checkoutDemo() {
  if (cart.items.length === 0) return null
  const order = {
    id: `DEMO-${Date.now().toString(36).toUpperCase()}`,
    created_at: new Date().toISOString(),
    status: '演示订单 · 未支付',
    total: cartSubtotal.value,
    items: cart.items.map((item) => ({ ...item, price: { ...item.price } })),
  }
  orders.items.unshift(order)
  write(ORDERS_KEY, orders.items)
  clearCart()
  return order
}

/** 清空本地订单记录 */
export function clearOrders() {
  orders.items.splice(0, orders.items.length)
  write(ORDERS_KEY, orders.items)
}
