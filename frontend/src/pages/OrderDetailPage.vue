<script setup>
// 订单详情：状态进度、物流轨迹、收货信息、商品与金额明细、状态相关操作。
import { computed, onMounted, ref } from 'vue'
import { RouterLink, useRouter } from 'vue-router'
import { formatDate, formatPrice, mediaUrl, shopApi } from '../api'
import { cancelOrder, confirmOrder, payOrder, refundOrder, shipOrder } from '../demoStore'

const props = defineProps({
  id: { type: [String, Number], required: true }, // 路由里的订单 id
})

const router = useRouter()
const order = ref(null)        // 订单详情
const logistics = ref(null)    // 物流轨迹
const loading = ref(true)      // 加载中
const error = ref('')          // 错误文案
const busy = ref(false)        // 操作中
const message = ref('')        // 操作反馈

const receiver = computed(() => order.value?.receiver || order.value?.address || {})
const steps = computed(() => order.value?.timeline || [])
const events = computed(() => logistics.value?.events || [])
const canRefund = computed(() => ['paid', 'shipped'].includes(order.value?.status))

/** 重新读取订单与物流。 */
async function load() {
  loading.value = true
  error.value = ''
  try {
    order.value = await shopApi.order(props.id)
    logistics.value = await shopApi.logistics(props.id).catch(() => null)
  } catch (err) {
    error.value = err.message
  } finally {
    loading.value = false
  }
}

/** 统一执行订单动作：成功后刷新详情，失败展示后端文案。 */
async function run(action, success) {
  busy.value = true
  message.value = ''
  try {
    await action()
    message.value = success
    await load()
  } catch (err) {
    message.value = err.message
  } finally {
    busy.value = false
  }
}

/** 支付。 */
function pay() {
  run(() => payOrder(props.id, order.value.payment_method || 'wechat'), '支付成功，等待仓库发货')
}

/** 取消未支付订单。 */
function cancel() {
  if (!window.confirm('确定取消这笔订单吗？')) return
  run(() => cancelOrder(props.id), '订单已取消')
}

/** 提醒发货。 */
function remind() {
  run(() => shipOrder(props.id), '已通知仓库发货')
}

/** 确认收货。 */
function receive() {
  if (!window.confirm('确认已经收到商品了吗？')) return
  run(() => confirmOrder(props.id), '已确认收货')
}

/** 申请退款。 */
function refund() {
  const reason = window.prompt('请填写退款原因（可留空）', '不想要了')
  if (reason === null) return
  run(() => refundOrder(props.id, reason), '退款已原路退回')
}

onMounted(load)
</script>

