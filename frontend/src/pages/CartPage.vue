<script setup>
// 购物车：勾选、改数量、删除、全选与结算入口。
// 所有写操作都由后端返回最新购物车，本地状态直接覆盖，避免两套口径。
import { computed, onMounted, ref } from 'vue'
import { RouterLink, useRouter } from 'vue-router'
import { formatPrice, mediaUrl } from '../api'
import {
  cart,
  clearCart,
  refreshCart,
  removeFromCart,
  selectAll,
  setQuantity,
  setSelected,
  shopState,
} from '../demoStore'
import { isLoggedIn } from '../identity'
import EmptyState from '../components/EmptyState.vue'
import QuantityInput from '../components/QuantityInput.vue'

const router = useRouter()
const busy = ref(false)          // 批量操作进行中
const message = ref('')          // 行内提示

/** 勾选商品的合计件数。 */
const selectedCount = computed(() =>
  cart.items.filter((item) => item.selected)
    .reduce((sum, item) => sum + Number(item.quantity || 0), 0),
)
/** 勾选商品小计。 */
const selectedSubtotal = computed(() =>
  cart.items.filter((item) => item.selected)
    .reduce((sum, item) => sum + Number(item.line_total || 0), 0),
)
/** 预估运费：与后端规则一致，满 1999 免基础运费。 */
const shippingFee = computed(() => (selectedSubtotal.value >= 1999 || !selectedSubtotal.value ? 0 : 12))
/** 应付合计。 */
const total = computed(() => selectedSubtotal.value + shippingFee.value)
/** 是否存在缺货条目。 */
const hasShortage = computed(() => cart.items.some((item) => item.selected && !item.in_stock))

/** 切换单个条目勾选。 */
async function toggle(item) {
  try {
    await setSelected(item.id, !item.selected)
  } catch (err) {
    message.value = err.message
  }
}

/** 全选/全不选。 */
async function toggleAll() {
  try {
    await selectAll(!cart.all_selected)
  } catch (err) {
    message.value = err.message
  }
}

/** 改数量；0 由组件下限拦住，删除走单独按钮。 */
async function changeQuantity(item, value) {
  try {
    await setQuantity(item.id, value)
  } catch (err) {
    message.value = err.message
  }
}

/** 删除单个条目。 */
async function remove(item) {
  try {
    await removeFromCart(item.id)
  } catch (err) {
    message.value = err.message
  }
}

/** 清空购物车，二次确认避免误点。 */
async function clearAll() {
  if (!window.confirm('确定清空购物车里的全部商品吗？')) return
  busy.value = true
  try {
    await clearCart()
  } catch (err) {
    message.value = err.message
  } finally {
    busy.value = false
  }
}

/**
 * 去结算：未登录先去登录页，登录后回到结算；
 * 没有勾选商品时提示，缺货条目会由后端再次校验。
 */
function goCheckout() {
  if (!selectedCount.value) {
    message.value = '请先勾选要结算的商品'
    return
  }
  if (hasShortage.value) {
    message.value = '勾选商品中有缺货项，请调整数量或取消勾选'
    return
  }
  if (!isLoggedIn.value) {
    router.push({ name: 'login', query: { redirect: '/checkout' } })
    return
  }
  router.push({ name: 'checkout' })
}

onMounted(() => {
  refreshCart().catch(() => {})
})
</script>

<template>
  <div class="xl-page">
    <div class="xl-shell">
      <nav class="xl-breadcrumb" aria-label="面包屑">
        <RouterLink to="/">首页</RouterLink>
        <span aria-hidden="true">/</span>
        <span>购物车</span>
      </nav>

      <header class="xl-page-head">
        <div>
          <p class="xl-eyebrow">SHOPPING BAG</p>
          <h1>购物车</h1>
        </div>
        <p v-if="cart.items.length" class="xl-page-head-note">
          已选 {{ selectedCount }} 件 / 共 {{ cart.total_quantity }} 件
        </p>
      </header>

      <p v-if="shopState.cartError" class="xl-alert">{{ shopState.cartError }}</p>
      <p v-if="message" class="xl-alert">{{ message }}</p>

      <div v-if="shopState.cartLoading && !cart.items.length" class="xl-loading">正在读取购物车…</div>

      <EmptyState
        v-else-if="!cart.items.length"
        title="购物车还是空的"
        description="去挑几件喜欢的家电，加入购物车后会保存在你的账户里。"
      >
        <RouterLink class="xl-btn xl-btn-primary" to="/category">去逛逛</RouterLink>
      </EmptyState>

      <div v-else class="xl-cart-layout">
        <section class="xl-cart-list" aria-label="购物车商品">
          <div class="xl-cart-toolbar">
            <label class="xl-check">
              <input type="checkbox" :checked="cart.all_selected" @change="toggleAll" />
              <span>全选</span>
            </label>
            <button type="button" class="xl-text-btn" :disabled="busy" @click="clearAll">清空购物车</button>
          </div>

          <article v-for="item in cart.items" :key="item.id" class="xl-cart-item">
            <label class="xl-check xl-check-only">
              <input
                type="checkbox"
                :checked="item.selected"
                :aria-label="`勾选 ${item.title}`"
                @change="toggle(item)"
              />
            </label>
            <RouterLink :to="`/product/${item.product_id}`" class="xl-cart-media">
              <img :src="mediaUrl(item.image_url)" :alt="item.title" />
            </RouterLink>
            <div class="xl-cart-info">
              <RouterLink :to="`/product/${item.product_id}`" class="xl-cart-title">
                {{ item.title }}
              </RouterLink>
              <p class="xl-cart-spec">{{ item.display_model }} · {{ item.category_name }}</p>
              <p v-if="!item.in_stock" class="xl-cart-warning">
                库存不足，当前仅剩 {{ item.available_stock }} 件
              </p>
              <div class="xl-cart-controls">
                <QuantityInput
                  :model-value="item.quantity"
                  :max="Math.max(1, Math.min(99, item.available_stock || 1))"
                  :label="`${item.title} 数量`"
                  @update:model-value="(value) => changeQuantity(item, value)"
                />
                <button type="button" class="xl-text-btn" @click="remove(item)">删除</button>
              </div>
            </div>
            <div class="xl-cart-price">
              <strong>{{ formatPrice(item.line_total) }}</strong>
              <span>{{ formatPrice(item.price.sale) }} / 件</span>
            </div>
          </article>
        </section>

        <aside class="xl-summary" aria-label="结算摘要">
          <h2>订单摘要</h2>
          <dl>
            <div><dt>已选商品</dt><dd>{{ selectedCount }} 件</dd></div>
            <div><dt>商品小计</dt><dd>{{ formatPrice(selectedSubtotal) }}</dd></div>
            <div>
              <dt>运费</dt>
              <dd>{{ shippingFee ? formatPrice(shippingFee) : '免运费' }}</dd>
            </div>
            <div class="xl-summary-total"><dt>合计</dt><dd>{{ formatPrice(total) }}</dd></div>
          </dl>
          <p class="xl-summary-hint">满 ¥1,999 免基础运费，优惠券可在结算页选择。</p>
          <button type="button" class="xl-btn xl-btn-primary xl-btn-block" @click="goCheckout">
            去结算
          </button>
          <RouterLink class="xl-summary-back" to="/category">继续购物</RouterLink>
        </aside>
      </div>
    </div>
  </div>
</template>
