<script setup>
// 个人中心：资料、收货地址、优惠券与收藏。
// 页签通过 ?tab= 同步，App 头部的「收藏 / 优惠券」可以直接落到对应页签。
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import { formatPrice, mediaUrl, shopApi } from '../api'
import { authUser, clearAuth, setAuth } from '../identity'
import ProductCard from '../components/ProductCard.vue'
import EmptyState from '../components/EmptyState.vue'

const route = useRoute()
const router = useRouter()

const TABS = [
  { key: 'profile', label: '个人资料' },
  { key: 'addresses', label: '收货地址' },
  { key: 'coupons', label: '优惠券' },
  { key: 'favorites', label: '我的收藏' },
]

const activeTab = ref('profile')
const loading = ref(true)
const message = ref('')
const error = ref('')

const profile = reactive({ nickname: '', avatar_seed: '' })
const addresses = ref([])
const availableCoupons = ref([])
const myCoupons = ref([])
const favorites = ref([])

/** 地址表单：editingId 非空表示编辑已有地址。 */
const addressForm = reactive({
  id: null,
  receiver: '',
  phone: '',
  province: '',
  city: '',
  district: '',
  detail: '',
  tag: '家',
  is_default: false,
})
const showAddressForm = ref(false)

/** 会员首字母：昵称或手机号第一位，用于头像色块。 */
const avatarLetter = computed(() => (authUser.value?.nickname || '星').slice(0, 1))

/** 切换页签：同步到 URL，便于刷新后停留。 */
function selectTab(key) {
  activeTab.value = key
  router.replace({ name: 'account', query: { ...route.query, tab: key } })
}

/** 读取当前用户资料并回填表单。 */
async function loadProfile() {
  const me = await shopApi.me()
  if (me.user) {
    // 令牌不变，只刷新用户对象（昵称/积分可能已变化）。
    const stored = window.localStorage.getItem('xl.shop.token.v1') || ''
    if (stored) setAuth(stored, me.user)
    profile.nickname = me.user.nickname || ''
    profile.avatar_seed = me.user.avatar_seed || ''
  }
}

/** 保存资料。 */
async function saveProfile() {
  message.value = ''
  error.value = ''
  try {
    const updated = await shopApi.updateProfile({
      nickname: profile.nickname.trim(),
      avatar_seed: profile.avatar_seed.trim(),
    })
    const stored = window.localStorage.getItem('xl.shop.token.v1') || ''
    setAuth(stored, updated)
    message.value = '资料已更新'
  } catch (err) {
    error.value = err.message
  }
}

/** 读取地址簿。 */
async function loadAddresses() {
  const data = await shopApi.addresses()
  addresses.value = data.addresses || []
}

/** 打开新增地址表单。 */
function newAddress() {
  Object.assign(addressForm, {
    id: null, receiver: '', phone: '', province: '', city: '', district: '',
    detail: '', tag: '家', is_default: false,
  })
  showAddressForm.value = true
}

/** 打开编辑地址表单。 */
function editAddress(address) {
  Object.assign(addressForm, address)
  showAddressForm.value = true
}

/** 保存新增/编辑地址。 */
async function saveAddress() {
  message.value = ''
  error.value = ''
  if (!addressForm.receiver.trim() || !addressForm.detail.trim()) {
    error.value = '请填写收货人和详细地址'
    return
  }
  if (!/^1[3-9]\d{9}$/.test(addressForm.phone.trim())) {
    error.value = '请填写 11 位手机号'
    return
  }
  const payload = {
    receiver: addressForm.receiver.trim(),
    phone: addressForm.phone.trim(),
    province: addressForm.province.trim(),
    city: addressForm.city.trim(),
    district: addressForm.district.trim(),
    detail: addressForm.detail.trim(),
    tag: addressForm.tag,
    is_default: addressForm.is_default,
  }
  try {
    if (addressForm.id) await shopApi.updateAddress(addressForm.id, payload)
    else await shopApi.createAddress(payload)
    showAddressForm.value = false
    message.value = '地址已保存'
    await loadAddresses()
  } catch (err) {
    error.value = err.message
  }
}

/** 删除地址。 */
async function removeAddress(address) {
  if (!window.confirm(`删除「${address.receiver}」的这个地址吗？`)) return
  try {
    const data = await shopApi.deleteAddress(address.id)
    addresses.value = data.addresses || []
  } catch (err) {
    error.value = err.message
  }
}

