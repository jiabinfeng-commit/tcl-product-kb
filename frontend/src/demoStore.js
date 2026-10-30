// 购物车与订单的演示实现（P5 起服务端化）。
// 页面只依赖这里导出的响应式状态与函数；真正的写入由后端 order_write 完成，
// 本文件只负责：调接口、把返回值同步到页面状态、把购物车令牌按身份存本机。
import { computed, reactive } from 'vue'

import { shopApi } from './api'
import { clearCartToken, readCartToken, writeCartToken } from './cartToken'
import { currentUserId } from './identity'

/**
 * 购物车响应式状态。
 * items       条目数组，字段与后端 /cart 返回一致（含 available_stock/in_stock/line_total）
 * cart_token  服务端购物车令牌；没有令牌时为 null，表示还没建车
 * total_quantity 件数合计（后端口径）
 * subtotal    小计（后端口径，按演示售价 × 数量）
 */
export const cart = reactive({ items: [], cart_token: null, total_quantity: 0, subtotal: 0 })

/**
 * 订单响应式状态。
 * items  订单列表，最新在前
 * total  后端给出的订单总数（用于说明「只展示最近 N 笔」）
 */
export const orders = reactive({ items: [], total: 0 })

/**
 * 页面级加载/错误状态，避免每个页面各写一份。
 * cartLoading/ordersLoading  请求进行中，页面据此禁用按钮
 * cartError/orderError       最近一次失败文案，成功后清空
 */
export const shopState = reactive({
  cartLoading: false,
  ordersLoading: false,
  cartError: '',
  orderError: '',
})

/** 导航栏角标：所有条目的件数之和。 */
export const cartCount = computed(() =>
  cart.items.reduce((sum, item) => sum + Number(item.quantity || 0), 0),
)

/** 购物车小计：优先用后端 line_total，缺字段时退回演示价 × 数量。 */
export const cartSubtotal = computed(() =>
  cart.items.reduce(
    (sum, item) => sum + Number(item.line_total ?? item.price?.sale * item.quantity ?? 0),
    0,
  ),
)

/**
 * 把后端购物车响应同步到本地状态，并记住令牌。
 * 令牌按当前身份写入本机：切换身份时各用各的车，不会互相覆盖。
 */
function applyCart(payload) {
  cart.items = payload?.items || []
  cart.cart_token = payload?.cart_token || null
  cart.total_quantity = payload?.total_quantity ?? 0
  cart.subtotal = payload?.subtotal ?? 0
  if (payload?.cart_token) writeCartToken(payload.cart_token, currentUserId.value)
}

/** 清空本地购物车视图（不调用后端）；切换身份时用。 */
function resetCartView() {
  cart.items = []
  cart.cart_token = null
  cart.total_quantity = 0
  cart.subtotal = 0
}

/** 清空本地订单视图（不调用后端）；切换身份时用。 */
function resetOrdersView() {
  orders.items = []
  orders.total = 0
}

/**
 * 重置所有本地状态：切换演示身份前调用。
 * 服务端数据不会丢——每个身份有自己的购物车令牌和订单，
 * 这里只是避免新身份打开页面时先看到上一个身份的内容。
 */
export function resetShopData() {
  resetCartView()
  resetOrdersView()
  shopState.cartError = ''
  shopState.orderError = ''
}

/** 读取当前身份购物车；没有令牌时后端返回空车，不会写库。 */
export async function refreshCart() {
  // 记录发起请求时的身份：切身份可能发生在响应回来之前，
  // 过期响应不能覆盖新身份的购物车（令牌也会写错人）。
  const who = currentUserId.value
  shopState.cartLoading = true
  shopState.cartError = ''
  try {
    const payload = await shopApi.cart()
    if (who === currentUserId.value) applyCart(payload)
    return cart
  } catch (err) {
    shopState.cartError = err.message
    throw err
  } finally {
    shopState.cartLoading = false
  }
}

/**
 * 加入购物车。
 * 传商品对象（详情/导购候选）或 SKU id 都行；数量由后端夹到 1–99。
 * 超库存时后端返回 409，这里不吞错误，由页面提示。
 */
export async function addToCart(skuOrId, quantity = 1) {
  const skuId = typeof skuOrId === 'object' ? skuOrId?.sku_id : skuOrId
  shopState.cartError = ''
  try {
    applyCart(await shopApi.addCartItem(skuId, Number(quantity) || 1))
    return cart
  } catch (err) {
    shopState.cartError = err.message
    throw err
  }
}

/**
 * 修改条目数量。
 * 参数是购物车条目 id（后端主键），不是 SKU id：
 * 同一 SKU 在一辆车里只会有一行，但跨身份/跨车的行号不同，用行 id 最稳。
 * quantity=0 走删除。
 */
