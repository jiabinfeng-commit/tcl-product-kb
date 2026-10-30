<script setup>
// 订单中心：按状态分页签查看订单，并提供支付、取消、提醒发货、确认收货、退款入口。
import { computed, onMounted, ref } from 'vue'
import { RouterLink, useRouter } from 'vue-router'
import { formatCount, formatDate, formatPrice, mediaUrl } from '../api'
import {
  cancelOrder,
  confirmOrder,
  orders,
  payOrder,
  refreshOrders,
  refundOrder,
  shipOrder,
  shopState,
} from '../demoStore'

const router = useRouter()

const TABS = [
  { key: '', label: '全部' },
  { key: 'created', label: '待付款' },
  { key: 'paid', label: '待发货' },
  { key: 'shipped', label: '待收货' },
  { key: 'completed', label: '已完成' },
  { key: 'closed', label: '退款 / 关闭' },
]

const activeTab = ref('')
const busyId = ref(null)     // 正在处理操作的订单 id
const message = ref('')      // 操作反馈

/** 当前页签对应的订单列表；「退款/关闭」在前端合并多个终态。 */
const visibleOrders = computed(() => {
  if (activeTab.value !== 'closed') return orders.items
  return orders.items.filter((order) =>
    ['cancelled', 'expired', 'refunding', 'refunded'].includes(order.status),
  )
})

/** 切换页签：后端只支持单状态过滤，终态合并交给前端。 */
async function selectTab(key) {
  activeTab.value = key
  message.value = ''
  await refreshOrders(key === 'closed' ? '' : key).catch(() => {})
}

/** 订单状态对应的样式类。 */
function statusClass(status) {
  if (['paid', 'shipped'].includes(status)) return 'is-active'
  if (['completed'].includes(status)) return 'is-done'
  if (['cancelled', 'expired', 'refunded'].includes(status)) return 'is-closed'
  return ''
}

/** 支付订单：沿用下单时选择的支付方式。 */
async function pay(order) {
  busyId.value = order.id
  message.value = ''
  try {
    await payOrder(order.id, order.payment_method || 'wechat')
    message.value = '支付成功，仓库正在准备发货'
  } catch (err) {
    message.value = err.message
  } finally {
    busyId.value = null
  }
}

/** 取消未支付订单。 */
async function cancel(order) {
  if (!window.confirm('确定取消这笔订单吗？取消后优惠券会退回。')) return
  busyId.value = order.id
  try {
    await cancelOrder(order.id)
    message.value = '订单已取消'
  } catch (err) {
    message.value = err.message
  } finally {
    busyId.value = null
  }
}

/** 提醒发货：待发货订单推进到待收货。 */
async function remind(order) {
  busyId.value = order.id
  try {
    await shipOrder(order.id)
    message.value = '已通知仓库发货，物流信息已更新'
  } catch (err) {
    message.value = err.message
  } finally {
    busyId.value = null
  }
}

/** 确认收货。 */
async function receive(order) {
  if (!window.confirm('确认已经收到商品了吗？')) return
  busyId.value = order.id
  try {
    await confirmOrder(order.id)
    message.value = '已确认收货，感谢你的信任'
  } catch (err) {
    message.value = err.message
  } finally {
    busyId.value = null
  }
}

/** 申请退款：已付款或已发货订单可原路退回。 */
async function refund(order) {
  const reason = window.prompt('请填写退款原因（可留空）', '不想要了')
  if (reason === null) return
  busyId.value = order.id
  try {
    await refundOrder(order.id, reason)
    message.value = '退款已原路退回，预计 1–3 个工作日到账'
  } catch (err) {
    message.value = err.message
  } finally {
    busyId.value = null
  }
}

onMounted(() => {
  refreshOrders().catch(() => {})
})
</script>