/** 读取优惠券：可领取 + 我的卡包。 */
async function loadCoupons() {
  const data = await shopApi.coupons()
  availableCoupons.value = data.available || []
  myCoupons.value = data.mine || []
}

/** 领取优惠券。 */
async function claim(coupon) {
  message.value = ''
  error.value = ''
  try {
    await shopApi.claimCoupon(coupon.code)
    message.value = '领取成功，可在结算页使用'
    await loadCoupons()
  } catch (err) {
    error.value = err.message
  }
}

/** 读取收藏商品。 */
async function loadFavorites() {
  const data = await shopApi.favorites()
  favorites.value = data.products || []
}

/** 取消收藏。 */
async function unfavorite(product) {
  try {
    await shopApi.toggleFavorite(product.product_id)
    await loadFavorites()
  } catch (err) {
    error.value = err.message
  }
}

/** 优惠券状态文案。 */
function couponStatus(coupon) {
  return { unused: '未使用', used: '已使用', expired: '已过期' }[coupon.status] || coupon.status
}

/** 退出登录。 */
async function logout() {
  await shopApi.logout().catch(() => {})
  clearAuth()
  router.push({ name: 'home' })
}

/** 按当前页签加载数据。 */
async function loadTab(tab) {
  loading.value = true
  error.value = ''
  try {
    if (tab === 'profile') await loadProfile()
    if (tab === 'addresses') await loadAddresses()
    if (tab === 'coupons') await loadCoupons()
    if (tab === 'favorites') await loadFavorites()
  } catch (err) {
    error.value = err.message
  } finally {
    loading.value = false
  }
}

onMounted(() => {
  const tab = String(route.query.tab || 'profile')
  activeTab.value = TABS.some((item) => item.key === tab) ? tab : 'profile'
  loadTab(activeTab.value)
})

watch(() => route.query.tab, (tab) => {
  const key = TABS.some((item) => item.key === tab) ? tab : 'profile'
  if (key === activeTab.value) return
  activeTab.value = key
  loadTab(key)
})
</script>

