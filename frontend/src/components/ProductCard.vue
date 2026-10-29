<script setup>
// 列表/首页共用的商品卡片。
// 只接收一个 product 对象（store._sku_dict 的结构），不自己发请求。
import { ref } from 'vue'
import { RouterLink } from 'vue-router'
import { formatPrice, mediaUrl } from '../api'
import { addToCart } from '../demoStore'

const props = defineProps({
  product: { type: Object, required: true }, // 单个 SKU：价格、库存、型号、图
})

const added = ref(false)  // 「已加入」按钮反馈
const imageOk = ref(true) // 图片加载失败时回退到占位图
let timer = null          // 反馈文案复位定时器

/** 加入购物车（1 件）：缺货不可加；成功后按钮显示 1.6 秒「已加入」。 */
function add() {
  if (!props.product.stock.in_stock) return
  addToCart(props.product, 1)
  added.value = true
  window.clearTimeout(timer)
  timer = window.setTimeout(() => {
    added.value = false
  }, 1600)
}
</script>

<template>
  <article class="product-card">
    <RouterLink :to="`/product/${product.product_id}`" class="product-media" tabindex="-1" aria-hidden="true">
      <img
        v-if="product.image_url && imageOk"
        :src="mediaUrl(product.image_url)"
        :alt="`${product.title} 商品图`"
        loading="lazy"
        @error="imageOk = false"
      />
      <span v-else class="image-placeholder">
        <svg viewBox="0 0 48 48" aria-hidden="true">
          <rect x="9" y="12" width="30" height="24" rx="3" />
          <path d="M9 20h30M17 28h8" />
        </svg>
        <span>商品图待补充</span>
      </span>
      <span class="mock-ribbon">演示价</span>
    </RouterLink>

    <div class="product-body">
      <p class="product-category">{{ product.category_name }}</p>
      <h3 class="product-title">
        <RouterLink :to="`/product/${product.product_id}`">{{ product.title }}</RouterLink>
      </h3>
      <p class="product-model">型号 {{ product.model }}</p>

      <p class="price-line">
        <strong class="price-now">{{ formatPrice(product.price.sale) }}</strong>
        <s v-if="product.price.list > product.price.sale" class="price-list">
          {{ formatPrice(product.price.list) }}
        </s>
      </p>

      <div class="product-footer">
        <span class="stock" :class="product.stock.in_stock ? 'in-stock' : 'out-stock'">
          {{ product.stock.in_stock ? '现货' : '暂时缺货' }}
        </span>
        <button
          type="button"
          class="btn btn-small"
          :disabled="!product.stock.in_stock"
          @click="add"
        >
          {{ added ? '已加入' : '加入购物车' }}
        </button>
      </div>
      <p class="card-note" aria-live="polite">
        <span v-if="added">已加入购物车，可继续浏览或前往购物车结算。</span>
        <span v-else>价格与库存为演示数据。</span>
      </p>
    </div>
  </article>
</template>
