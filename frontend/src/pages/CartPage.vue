<script setup>
// 购物车页：展示本地购物车、改数量/删除、演示结算。
// cart/cartCount/cartSubtotal 都是 demoStore 里的响应式状态，改动自动落 localStorage。
import { RouterLink, useRouter } from 'vue-router'
import { formatPrice } from '../api'
import { cart, cartCount, cartSubtotal, checkoutDemo, removeFromCart, setQuantity } from '../demoStore'
import EmptyState from '../components/EmptyState.vue'
import QuantityInput from '../components/QuantityInput.vue'

const router = useRouter()

/** 演示结算：生成一条本地订单并跳到订单页；购物车为空时不动。 */
function checkout() {
  if (checkoutDemo()) router.push('/orders')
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
        <p class="page-lead">购物车仅保存在本机浏览器；下单与支付在后续版本接入。</p>
      </div>
      <p v-if="cart.items.length" class="result-count">{{ cartCount }} 件商品</p>
    </header>

    <EmptyState
      v-if="!cart.items.length"
      title="购物车还是空的"
      description="从分类列表或商品详情页加入商品，购物车会保存在这台设备上。"
    >
      <RouterLink to="/category" class="btn">去逛逛</RouterLink>
      <RouterLink to="/" class="btn btn-ghost">返回首页</RouterLink>
    </EmptyState>

    <div v-else class="cart-layout">
      <ul class="cart-list" aria-label="购物车商品">
        <li v-for="item in cart.items" :key="item.sku_id" class="cart-item">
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
          </div>

          <div class="cart-controls">
            <QuantityInput
              :model-value="item.quantity"
              :label="`${item.model} 数量`"
              @update:model-value="setQuantity(item.sku_id, $event)"
            />
            <p class="line-total">{{ formatPrice(item.price.sale * item.quantity) }}</p>
            <button type="button" class="text-button" @click="removeFromCart(item.sku_id)">移除</button>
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
        <button type="button" class="btn btn-wide" @click="checkout">去结算（演示）</button>
        <p class="fine-print">
          演示结算不会产生真实订单或支付；价格、库存与促销均为模拟数据。
        </p>
      </aside>
    </div>
  </div>
</template>
