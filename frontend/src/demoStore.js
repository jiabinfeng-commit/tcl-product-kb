// 购物车与订单的本地演示实现。P5 接入后端交易接口后会替换本文件，
// 页面组件只依赖这里导出的函数，届时无需重写页面。
import { computed, reactive, watch } from 'vue'

const CART_KEY = 'tclshop.cart.v1'
const ORDERS_KEY = 'tclshop.orders.v1'

function read(key) {
  try {
    const raw = window.localStorage.getItem(key)
    const parsed = raw ? JSON.parse(raw) : []
    return Array.isArray(parsed) ? parsed : []
  } catch {
    return []
  }
}

function write(key, value) {
  try {
    window.localStorage.setItem(key, JSON.stringify(value))
  } catch {
    // 隐私模式下 localStorage 可能不可写；演示流程不因此中断。
  }
}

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

export const cart = reactive({ items: read(CART_KEY) })
export const orders = reactive({ items: read(ORDERS_KEY) })

watch(() => cart.items, (items) => write(CART_KEY, items), { deep: true })
watch(() => orders.items, (items) => write(ORDERS_KEY, items), { deep: true })

export const cartCount = computed(() =>
  cart.items.reduce((sum, item) => sum + item.quantity, 0),
)

export const cartSubtotal = computed(() =>
  cart.items.reduce((sum, item) => sum + item.price.sale * item.quantity, 0),
)

export function addToCart(sku, quantity = 1) {
  const amount = Math.max(1, Math.min(99, Number(quantity) || 1))
  const existing = cart.items.find((item) => item.sku_id === sku.sku_id)
  if (existing) {
    existing.quantity = Math.min(99, existing.quantity + amount)
    return
  }
  cart.items.push(snapshot(sku, amount))
}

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

export function removeFromCart(skuId) {
  const index = cart.items.findIndex((item) => item.sku_id === skuId)
  if (index >= 0) cart.items.splice(index, 1)
}

export function clearCart() {
  cart.items.splice(0, cart.items.length)
}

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

export function clearOrders() {
  orders.items.splice(0, orders.items.length)
  write(ORDERS_KEY, orders.items)
}
