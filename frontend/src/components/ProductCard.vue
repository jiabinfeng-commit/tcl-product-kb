<script setup>
// 列表/首页共用的商品卡片。
// 版式：图片在上、信息在下——用户先看图选品，再读型号与价格。
// 只接收一个 product 对象（store._sku_dict 的结构），不自己发请求。
import { ref } from 'vue'
import { RouterLink } from 'vue-router'
import { formatCount, formatPrice, mediaUrl } from '../api'
import { addToCart } from '../demoStore'

const props = defineProps({
  product: { type: Object, required: true }, // 单个 SKU：价格、库存、型号、评分、图
  badgeText: { type: String, default: '' },  // 覆盖默认角标（如「5.9 折」）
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

/**
 * 卡片角标只放促销信息：由调用方传入（首页「限时优惠」传折扣）。
 * 商品自带的 tags 里多是「风冷无霜」这类卖点，逐卡重复反而成了噪音，
 * 因此不再回退到 tags；没有促销就返回空串、不渲染角标。
 */
function badge(product) {
  return props.badgeText || ''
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
      <span v-if="badge(product)" class="xl-card-badge">{{ badge(product) }}</span>
      <span v-if="!product.stock?.in_stock" class="xl-card-soldout">暂时缺货</span>
    </RouterLink>

    <div class="xl-card-body">
      <p class="xl-card-kicker">{{ product.category_name }} · {{ product.display_model }}</p>
      <h3 class="xl-card-title">
        <RouterLink :to="`/product/${product.product_id}`">{{ product.title }}</RouterLink>
      </h3>

      <!-- 副标题常为空：有才占位，没有时用最小高度保持整行卡片等高。 -->
      <p class="xl-card-sub">{{ product.subtitle || '' }}</p>

      <div class="xl-card-meta">
        <span class="xl-stars" aria-hidden="true">★ {{ Number(product.rating || 0).toFixed(1) }}</span>
        <span>{{ formatCount(product.review_count) }} 条评价</span>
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
