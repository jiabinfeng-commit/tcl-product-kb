<script setup>
// 结算页：确认收货地址、配送方式、优惠券、支付方式与留言，然后创建订单。
// 金额由后端 /checkout/summary 计算，前端只展示，避免与下单口径不一致。
import { computed, onMounted, reactive, ref } from 'vue'
import { RouterLink, useRouter } from 'vue-router'
import { formatPrice, mediaUrl, shopApi } from '../api'
import { checkout, refreshCart } from '../demoStore'

const router = useRouter()

const summary = ref(null)       // 结算摘要
const loading = ref(true)       // 加载中
const error = ref('')           // 错误文案
const submitting = ref(false)   // 提交中
const addressId = ref(null)     // 选中的收货地址
const couponCode = ref('')      // 选中的优惠券
const shippingMethod = ref('standard')
const paymentMethod = ref('wechat')
const remark = ref('')
const showAddressForm = ref(false)
const addressError = ref('')

/** 新增地址表单：字段与后端 AddressIn 对齐。 */
const newAddress = reactive({
  receiver: '',
  phone: '',
  province: '',
  city: '',
  district: '',
  detail: '',
  tag: '家',
  is_default: false,
})

const addresses = computed(() => summary.value?.addresses || [])
const coupons = computed(() => summary.value?.coupons || [])
const items = computed(() => summary.value?.items || [])
const shippingMethods = computed(() => summary.value?.shipping_methods || [])
const paymentMethods = computed(() => summary.value?.payment_methods || [])

/** 当前选中地址对象。 */
const selectedAddress = computed(() =>
  addresses.value.find((item) => item.id === addressId.value) || summary.value?.address || null,
)

/** 重新拉摘要：地址/券/配送方式变化后金额与可用范围可能变化。 */
async function loadSummary() {
  error.value = ''
  try {
    const payload = await shopApi.checkoutSummary({
      address_id: addressId.value || undefined,
      coupon_code: couponCode.value || undefined,
      shipping_method: shippingMethod.value,
    })
    summary.value = payload
    if (!addressId.value && payload.address) addressId.value = payload.address.id
    // 已选券若不再可用（例如删减商品后不满门槛），清空选择。
    if (couponCode.value && !payload.coupon?.ok) couponCode.value = ''
  } catch (err) {
    error.value = err.message
  }
}

/** 选择收货地址。 */
function chooseAddress(id) {
  addressId.value = id
  loadSummary()
}

/** 选择优惠券；点同一张表示取消。 */
function chooseCoupon(code) {
  couponCode.value = couponCode.value === code ? '' : code
  loadSummary()
}

/** 切换配送方式并重算运费。 */
function chooseShipping(value) {
  shippingMethod.value = value
  loadSummary()
}

/** 新增地址：校验必填项后写入地址簿，并自动选中。 */
async function saveAddress() {
  addressError.value = ''
  if (!newAddress.receiver.trim() || !newAddress.detail.trim()) {
    addressError.value = '请填写收货人和详细地址'
    return
  }
  if (!/^1[3-9]\d{9}$/.test(newAddress.phone.trim())) {
    addressError.value = '请填写 11 位手机号'
    return
  }
  try {
    const created = await shopApi.createAddress({ ...newAddress })
    showAddressForm.value = false
    Object.assign(newAddress, {
      receiver: '', phone: '', province: '', city: '', district: '',
      detail: '', tag: '家', is_default: false,
    })
    await loadSummary()
    addressId.value = created.id
    await loadSummary()
  } catch (err) {
    addressError.value = err.message
  }
}

/** 提交订单：成功后进入订单详情等待支付。 */
async function submit() {
  error.value = ''
  if (!addressId.value) {
    error.value = '请先选择收货地址'
    return
  }
  submitting.value = true
  try {
    const order = await checkout({
      address_id: addressId.value,
      coupon_code: couponCode.value,
      payment_method: paymentMethod.value,
      shipping_method: shippingMethod.value,
      remark: remark.value.trim(),
    })
    await refreshCart().catch(() => {})
    router.push({ name: 'order-detail', params: { id: order.id } })
  } catch (err) {
    error.value = err.message
  } finally {
    submitting.value = false
  }
}

onMounted(async () => {
  await loadSummary()
  loading.value = false
})
</script>

