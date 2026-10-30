<script setup>
// 购物车页（P5）：数据来自服务端购物车，改数量/删除/清空都立即写后端。
// cart/cartCount/cartSubtotal 都是 demoStore 里的响应式状态，
// 每次接口返回后整体覆盖，页面不需要自己拼状态。
import { onMounted, ref } from 'vue'
import { RouterLink, useRouter } from 'vue-router'
import { formatPrice } from '../api'
import {
  cart,
  cartCount,
  cartSubtotal,
  checkout,
  refreshCart,
  removeFromCart,
  setQuantity,
  shopState,
} from '../demoStore'
import EmptyState from '../components/EmptyState.vue'
import QuantityInput from '../components/QuantityInput.vue'

const router = useRouter()
const submitting = ref(false) // 下单请求进行中：禁用结算按钮，防止又开一单

// 直接刷新 /cart 时 App 的首屏拉取可能还没回来；这里再拉一次保证数据最新。
onMounted(() => {
  refreshCart().catch(() => {})
})

/**
 * 结算：调用后端下单（预留库存），成功后跳到订单页。
 * 失败（库存不足、购物车为空等）把后端文案展示在摘要下方，留在本页。
 */
async function submitOrder() {
  if (submitting.value || !cart.items.length) return
  submitting.value = true
  try {
    await checkout()
    router.push('/orders')
  } catch {
    // 错误文案已写入 shopState.orderError，模板直接展示。
  } finally {
    submitting.value = false
  }
}
</script>

<template>
  <div class="page section-shell page-cart">
    <nav class="breadcrumb" aria-label="面包屑">
      <RouterLink to="/">首页</RouterLink>
      <span aria-hidden="true">/</span>
      <span aria-current="page">购物车</span>
    </nav>

    <header class="page-head">
      <div>
        <p class="eyebrow">购物车</p>
        <h1>确认你想买的型号</h1>
        <p class="page-lead">购物车保存在服务端（演示数据）；下单会预留库存，30 分钟未支付自动释放。</p>
      </div>
      <p v-if="cart.items.length" class="result-count">{{ cartCount }} 件商品</p>
    </header>

    <p v-if="shopState.cartLoading" class="state-note">正在同步购物车…</p>
    <p v-else-if="shopState.cartError" class="form-error" aria-live="polite">{{ shopState.cartError }}</p>

    <EmptyState
      v-if="!cart.items.length && !shopState.cartLoading"
      title="购物车还是空的"
      description="从分类列表、商品详情或导购结果加入商品，购物车会保存在当前演示身份下。"
    >
      <RouterLink to="/category" class="btn">去逛逛</RouterLink>
      <RouterLink to="/" class="btn btn-ghost">返回首页</RouterLink>
    </EmptyState>

    <div v-else-if="cart.items.length" class="cart-layout">
      <ul class="cart-list" aria-label="购物车商品">
        <li v-for="item in cart.items" :key="item.id" class="cart-item">
          <div class="cart-media" aria-hidden="true">
            <img v-if="item.image_url" :src="item.image_url" alt="" />
            <span v-else class="image-placeholder">图待补充</span>
          </div>

          <div class="cart-info">
            <p class="product-category">{{ item.category_name }}</p>
            <h3>
              <RouterLink :to="`/product/${item.product_id}`">{{ item.title }}</RouterLink>
            </h3>
            <p class="product-model">型号 {{ item.model }}</p>
            <p class="cart-unit">{{ formatPrice(item.price.sale) }} / 件 <span class="mock-chip">演示价</span></p>
            <p v-if="!item.in_stock" class="stock out-stock">
              可用库存不足（剩 {{ item.available_stock }} 件），请减少数量或移除
            </p>
          </div>

          <div class="cart-controls">
            <QuantityInput
              :model-value="item.quantity"
              :label="`${item.model} 数量`"
              @update:model-value="setQuantity(item.id, $event)"
            />
            <p class="line-total">{{ formatPrice(item.line_total) }}</p>
            <button type="button" class="text-button" @click="removeFromCart(item.id)">移除</button>
          </div>
        </li>
      </ul>

      <aside class="cart-summary" aria-labelledby="summary-heading">
        <h2 id="summary-heading">订单摘要</h2>
        <dl>
          <div><dt>商品件数</dt><dd>{{ cartCount }} 件</dd></div>
          <div><dt>商品小计</dt><dd>{{ formatPrice(cartSubtotal) }}</dd></div>
          <div><dt>运费</dt><dd>演示免运费</dd></div>
          <div class="summary-total"><dt>合计</dt><dd>{{ formatPrice(cartSubtotal) }}</dd></div>
        </dl>
        <button type="button" class="btn btn-wide" :disabled="submitting" @click="submitOrder">
          {{ submitting ? '正在下单…' : '下单（演示）' }}
        </button>
        <p v-if="shopState.orderError" class="form-error" aria-live="polite">{{ shopState.orderError }}</p>
        <p class="fine-print">
          下单会预留库存，点击订单页的「模拟支付」才实扣；30 分钟未支付自动取消并释放库存。
          不接真实支付，不产生资金流。
        </p>
      </aside>
    </div>
  </div>
</template>
