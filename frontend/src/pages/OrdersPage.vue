<script setup>
// 订单页（P5）：展示当前演示身份的服务端订单，可模拟支付或取消未支付订单。
// 下单在购物车页完成；本页只读取与推进状态，不修改商品与金额。
import { onMounted, ref } from 'vue'
import { RouterLink } from 'vue-router'
import { formatDate, formatPrice } from '../api'
import { cancelOrder, orders, payOrder, refreshOrders, shopState } from '../demoStore'
import EmptyState from '../components/EmptyState.vue'

// 正在推进状态的订单 id：禁用该卡片的按钮，避免连点重复支付/取消。
const busyId = ref(null)

// 进入页面刷新一次：后端读取前会先惰性清理超时订单，状态因此总是最新的。
onMounted(() => {
  refreshOrders().catch(() => {})
})

/**
 * 模拟支付：created → paid，预留库存转实扣。
 * 失败（已超时、已支付等）由后端给文案，这里只负责展示。
 */
async function pay(order) {
  if (busyId.value) return
  busyId.value = order.id
  try {
    await payOrder(order.id)
  } catch {
    // shopState.orderError 已写入，模板顶部展示。
  } finally {
    busyId.value = null
  }
}

/** 取消未支付订单并释放预留；已支付订单后端会拒绝（409）。 */
async function cancel(order) {
  if (busyId.value) return
  busyId.value = order.id
  try {
    await cancelOrder(order.id)
  } catch {
    // 同上。
  } finally {
    busyId.value = null
  }
}
</script>

<template>
  <div class="page section-shell page-orders">
    <nav class="breadcrumb" aria-label="面包屑">
      <RouterLink to="/">首页</RouterLink>
      <span aria-hidden="true">/</span>
      <span aria-current="page">订单</span>
    </nav>

    <header class="page-head">
      <div>
        <p class="eyebrow">订单</p>
        <h1>你的演示订单</h1>
        <p class="page-lead">
          订单保存在服务端，按演示身份隔离。下单只预留库存，「模拟支付」才实扣；
          30 分钟未支付自动过期并释放库存。
        </p>
      </div>
      <button type="button" class="btn btn-ghost btn-small" :disabled="shopState.ordersLoading" @click="refreshOrders">
        {{ shopState.ordersLoading ? '刷新中…' : '刷新订单' }}
      </button>
    </header>

    <p v-if="shopState.orderError" class="form-error" aria-live="polite">{{ shopState.orderError }}</p>

    <EmptyState
      v-if="!orders.items.length && !shopState.ordersLoading"
      title="还没有订单"
      description="在购物车点击「下单（演示）」即可创建一笔订单，随后可以在本页模拟支付或取消。"
    >
      <RouterLink to="/category" class="btn">去选购</RouterLink>
      <RouterLink to="/cart" class="btn btn-ghost">查看购物车</RouterLink>
    </EmptyState>

    <ul v-else class="order-list">
      <li v-for="order in orders.items" :key="order.id" class="order-card">
        <header class="order-head">
          <div>
            <p class="order-no">订单号 {{ order.order_no || order.id }}</p>
            <p class="order-time">下单时间 {{ formatDate(order.created_at) }}</p>
            <p v-if="order.status === 'created' && order.expire_at" class="order-time">
              请在 {{ formatDate(order.expire_at) }} 前支付，超时自动取消
            </p>
            <p v-else-if="order.paid_at" class="order-time">支付时间 {{ formatDate(order.paid_at) }}</p>
          </div>
          <span class="status-chip" :class="`is-${order.status}`">{{ order.status_text || order.status }}</span>
        </header>

        <ul class="order-items">
          <li v-for="item in order.items" :key="item.sku_id">
            <div>
              <RouterLink v-if="item.product_id" :to="`/product/${item.product_id}`">{{ item.title }}</RouterLink>
              <span v-else>{{ item.title }}</span>
              <span v-if="item.model" class="order-model">型号 {{ item.model }}</span>
            </div>
            <span>{{ formatPrice(item.unit_price ?? item.price.sale) }} × {{ item.quantity }}</span>
          </li>
        </ul>

        <footer class="order-foot">
          <span class="mock-chip">演示数据</span>
          <strong>合计 {{ formatPrice(order.total) }}</strong>
          <span class="order-actions">
            <button
              v-if="order.status === 'created'"
              type="button"
              class="btn btn-small"
              :disabled="busyId === order.id"
              @click="pay(order)"
            >
              {{ busyId === order.id ? '处理中…' : '模拟支付' }}
            </button>
            <button
              v-if="order.status === 'created'"
              type="button"
              class="btn btn-ghost btn-small"
              :disabled="busyId === order.id"
              @click="cancel(order)"
            >
              取消订单
            </button>
          </span>
        </footer>
      </li>
    </ul>

    <p class="fine-print">
      演示交易不接真实支付、不发货、不产生资金流；已支付订单不支持取消（演示无退款）。
    </p>
  </div>
</template>
