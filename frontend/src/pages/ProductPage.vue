<script setup>
// 商品详情页：画廊、价格与促销、加购/立即购买、收藏、参数出处与评价。
import { computed, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import { formatCount, formatDate, formatPrice, mediaUrl, shopApi } from '../api'
import { addToCart } from '../demoStore'
import { isLoggedIn } from '../identity'
import ProductCard from '../components/ProductCard.vue'
import QuantityInput from '../components/QuantityInput.vue'
import EmptyState from '../components/EmptyState.vue'

const props = defineProps({
  id: { type: [String, Number], required: true }, // 路由里的商品 id
})

const route = useRoute()
const router = useRouter()

const detail = ref(null)        // 商品详情
const loading = ref(true)       // 加载中
const error = ref('')           // 错误文案
const quantity = ref(1)         // 购买数量
const activeImage = ref(0)      // 当前画廊图
const tab = ref('detail')       // 详情页签：detail / specs / reviews
const adding = ref(false)       // 加购请求中
const feedback = ref('')        // 加购/收藏反馈
const favorite = ref(false)     // 是否已收藏
const reviews = ref([])         // 评价列表
const reviewTotal = ref(0)      // 评价总数
const reviewPage = ref(1)       // 当前评价页
const reviewRating = ref(null)  // 星级筛选
const reviewLoading = ref(false)

const sku = computed(() => detail.value?.sku || {})
const content = computed(() => detail.value?.content || {})
const knowledge = computed(() => detail.value?.product || {})
const summary = computed(() => detail.value?.review_summary || {})
const services = computed(() => content.value.service_tags || [])
const gallery = computed(() => {
  const images = [content.value.main_image, ...(content.value.gallery || [])]
    .filter(Boolean)
  return [...new Set(images)]
})
const inStock = computed(() => Boolean(sku.value.stock?.in_stock))
const ratingStars = computed(() => Number(summary.value.rating || 0).toFixed(1))
const hasMoreReviews = computed(() => reviews.value.length < reviewTotal.value)

/** 切换画廊图。 */
function pickImage(index) {
  activeImage.value = index
}

/** 收藏/取消收藏；未登录跳登录页。 */
async function toggleFavorite() {
  if (!isLoggedIn.value) {
    router.push({ name: 'login', query: { redirect: route.fullPath } })
    return
  }
  try {
    const result = await shopApi.toggleFavorite(props.id)
    favorite.value = Boolean(result.favorited)
    feedback.value = favorite.value ? '已加入收藏' : '已取消收藏'
  } catch (err) {
    feedback.value = err.message
  }
}

/** 加入购物车；超过库存时后端会返回明确提示。 */
async function add(goCheckout = false) {
  if (!inStock.value) return
  adding.value = true
  feedback.value = ''
  try {
    await addToCart(sku.value, quantity.value)
    feedback.value = '已加入购物车'
    if (goCheckout) {
      router.push({ name: 'checkout' })
    }
  } catch (err) {
    feedback.value = err.message
  } finally {
    adding.value = false
  }
}

/** 立即购买：未登录先登录，登录后加购并进入结算。 */
function buyNow() {
  if (!isLoggedIn.value) {
    router.push({ name: 'login', query: { redirect: route.fullPath } })
    return
  }
  add(true)
}

/** 加载评价；切换星级或翻页时复用。 */
async function loadReviews(reset = true) {
  reviewLoading.value = true
  try {
    if (reset) reviewPage.value = 1
    const payload = await shopApi.reviews(props.id, reviewPage.value, 6, reviewRating.value)
    reviews.value = reset ? payload.items : [...reviews.value, ...payload.items]
    reviewTotal.value = payload.total
  } catch (err) {
    feedback.value = err.message
  } finally {
    reviewLoading.value = false
  }
}

/** 切换评价星级：清空列表重新拉。 */
function filterReviews(score) {
  reviewRating.value = score
  loadReviews(true)
}

/** 评价加载更多。 */
function moreReviews() {
  reviewPage.value += 1
  loadReviews(false)
}

/**
 * 加载商品详情。详情里已带首页所需内容与相关推荐，
 * 评价单独分页请求；收藏状态只在登录时查询。
 */
async function load() {
  loading.value = true
  error.value = ''
  activeImage.value = 0
  try {
    detail.value = await shopApi.product(props.id)
    quantity.value = 1
    await loadReviews(true)
    if (isLoggedIn.value) {
      const favorites = await shopApi.favorites().catch(() => ({ products: [] }))
      favorite.value = (favorites.products || []).some(
        (item) => String(item.product_id) === String(props.id),
      )
    }
  } catch (err) {
    error.value = err.message
  } finally {
    loading.value = false
  }
}

watch(() => props.id, load, { immediate: true })
</script>

<template>
  <div class="xl-page">
    <div v-if="loading" class="xl-shell xl-loading">正在加载商品详情…</div>

    <div v-else-if="error" class="xl-shell xl-error-box">
      <p>{{ error }}</p>
      <RouterLink class="xl-btn" to="/category">去逛逛其他商品</RouterLink>
    </div>

    <template v-else>
      <div class="xl-shell">
        <nav class="xl-breadcrumb" aria-label="面包屑">
          <RouterLink to="/">首页</RouterLink>
          <span aria-hidden="true">/</span>
          <RouterLink :to="`/category/${sku.category_id}`">{{ sku.category_name }}</RouterLink>
          <span aria-hidden="true">/</span>
          <span>{{ content.display_model || sku.model }}</span>
        </nav>
      </div>

      <!-- 商品主信息 -->
      <section class="xl-shell xl-detail">
        <div class="xl-gallery">
          <div class="xl-gallery-main">
            <img
              :src="mediaUrl(gallery[activeImage])"
              :alt="`${sku.title} 商品图`"
            />
            <span v-if="content.tags?.length" class="xl-gallery-tag">{{ content.tags[0] }}</span>
          </div>
          <div class="xl-gallery-thumbs" role="tablist" aria-label="商品图片">
            <button
              v-for="(image, index) in gallery"
              :key="image"
              type="button"
              role="tab"
              :aria-selected="index === activeImage"
              :class="{ 'is-active': index === activeImage }"
              @click="pickImage(index)"
            >
              <img :src="mediaUrl(image)" :alt="`商品图 ${index + 1}`" />
            </button>
          </div>
        </div>

        <div class="xl-detail-info">
          <p class="xl-detail-brand">星澜自营 · {{ content.display_model }}</p>
          <h1>{{ sku.title }}</h1>
          <p class="xl-detail-sub">{{ content.subtitle }}</p>

          <div class="xl-detail-meta">
            <span class="xl-stars">★ {{ ratingStars }}</span>
            <span>{{ summary.total || 0 }} 条评价</span>
            <span>已售 {{ formatCount(sku.sales_count) }}</span>
            <span v-if="sku.sku_code">商品编号 {{ sku.sku_code }}</span>
          </div>

          <div class="xl-price-box">
            <div class="xl-price-box-row">
              <span class="xl-price-label">星澜价</span>
              <strong class="xl-price-big">{{ formatPrice(sku.price?.sale) }}</strong>
              <s v-if="sku.price?.list > sku.price?.sale" class="xl-price-list">
                {{ formatPrice(sku.price.list) }}
              </s>
            </div>
            <div class="xl-promo-list">
              <span v-for="promo in detail.promotions" :key="promo.code" class="xl-promo-chip">
                {{ promo.title }}
              </span>
              <span class="xl-promo-chip">满 ¥1,999 免基础运费</span>
            </div>
          </div>

          <dl class="xl-service-line">
            <div><dt>配送</dt><dd>全国大部分地区 48 小时内发货，大家电送装一体</dd></div>
            <div><dt>保障</dt><dd>{{ content.warranty || '整机三年质保' }} · 7 天无理由退货</dd></div>
            <div><dt>服务</dt><dd>{{ services.join(' · ') || '全国联保 · 以旧换新' }}</dd></div>
          </dl>

          <div class="xl-buy-row">
            <div class="xl-buy-qty">
              <span>数量</span>
              <QuantityInput v-model="quantity" label="购买数量" />
              <span class="xl-stock-note" :class="{ 'is-out': !inStock }">
                {{ inStock ? `现货，可售 ${sku.stock.available} 件` : '暂时缺货' }}
              </span>
            </div>
            <div class="xl-buy-actions">
              <button
                type="button"
                class="xl-btn xl-btn-ghost"
                :disabled="!inStock || adding"
                @click="add(false)"
              >
                {{ adding ? '加入中…' : '加入购物车' }}
              </button>
              <button type="button" class="xl-btn xl-btn-primary" :disabled="!inStock" @click="buyNow">
                立即购买
              </button>
              <button
                type="button"
                class="xl-fav-btn"
                :class="{ 'is-active': favorite }"
                :aria-pressed="favorite"
                @click="toggleFavorite"
              >
                {{ favorite ? '♥ 已收藏' : '♡ 收藏' }}
              </button>
            </div>
            <p v-if="feedback" class="xl-inline-feedback" aria-live="polite">{{ feedback }}</p>
          </div>
        </div>
      </section>

      <!-- 详情 / 参数 / 评价 -->
      <section class="xl-shell xl-detail-tabs">
        <div class="xl-tabs" role="tablist" aria-label="商品信息">
          <button type="button" role="tab" :aria-selected="tab === 'detail'" :class="{ 'is-active': tab === 'detail' }" @click="tab = 'detail'">商品详情</button>
          <button type="button" role="tab" :aria-selected="tab === 'specs'" :class="{ 'is-active': tab === 'specs' }" @click="tab = 'specs'">规格参数</button>
          <button type="button" role="tab" :aria-selected="tab === 'reviews'" :class="{ 'is-active': tab === 'reviews' }" @click="tab = 'reviews'">用户评价 {{ summary.total || 0 }}</button>
        </div>

        <div v-if="tab === 'detail'" class="xl-detail-panel">
          <div class="xl-selling-points">
            <article v-for="point in content.selling_points" :key="point.title">
              <strong>{{ point.title }}</strong>
              <p>{{ point.text }}</p>
            </article>
          </div>
          <p v-if="content.description" class="xl-description">{{ content.description }}</p>

          <h3 class="xl-subhead">核心参数</h3>
          <div class="xl-highlight-grid">
            <div v-for="item in content.highlights" :key="item.label">
              <span>{{ item.label }}</span>
              <strong>{{ item.value }}</strong>
            </div>
          </div>

          <h3 class="xl-subhead">服务承诺</h3>
          <div class="xl-service-tags">
            <span v-for="service in services" :key="service">{{ service }}</span>
          </div>
        </div>

        <div v-else-if="tab === 'specs'" class="xl-detail-panel">
          <table class="xl-spec-table">
            <thead>
              <tr><th>参数</th><th>数值</th><th>出处</th></tr>
            </thead>
            <tbody>
              <tr v-for="param in knowledge.parameters" :key="param.key">
                <th scope="row">{{ param.name }}</th>
                <td>{{ param.value }}</td>
                <td>
                  <a v-if="param.open_url" :href="param.open_url" target="_blank" rel="noreferrer">
                    {{ param.doc_title || '产品资料' }}{{ param.page ? ` · 第 ${param.page} 页` : '' }}
                  </a>
                  <span v-else>产品资料</span>
                </td>
              </tr>
              <tr v-if="!knowledge.parameters?.length">
                <td colspan="3">该型号暂未收录更细的参数，页面展示值来自型号推导。</td>
              </tr>
            </tbody>
          </table>
        </div>

        <div v-else class="xl-detail-panel">
          <div class="xl-review-summary">
            <div class="xl-review-score">
              <strong>{{ ratingStars }}</strong>
              <span class="xl-stars">★★★★★</span>
              <small>{{ summary.total || 0 }} 条评价 · 好评率 {{ summary.positive_rate || 0 }}%</small>
            </div>
            <div class="xl-review-dist">
              <button
                v-for="score in [5, 4, 3, 2, 1]"
                :key="score"
                type="button"
                :class="{ 'is-active': reviewRating === score }"
                @click="filterReviews(score)"
              >
                {{ score }} 星
                <span>{{ summary.distribution?.[String(score)] || 0 }}</span>
              </button>
              <button type="button" :class="{ 'is-active': reviewRating === null }" @click="filterReviews(null)">
                全部
              </button>
            </div>
          </div>

          <article v-for="review in reviews" :key="review.id" class="xl-review-item">
            <header>
              <span class="xl-review-author">{{ review.author }}</span>
              <span class="xl-stars">{{ '★'.repeat(review.rating) }}</span>
              <time>{{ formatDate(review.created_at) }}</time>
            </header>
            <p>{{ review.content }}</p>
            <div v-if="review.reply" class="xl-review-reply">
              <strong>星澜客服回复：</strong>{{ review.reply }}
            </div>
          </article>

          <EmptyState v-if="!reviewLoading && !reviews.length" title="这个筛选下还没有评价" description="看看其他星级的评价，或者稍后再来。" />
          <div v-if="hasMoreReviews" class="xl-load-more">
            <button type="button" class="xl-btn xl-btn-ghost" :disabled="reviewLoading" @click="moreReviews">
              {{ reviewLoading ? '加载中…' : '加载更多评价' }}
            </button>
          </div>
        </div>
      </section>

      <!-- 相关推荐 -->
      <section v-if="detail.related?.length" class="xl-shell xl-section">
        <div class="xl-section-head">
          <div>
            <p class="xl-eyebrow">YOU MAY ALSO LIKE</p>
            <h2>看了又看</h2>
          </div>
        </div>
        <div class="xl-product-grid xl-product-grid-4">
          <ProductCard v-for="item in detail.related" :key="item.product_id" :product="item" />
        </div>
      </section>
    </template>
  </div>
</template>
