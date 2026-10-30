<script setup>
// 列表/首页共用的商品卡片。
// 只接收一个 product 对象（store._sku_dict 的结构），不自己发请求。
import { ref } from 'vue'
import { RouterLink } from 'vue-router'
import { formatCount, formatPrice, mediaUrl } from '../api'
import { addToCart } from '../demoStore'

const props = defineProps({
  product: { type: Object, required: true }, // 单个 SKU：价格、库存、型号、评分、图
})

const added = ref(false)  // 「已加入」按钮反馈
const imageOk = ref(true) // 图片加载失败时回退到占位图
let timer = null          // 反馈文案复位定时器

/** 加入购物车（1 件）：缺货不可加；成功后按钮显示 1.6 秒「已加入」。 */
function add() {
  if (!props.product.stock?.in_stock) return
  addToCart(props.product, 1)
    .then(() => {
      added.value = true
      window.clearTimeout(timer)
      timer = window.setTimeout(() => {
        added.value = false
      }, 1600)
    })
    .catch(() => {})
}

/** 卡片角标：优先展示第一个营销标签，没有则显示自营。 */
function badge(product) {
  return product.tags?.[0] || '星澜自营'
}
</script>

<template>
  <article class="xl-card">
    <RouterLink
      :to="`/product/${product.product_id}`"
      class="xl-card-media"
      tabindex="-1"
      aria-hidden="true"
    >
      <img
        v-if="product.image_url && imageOk"
        :src="mediaUrl(product.image_url)"
        :alt="`${product.title} 商品图`"
        loading="lazy"
        @error="imageOk = false"
      />
      <span v-else class="xl-image-fallback">星澜精选</span>
      <span class="xl-card-badge">{{ badge(product) }}</span>
      <span v-if="!product.stock?.in_stock" class="xl-card-soldout">暂时缺货</span>
    </RouterLink>

    <div class="xl-card-body">
      <p class="xl-card-kicker">{{ product.category_name }} · {{ product.display_model }}</p>
      <h3 class="xl-card-title">
        <RouterLink :to="`/product/${product.product_id}`">{{ product.title }}</RouterLink>
      </h3>
      <p class="xl-card-sub">{{ product.subtitle || '星澜严选 · 整机质保' }}</p>

      <div class="xl-card-meta">
        <span class="xl-stars" aria-hidden="true">★ {{ Number(product.rating || 0).toFixed(1) }}</span>
        <span>{{ formatCount(product.review_count) }} 条评价</span>
        <span>已售 {{ formatCount(product.sales_count) }}</span>
      </div>

      <div class="xl-card-foot">
        <p class="xl-price">
          <strong>{{ formatPrice(product.price.sale) }}</strong>
          <s v-if="product.price.list > product.price.sale">{{ formatPrice(product.price.list) }}</s>
        </p>
        <button
          type="button"
          class="xl-add-btn"
          :disabled="!product.stock?.in_stock"
          :aria-label="`把${product.title}加入购物车`"
          @click="add"
        >
          {{ added ? '已加入' : '+ 购物车' }}
        </button>
      </div>
    </div>
  </article>
</template>