<template>
  <div class="xl-page">
    <div class="xl-shell">
      <nav class="xl-breadcrumb" aria-label="面包屑">
        <RouterLink to="/orders">我的订单</RouterLink>
        <span aria-hidden="true">/</span>
        <span>订单详情</span>
      </nav>

      <div v-if="loading" class="xl-loading">正在加载订单…</div>
      <div v-else-if="error" class="xl-error-box">
        <p>{{ error }}</p>
        <RouterLink class="xl-btn" to="/orders">返回订单列表</RouterLink>
      </div>

      <template v-else-if="order">
        <header class="xl-order-hero" :class="`status-${order.status}`">
          <div>
            <p class="xl-eyebrow">ORDER {{ order.order_no }}</p>
            <h1>{{ order.status_text }}</h1>
            <p>
              {{ order.status === 'created' ? '请在 30 分钟内完成支付，超时订单将自动关闭。'
                : order.status === 'paid' ? '仓库正在备货，发货后可以查看物流。'
                : order.status === 'shipped' ? '商品已在路上，签收后记得确认收货。'
                : order.status === 'completed' ? '订单已完成，感谢你选择星澜。'
                : order.status === 'refunded' ? '退款已原路退回，预计 1–3 个工作日到账。'
                : '订单已关闭。' }}
            </p>
          </div>
          <div class="xl-order-hero-actions">
            <button v-if="order.status === 'created'" type="button" class="xl-btn xl-btn-primary" :disabled="busy" @click="pay">立即支付</button>
            <button v-if="order.status === 'created'" type="button" class="xl-btn xl-btn-ghost" :disabled="busy" @click="cancel">取消订单</button>
            <button v-if="order.status === 'paid'" type="button" class="xl-btn xl-btn-primary" :disabled="busy" @click="remind">提醒发货</button>
            <button v-if="order.status === 'shipped'" type="button" class="xl-btn xl-btn-primary" :disabled="busy" @click="receive">确认收货</button>
            <button v-if="canRefund" type="button" class="xl-btn xl-btn-ghost" :disabled="busy" @click="refund">申请退款</button>
          </div>
        </header>

        <p v-if="message" class="xl-alert xl-alert-ok">{{ message }}</p>

        <!-- 状态时间线 -->
        <section class="xl-panel">
          <div class="xl-panel-head"><h2>订单进度</h2></div>
          <ol class="xl-timeline">
            <li v-for="step in steps" :key="step.key">
              <span class="xl-timeline-dot" aria-hidden="true"></span>
              <div>
                <strong>{{ step.title }}</strong>
                <p>{{ step.detail }}</p>
                <time>{{ formatDate(step.at) }}</time>
              </div>
            </li>
          </ol>
        </section>

        <!-- 物流 -->
        <section v-if="events.length" class="xl-panel">
          <div class="xl-panel-head">
            <h2>物流信息</h2>
            <span class="xl-muted">{{ logistics.carrier }} · {{ logistics.logistics_no }}</span>
          </div>
          <ul class="xl-logistics">
            <li v-for="(event, index) in events" :key="event.at + event.title" :class="{ 'is-latest': index === events.length - 1 }">
              <time>{{ formatDate(event.at) }}</time>
              <div>
                <strong>{{ event.title }}</strong>
                <p>{{ event.detail }}</p>
              </div>
            </li>
          </ul>
        </section>

        <!-- 收货信息 -->
        <section class="xl-panel">
          <div class="xl-panel-head"><h2>收货信息</h2></div>
          <div class="xl-address-line">
            <strong>{{ receiver.receiver }}</strong>
            <span>{{ receiver.phone }}</span>
            <span>{{ receiver.full || [receiver.province, receiver.city, receiver.district, receiver.detail].filter(Boolean).join('') }}</span>
          </div>
          <p v-if="order.remark" class="xl-muted">订单备注：{{ order.remark }}</p>
        </section>

        <!-- 商品与金额 -->
        <section class="xl-panel">
          <div class="xl-panel-head"><h2>商品清单</h2></div>
          <div class="xl-checkout-items">
            <article v-for="item in order.items" :key="item.sku_id + item.title" class="xl-checkout-item">
              <img :src="mediaUrl(item.image_url)" :alt="item.title" />
              <div>
                <strong>{{ item.title }}</strong>
                <span>{{ item.display_model }} · × {{ item.quantity }}</span>
              </div>
              <span class="xl-price"><strong>{{ formatPrice(item.unit_price) }}</strong></span>
            </article>
          </div>

          <dl class="xl-amount-list">
            <div><dt>商品小计</dt><dd>{{ formatPrice(order.subtotal) }}</dd></div>
            <div><dt>运费</dt><dd>{{ order.shipping_fee ? formatPrice(order.shipping_fee) : '免运费' }}</dd></div>
            <div v-if="order.discount_amount"><dt>优惠</dt><dd class="xl-discount">-{{ formatPrice(order.discount_amount) }}</dd></div>
            <div><dt>支付方式</dt><dd>{{ order.payment_method_text || '未支付' }}</dd></div>
            <div><dt>配送方式</dt><dd>{{ order.shipping_method_text }}</dd></div>
            <div class="xl-summary-total"><dt>实付金额</dt><dd>{{ formatPrice(order.total) }}</dd></div>
          </dl>
        </section>

        <div class="xl-order-footer-links">
          <RouterLink class="xl-text-link" to="/orders">← 返回订单列表</RouterLink>
          <span>下单时间 {{ formatDate(order.created_at) }}</span>
        </div>
      </template>
    </div>
  </div>
</template>