<template>
  <div class="xl-page">
    <div class="xl-shell">
      <nav class="xl-breadcrumb" aria-label="面包屑">
        <RouterLink to="/">首页</RouterLink>
        <span aria-hidden="true">/</span>
        <span>个人中心</span>
      </nav>

      <section class="xl-account-hero">
        <span class="xl-avatar" aria-hidden="true">{{ avatarLetter }}</span>
        <div class="xl-account-info">
          <h1>{{ authUser?.nickname || '星澜用户' }}</h1>
          <p>{{ authUser?.member_level }} · 积分 {{ authUser?.points || 0 }} · {{ authUser?.phone_masked }}</p>
        </div>
        <button type="button" class="xl-btn xl-btn-ghost xl-btn-small" @click="logout">退出登录</button>
      </section>

      <div class="xl-account-layout">
        <nav class="xl-account-nav" aria-label="个人中心导航">
          <button
            v-for="tab in TABS"
            :key="tab.key"
            type="button"
            :class="{ 'is-active': activeTab === tab.key }"
            @click="selectTab(tab.key)"
          >
            {{ tab.label }}
          </button>
          <RouterLink to="/orders">我的订单</RouterLink>
        </nav>

        <div class="xl-account-main">
          <p v-if="message" class="xl-alert xl-alert-ok">{{ message }}</p>
          <p v-if="error" class="xl-alert">{{ error }}</p>
          <div v-if="loading" class="xl-loading">正在加载…</div>

          <!-- 个人资料 -->
          <section v-else-if="activeTab === 'profile'" class="xl-panel">
            <div class="xl-panel-head"><h2>个人资料</h2></div>
            <form class="xl-auth-form" @submit.prevent="saveProfile">
              <label>昵称<input v-model="profile.nickname" maxlength="20" /></label>
              <label>头像色块种子<input v-model="profile.avatar_seed" maxlength="20" placeholder="任意短词，用于生成头像配色" /></label>
              <label>手机号<input :value="authUser?.phone_masked" disabled /></label>
              <button type="submit" class="xl-btn xl-btn-primary">保存修改</button>
            </form>
          </section>

          <!-- 地址簿 -->
          <section v-else-if="activeTab === 'addresses'" class="xl-panel">
            <div class="xl-panel-head">
              <h2>收货地址</h2>
              <button type="button" class="xl-text-btn" @click="newAddress">+ 新增地址</button>
            </div>
            <div v-if="addresses.length" class="xl-address-grid">
              <article v-for="address in addresses" :key="address.id" class="xl-address-card">
                <span class="xl-address-tag">{{ address.tag }}</span>
                <strong>{{ address.receiver }} · {{ address.phone_masked }}</strong>
                <span>{{ address.full }}</span>
                <em v-if="address.is_default">默认</em>
                <div class="xl-address-actions">
                  <button type="button" class="xl-text-btn" @click="editAddress(address)">编辑</button>
                  <button type="button" class="xl-text-btn" @click="removeAddress(address)">删除</button>
                </div>
              </article>
            </div>
            <p v-else class="xl-muted">还没有收货地址，新增一个，下单时可以直接选择。</p>

            <form v-if="showAddressForm" class="xl-address-form" @submit.prevent="saveAddress">
              <div class="xl-form-grid">
                <label>收货人<input v-model="addressForm.receiver" maxlength="30" required /></label>
                <label>手机号<input v-model="addressForm.phone" maxlength="11" inputmode="numeric" required /></label>
                <label>省<input v-model="addressForm.province" maxlength="30" /></label>
                <label>市<input v-model="addressForm.city" maxlength="30" /></label>
                <label>区<input v-model="addressForm.district" maxlength="30" /></label>
                <label>标签
                  <select v-model="addressForm.tag">
                    <option value="家">家</option>
                    <option value="公司">公司</option>
                    <option value="学校">学校</option>
                    <option value="其他">其他</option>
                  </select>
                </label>
              </div>
              <label class="xl-form-full">详细地址<input v-model="addressForm.detail" maxlength="120" required /></label>
              <label class="xl-check"><input v-model="addressForm.is_default" type="checkbox" /><span>设为默认地址</span></label>
              <div class="xl-form-actions">
                <button type="submit" class="xl-btn xl-btn-primary">保存</button>
                <button type="button" class="xl-btn xl-btn-ghost" @click="showAddressForm = false">取消</button>
              </div>
            </form>
          </section>

          <!-- 优惠券 -->
          <section v-else-if="activeTab === 'coupons'" class="xl-panel">
            <div class="xl-panel-head"><h2>领取优惠券</h2></div>
            <div v-if="availableCoupons.length" class="xl-coupon-grid">
              <article v-for="coupon in availableCoupons" :key="coupon.code" class="xl-coupon-card">
                <div>
                  <strong>¥{{ Math.round(coupon.amount) }}</strong>
                  <span>{{ coupon.title }}</span>
                  <small v-if="coupon.threshold">满 {{ formatPrice(coupon.threshold) }} 可用</small>
                </div>
                <button type="button" class="xl-btn xl-btn-small" :disabled="coupon.claimed" @click="claim(coupon)">
                  {{ coupon.claimed ? '已领取' : '领取' }}
                </button>
              </article>
            </div>
            <p v-else class="xl-muted">暂时没有可领取的优惠券。</p>

            <div class="xl-panel-head"><h2>我的卡包</h2></div>
            <div v-if="myCoupons.length" class="xl-coupon-grid">
              <article
                v-for="coupon in myCoupons"
                :key="coupon.id"
                class="xl-coupon-card"
                :class="{ 'is-used': coupon.status !== 'unused' }"
              >
                <div>
                  <strong>¥{{ Math.round(coupon.amount) }}</strong>
                  <span>{{ coupon.title }}</span>
                  <small>{{ couponStatus(coupon) }}</small>
                </div>
                <RouterLink v-if="coupon.status === 'unused'" class="xl-text-link" to="/cart">去使用</RouterLink>
              </article>
            </div>
            <p v-else class="xl-muted">卡包还是空的，先领一张优惠券吧。</p>
          </section>

          <!-- 收藏 -->
          <section v-else class="xl-panel">
            <div class="xl-panel-head"><h2>我的收藏</h2></div>
            <div v-if="favorites.length" class="xl-product-grid xl-product-grid-3">
              <div v-for="product in favorites" :key="product.product_id" class="xl-favorite-wrap">
                <ProductCard :product="product" />
                <button type="button" class="xl-favorite-remove" @click="unfavorite(product)">取消收藏</button>
              </div>
            </div>
            <EmptyState
              v-else
              title="还没有收藏商品"
              description="浏览商品时点一下「收藏」，方便下次回来看看。"
            >
              <RouterLink class="xl-btn xl-btn-primary" to="/category">去逛逛</RouterLink>
            </EmptyState>
          </section>
        </div>
      </div>
    </div>
  </div>
</template>
