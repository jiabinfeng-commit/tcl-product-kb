// 购物车与订单的客户端状态层。
// 页面只依赖这里导出的响应式状态与函数；真正的写入由后端 order_write 完成，
// 本文件负责：调接口、把返回值同步到页面、按登录身份保存购物车令牌。
import { computed, reactive } from 'vue'

import { shopApi } from './api'
import { clearCartToken, readCartToken, writeCartToken } from './cartToken'
import { cartOwner } from './identity'

/**
 * 购物车响应式状态。
 * items            条目数组，字段与后端 /cart 返回一致
 * cart_token       服务端购物车令牌；null 表示还没建车
 * total_quantity   所有条目件数
 * subtotal         所有条目小计
 * selected_quantity / selected_subtotal  勾选条目的件数与金额
 * all_selected     是否全选
 * shipping_fee     按勾选金额预估的运费
 */
export const cart = reactive({
  items: [],
  cart_token: null,
  total_quantity: 0,
  subtotal: 0,
  selected_quantity: 0,
  selected_subtotal: 0,
  all_selected: false,
  shipping_fee: 0,
})

/** 订单列表状态：items 最新在前，total 为后端总数。 */
export const orders = reactive({ items: [], total: 0 })

/** 页面级加载/错误状态，避免每个页面各写一份。 */
export const shopState = reactive({
  cartLoading: false,
  ordersLoading: false,
  cartError: '',
  orderError: '',
})

/** 导航栏角标：所有条目件数之和。 */
export const cartCount = computed(() =>
  cart.items.reduce((sum, item) => sum + Number(item.quantity || 0), 0),
)

/** 勾选件数：结算页与购物车底部栏使用。 */
export const selectedCount = computed(() =>
  cart.items
    .filter((item) => item.selected)
    .reduce((sum, item) => sum + Number(item.quantity || 0), 0),
)

/** 勾选金额：优先使用后端 selected_subtotal。 */
export const selectedSubtotal = computed(() =>
  Number(cart.selected_subtotal || 0),
)

/** 购物车小计：优先用后端 line_total，缺字段时退回单价 × 数量。 */
export const cartSubtotal = computed(() =>
  cart.items.reduce(
    (sum, item) => sum + Number(item.line_total ?? item.price?.sale * item.quantity ?? 0),
    0,
  ),
)

/** 把后端购物车响应同步到本地状态，并记住令牌。 */
function applyCart(payload) {
  cart.items = payload?.items || []
  cart.cart_token = payload?.cart_token || null
  cart.total_quantity = payload?.total_quantity ?? 0
  cart.subtotal = payload?.subtotal ?? 0
  cart.selected_quantity = payload?.selected_quantity ?? 0
  cart.selected_subtotal = payload?.selected_subtotal ?? 0
  cart.all_selected = Boolean(payload?.all_selected)
  cart.shipping_fee = payload?.shipping_fee ?? 0
  if (payload?.cart_token) writeCartToken(payload.cart_token, cartOwner.value)
}

/** 清空本地购物车视图（不调用后端）。 */
function resetCartView() {
  cart.items = []
  cart.cart_token = null
  cart.total_quantity = 0
  cart.subtotal = 0
  cart.selected_quantity = 0
  cart.selected_subtotal = 0
  cart.all_selected = false
  cart.shipping_fee = 0
}

/** 清空本地订单视图（不调用后端）。 */
function resetOrdersView() {
  orders.items = []
  orders.total = 0
}

/** 重置所有本地状态：登录/退出后调用，避免先看到上一个身份的内容。 */
export function resetShopData() {
  resetCartView()
  resetOrdersView()
  shopState.cartError = ''
  shopState.orderError = ''
}

/** 读取当前身份购物车；没有令牌时后端返回空车，不会写库。 */
export async function refreshCart() {
  const owner = cartOwner.value
  shopState.cartLoading = true
  shopState.cartError = ''
  try {
    const payload = await shopApi.cart()
    if (owner === cartOwner.value) applyCart(payload)
    return cart
  } catch (err) {
    shopState.cartError = err.message
    throw err
  } finally {
    shopState.cartLoading = false
  }
}

/**
 * 加入购物车。传商品对象或 SKU id 都行；数量由后端夹到 1–99。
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
 * 修改条目数量。参数是购物车条目 id（后端主键），不是 SKU id。
 * 先本地改数量再发请求，步进器连点时读到的才是最新值；失败回退。
 */