export async function setQuantity(itemId, quantity) {
  const next = Math.max(0, Math.min(99, Number(quantity) || 0))
  const item = cart.items.find((entry) => entry.id === itemId)
  // 先本地改数量再发请求：步进器连点时读到的才是最新值，
  // 否则要等一次往返，第二次点击会基于旧数量计算出同样的结果。
  const previous = item ? { quantity: item.quantity, line_total: item.line_total } : null
  if (item) {
    item.quantity = next
    item.line_total = Number((Number(item.price?.sale || 0) * next).toFixed(2))
  }
  shopState.cartError = ''
  try {
    if (next === 0) {
      applyCart(await shopApi.removeCartItem(itemId))
    } else {
      applyCart(await shopApi.updateCartItem(itemId, next))
    }
    return cart
  } catch (err) {
    // 失败时回退本地改动，并以服务端为准重新拉一次，避免页面停留在错误数量上。
    if (item && previous) {
      item.quantity = previous.quantity
      item.line_total = previous.line_total
    }
    shopState.cartError = err.message
    throw err
  }
}

/**
 * 删除条目；后端对已删除的条目按幂等返回当前购物车。
 * 先本地移除让页面立刻响应，失败时用服务端数据恢复。
 */
export async function removeFromCart(itemId) {
  shopState.cartError = ''
  try {
    applyCart(await shopApi.removeCartItem(itemId))
    return cart
  } catch (err) {
    shopState.cartError = err.message
    await refreshCart().catch(() => {})
    throw err
  }
}

/** 清空购物车条目，保留令牌（下次加购自动复用同一辆车）。 */
export async function clearCart() {
  shopState.cartError = ''
  try {
    applyCart(await shopApi.clearCart())
    return cart
  } catch (err) {
    shopState.cartError = err.message
    throw err
  }
}

/** 读取当前身份订单列表，最新在前。 */
export async function refreshOrders() {
  const who = currentUserId.value
  shopState.ordersLoading = true
  shopState.orderError = ''
  try {
    const payload = await shopApi.orders()
    // 同上：切换身份后到达的旧响应直接丢弃。
    if (who === currentUserId.value) {
      orders.items = payload?.orders || []
      orders.total = payload?.total ?? orders.items.length
    }
    return orders
  } catch (err) {
    shopState.orderError = err.message
    throw err
  } finally {
    shopState.ordersLoading = false
  }
}

/**
 * 结算：从服务端购物车创建订单，跳转前调用。
 * 后端会预留库存并清空购物车条目；成功后本地清空条目、刷新订单列表。
 * 幂等键为（身份, 令牌, 地址哈希），5 分钟内连点只出一单。
 */
export async function checkout(address = null) {
  const token = cart.cart_token || readCartToken()
  shopState.orderError = ''
  try {
    const order = await shopApi.createOrder(token, address)
    // 后端下单成功后会删除购物车条目；本地同步成空车，避免页面残留旧条目。
    cart.items = []
    cart.total_quantity = 0
    cart.subtotal = 0
    await refreshOrders()
    return order
  } catch (err) {
    shopState.orderError = err.message
    throw err
  }
}

/** 兼容旧页面命名：P2 的 checkoutDemo 现在等价于真实写后端的下单。 */
export const checkoutDemo = checkout

/** 把更新后的订单写回列表；列表里没有时忽略。 */
function replaceOrder(updated) {
  const index = orders.items.findIndex((item) => item.id === updated.id)
  if (index >= 0) orders.items.splice(index, 1, updated)
}

/** mock 支付：created → paid，预留转实扣；重复支付直接返回已支付状态。 */
export async function payOrder(orderId) {
  shopState.orderError = ''
  try {
    const order = await shopApi.payOrder(orderId)
    replaceOrder(order)
    return order
  } catch (err) {
    shopState.orderError = err.message
    throw err
  }
}

/** 取消未支付订单并释放预留；已支付或已超时订单后端返回 409。 */
export async function cancelOrder(orderId) {
  shopState.orderError = ''
  try {
    const order = await shopApi.cancelOrder(orderId)
    replaceOrder(order)
    return order
  } catch (err) {
    shopState.orderError = err.message
    throw err
  }
}

/**
 * 清空本地订单视图，仅影响当前页面显示。
 * 服务端不做删除（演示数据保留 30 天由 cleanup 处理），刷新后会重新拉回。
 */
export function clearOrders() {
  resetOrdersView()
}

/** 放弃当前购物车令牌并清空视图：令牌在前端失效时兜底，下次加购会新建一辆车。 */
export function forgetCart() {
  clearCartToken(currentUserId.value)
  resetCartView()
}