<template>
  <div class="xl-page">
    <div class="xl-shell">
      <nav class="xl-breadcrumb" aria-label="面包屑">
        <RouterLink to="/">首页</RouterLink>
        <span aria-hidden="true">/</span>
        <span>我的订单</span>
      </nav>

      <header class="xl-page-head">
        <div>
          <p class="xl-eyebrow">MY ORDERS</p>
          <h1>我的订单</h1>
        </div>
        <p class="xl-page-head-note">共 {{ orders.total }} 笔订单</p>
      </header>

      <div class="xl-tabs xl-order-tabs" role="tablist" aria-label="订单状态">
        <button
          v-for="tab in TABS"
          :key="tab.key"
          type="button"
          role="tab"
          :aria-selected="activeTab === tab.key"
          :class="{ 'is-active': activeTab === tab.key }"
          @click="selectTab(tab.key)"
        >
          {{ tab.label }}
        </button>
      </div>

      <p v-if="message" class="xl-alert xl-alert-ok">{{ message }}</p>
      <p v-if="shopState.orderError" class="xl-alert">{{ shopState.orderError }}</p>

      <div v-if="shopState.ordersLoading" class="xl-loading">正在读取订单…</div>

      <div v-else-if="!visibleOrders.length" class="xl-empty">
        <p class="xl-empty-mark" aria-hidden="true">◌</p>
        <h3>这里还没有订单</h3>
        <p>去挑一件喜欢的家电，下单后可以在这里查看进度。</p>
        <RouterLink class="xl-btn xl-btn-primary" to="/category">去逛逛</RouterLink>
      </div>

      <div v-else class="xl-order-list">
        <article v-for="order in visibleOrders" :key="order.id" class="xl-order-card">
          <header class="xl-order-head">
            <div>
              <span class="xl-order-no">订单号 {{ order.order_no }}</span>
              <time>{{ formatDate(order.created_at) }}</time>
            </div>
            <span class="xl-order-status" :class="statusClass(order.status)">{{ order.status_text }}</span>
          </header>

          <RouterLink :to="`/orders/${order.id}`" class="xl-order-items">
            <div class="xl-order-thumbs">
              <img
                v-for="item in order.items.slice(0, 4)"
                :key="item.sku_id + item.title"
                :src="mediaUrl(item.image_url)"
                :alt="item.title"
                loading="lazy"
              />
              <span v-if="order.items.length > 4" class="xl-order-more">+{{ order.items.length - 4 }}</span>
            </div>
            <div class="xl-order-desc">
              <strong>{{ order.items[0]?.title || '订单商品' }}</strong>
              <span v-if="order.items.length > 1">等 {{ order.items.length }} 种商品</span>
              <span>共 {{ formatCount(order.item_count) }} 件</span>
            </div>
            <div class="xl-order-total">
              <small>实付</small>
              <strong>{{ formatPrice(order.total) }}</strong>
            </div>
          </RouterLink>

          <footer class="xl-order-actions">
            <button
              v-if="order.status === 'created'"
              type="button"
              class="xl-btn xl-btn-primary xl-btn-small"
              :disabled="busyId === order.id"
              @click="pay(order)"
            >
              去支付
            </button>
            <button
              v-if="order.status === 'created'"
              type="button"
              class="xl-btn xl-btn-ghost xl-btn-small"
              :disabled="busyId === order.id"
              @click="cancel(order)"
            >
              取消订单
            </button>
            <button
              v-if="order.status === 'paid'"
              type="button"
              class="xl-btn xl-btn-primary xl-btn-small"
              :disabled="busyId === order.id"
              @click="remind(order)"
            >
              提醒发货
            </button>
            <button
              v-if="order.status === 'shipped'"
              type="button"
              class="xl-btn xl-btn-primary xl-btn-small"
              :disabled="busyId === order.id"
              @click="receive(order)"
            >
              确认收货
            </button>
            <button
              v-if="['paid', 'shipped'].includes(order.status)"
              type="button"
              class="xl-btn xl-btn-ghost xl-btn-small"
              :disabled="busyId === order.id"
              @click="refund(order)"
            >
              申请退款
            </button>
            <RouterLink class="xl-text-btn" :to="`/orders/${order.id}`">订单详情</RouterLink>
          </footer>
        </article>
      </div>
    </div>
  </div>
</template>