export async function setQuantity(itemId, quantity) {
  const next = Math.max(0, Math.min(99, Number(quantity) || 0))
  const item = cart.items.find((entry) => entry.id === itemId)
  const previous = item ? { quantity: item.quantity, line_total: item.line_total } : null
  if (item) {
    item.quantity = next
    item.line_total = Number((Number(item.price?.sale || 0) * next).toFixed(2))
  }
  shopState.cartError = ''
  try {
    applyCart(
      next === 0
        ? await shopApi.removeCartItem(itemId)
        : await shopApi.updateCartItem(itemId, next),
    )
    return cart
  } catch (err) {
    if (item && previous) {
      item.quantity = previous.quantity
      item.line_total = previous.line_total
    }
    shopState.cartError = err.message
    throw err
  }
}

/** 删除条目；后端对已删除条目幂等返回当前购物车。 */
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

/** 勾选 / 取消勾选单个条目。 */
export async function setSelected(itemId, selected) {
  shopState.cartError = ''
  try {
    applyCart(await shopApi.selectCartItem(itemId, selected))
    return cart
  } catch (err) {
    shopState.cartError = err.message
    throw err
  }
}

/** 全选 / 全不选。 */
export async function selectAll(selected) {
  shopState.cartError = ''
  try {
    applyCart(await shopApi.selectAllCart(selected))
    return cart
  } catch (err) {
    shopState.cartError = err.message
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
export async function refreshOrders(status = '') {
  const owner = cartOwner.value
  shopState.ordersLoading = true
  shopState.orderError = ''
  try {
    const payload = await shopApi.orders(20, 0, status)
    if (owner === cartOwner.value) {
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
 * 结算：用当前勾选的购物车条目创建订单。
 * options 可含 address_id / coupon_code / payment_method / shipping_method / remark。
 * 后端会预留库存、删除已结算条目；成功后本地同步为空车并刷新订单。
 */
export async function checkout(options = {}) {
  const token = cart.cart_token || readCartToken()
  shopState.orderError = ''
  try {
    const order = await shopApi.createOrder(token, options)
    await refreshCart().catch(() => {})
    await refreshOrders().catch(() => {})
    return order
  } catch (err) {
    shopState.orderError = err.message
    throw err
  }
}

/** 兼容旧页面命名。 */
export const checkoutDemo = checkout

/** 把更新后的订单写回列表；列表里没有时忽略。 */
function replaceOrder(updated) {
  const index = orders.items.findIndex((item) => item.id === updated.id)
  if (index >= 0) orders.items.splice(index, 1, updated)
}

/** 支付：created → paid，预留转实扣。 */
export async function payOrder(orderId, method = null) {
  shopState.orderError = ''
  try {
    const order = await shopApi.payOrder(orderId, method)
    replaceOrder(order)
    return order
  } catch (err) {
    shopState.orderError = err.message
    throw err
  }
}

/** 取消未支付订单并释放预留。 */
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

/** 提醒发货：paid → shipped。 */
export async function shipOrder(orderId) {
  shopState.orderError = ''
  try {
    const order = await shopApi.shipOrder(orderId)
    replaceOrder(order)
    return order
  } catch (err) {
    shopState.orderError = err.message
    throw err
  }
}

/** 确认收货：shipped → completed。 */
export async function confirmOrder(orderId) {
  shopState.orderError = ''
  try {
    const order = await shopApi.confirmOrder(orderId)
    replaceOrder(order)
    return order
  } catch (err) {
    shopState.orderError = err.message
    throw err
  }
}

/** 申请退款：已支付/已发货订单原路退回。 */
export async function refundOrder(orderId, reason = '') {
  shopState.orderError = ''
  try {
    const order = await shopApi.refundOrder(orderId, reason)
    replaceOrder(order)
    return order
  } catch (err) {
    shopState.orderError = err.message
    throw err
  }
}

/** 清空本地订单视图，仅影响当前页面显示。 */
export function clearOrders() {
  resetOrdersView()
}

/** 放弃当前购物车令牌并清空视图：令牌失效时兜底，下次加购会新建一辆车。 */
export function forgetCart() {
  clearCartToken(cartOwner.value)
  resetCartView()
}