<template>
  <div class="xl-page">
    <div class="xl-shell">
      <nav class="xl-breadcrumb" aria-label="面包屑">
        <RouterLink to="/cart">购物车</RouterLink>
        <span aria-hidden="true">/</span>
        <span>确认订单</span>
      </nav>

      <header class="xl-page-head">
        <div>
          <p class="xl-eyebrow">CHECKOUT</p>
          <h1>确认订单</h1>
        </div>
      </header>

      <p v-if="error" class="xl-alert">{{ error }}</p>
      <div v-if="loading" class="xl-loading">正在计算订单金额…</div>

      <div v-else-if="summary" class="xl-checkout-layout">
        <div class="xl-checkout-main">
          <!-- 收货地址 -->
          <section class="xl-panel">
            <div class="xl-panel-head">
              <h2>收货地址</h2>
              <button type="button" class="xl-text-btn" @click="showAddressForm = !showAddressForm">
                {{ showAddressForm ? '收起' : '+ 新增地址' }}
              </button>
            </div>

            <div v-if="addresses.length" class="xl-address-grid">
              <button
                v-for="address in addresses"
                :key="address.id"
                type="button"
                class="xl-address-card"
                :class="{ 'is-active': address.id === addressId }"
                @click="chooseAddress(address.id)"
              >
                <span class="xl-address-tag">{{ address.tag }}</span>
                <strong>{{ address.receiver }} · {{ address.phone_masked }}</strong>
                <span>{{ address.full }}</span>
                <em v-if="address.is_default">默认</em>
              </button>
            </div>
            <p v-else class="xl-muted">还没有收货地址，请先新增一个。</p>

            <form v-if="showAddressForm" class="xl-address-form" @submit.prevent="saveAddress">
              <div class="xl-form-grid">
                <label>收货人<input v-model="newAddress.receiver" maxlength="30" required /></label>
                <label>手机号<input v-model="newAddress.phone" maxlength="11" inputmode="numeric" required /></label>
                <label>省<input v-model="newAddress.province" maxlength="30" /></label>
                <label>市<input v-model="newAddress.city" maxlength="30" /></label>
                <label>区<input v-model="newAddress.district" maxlength="30" /></label>
                <label>标签
                  <select v-model="newAddress.tag">
                    <option value="家">家</option>
                    <option value="公司">公司</option>
                    <option value="学校">学校</option>
                    <option value="其他">其他</option>
                  </select>
                </label>
              </div>
              <label class="xl-form-full">详细地址<input v-model="newAddress.detail" maxlength="120" required /></label>
              <label class="xl-check"><input v-model="newAddress.is_default" type="checkbox" /><span>设为默认地址</span></label>
              <p v-if="addressError" class="xl-alert">{{ addressError }}</p>
              <button type="submit" class="xl-btn xl-btn-primary">保存地址</button>
            </form>
          </section>

          <!-- 商品清单 -->
          <section class="xl-panel">
            <div class="xl-panel-head">
              <h2>商品清单</h2>
              <span class="xl-muted">共 {{ summary.item_count }} 件</span>
            </div>
            <div class="xl-checkout-items">
              <article v-for="item in items" :key="item.id" class="xl-checkout-item">
                <img :src="mediaUrl(item.image_url)" :alt="item.title" />
                <div>
                  <strong>{{ item.title }}</strong>
                  <span>{{ item.display_model }} · × {{ item.quantity }}</span>
                </div>
                <span class="xl-price"><strong>{{ formatPrice(item.line_total) }}</strong></span>
              </article>
            </div>
          </section>

          <!-- 配送与支付 -->
          <section class="xl-panel">
            <div class="xl-panel-head"><h2>配送方式</h2></div>
            <div class="xl-option-row">
              <button
                v-for="method in shippingMethods"
                :key="method.value"
                type="button"
                class="xl-option"
                :class="{ 'is-active': shippingMethod === method.value }"
                @click="chooseShipping(method.value)"
              >
                <strong>{{ method.label }}</strong>
                <span>{{ method.fee ? formatPrice(method.fee) : '免运费' }} · 满 {{ formatPrice(method.free_over) }} 免运费</span>
              </button>
            </div>
          </section>

          <section class="xl-panel">
            <div class="xl-panel-head"><h2>支付方式</h2></div>
            <div class="xl-option-row">
              <button
                v-for="method in paymentMethods"
                :key="method.value"
                type="button"
                class="xl-option"
                :class="{ 'is-active': paymentMethod === method.value }"
                @click="paymentMethod = method.value"
              >
                <strong>{{ method.label }}</strong>
              </button>
            </div>
            <label class="xl-form-full">
              订单备注
              <input v-model="remark" maxlength="200" placeholder="选填，例如送货时间偏好" />
            </label>
          </section>
        </div>

        <!-- 金额与提交 -->
        <aside class="xl-summary xl-checkout-summary">
          <h2>结算明细</h2>
          <div class="xl-coupon-picker">
            <p>优惠券</p>
            <div v-if="coupons.length" class="xl-coupon-list">
              <button
                v-for="coupon in coupons"
                :key="coupon.id"
                type="button"
                class="xl-coupon"
                :class="{ 'is-active': couponCode === coupon.code }"
                @click="chooseCoupon(coupon.code)"
              >
                <strong>¥{{ Math.round(coupon.amount) }}</strong>
                <span>{{ coupon.title }}</span>
                <small v-if="coupon.threshold">满 {{ formatPrice(coupon.threshold) }} 可用</small>
              </button>
            </div>
            <p v-else class="xl-muted">
              暂时没有可用优惠券，<RouterLink class="xl-text-link" to="/account?tab=coupons">去领券</RouterLink>
            </p>
          </div>

          <dl>
            <div><dt>商品小计</dt><dd>{{ formatPrice(summary.subtotal) }}</dd></div>
            <div><dt>运费</dt><dd>{{ summary.shipping_fee ? formatPrice(summary.shipping_fee) : '免运费' }}</dd></div>
            <div v-if="summary.discount"><dt>优惠</dt><dd class="xl-discount">-{{ formatPrice(summary.discount) }}</dd></div>
            <div class="xl-summary-total"><dt>应付总额</dt><dd>{{ formatPrice(summary.total) }}</dd></div>
          </dl>

          <button type="button" class="xl-btn xl-btn-primary xl-btn-block" :disabled="submitting" @click="submit">
            {{ submitting ? '正在提交…' : `提交订单 · ${formatPrice(summary.total)}` }}
          </button>
          <p class="xl-summary-hint">提交后库存为你保留 30 分钟，请在订单详情完成支付。</p>
          <p v-if="selectedAddress" class="xl-summary-hint">
            收货至：{{ selectedAddress.receiver }}，{{ selectedAddress.full }}
          </p>
        </aside>
      </div>
    </div>
  </div>
</template>
