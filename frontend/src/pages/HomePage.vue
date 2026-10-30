<script setup>
// 首页：横幅、品类入口、限时优惠、精选推荐、口碑与新品。
// 数据全部来自 GET /api/shop/home，页面只负责布局与交互。
import { computed, onMounted, ref } from 'vue'
import { RouterLink } from 'vue-router'
import { formatPrice, mediaUrl, shopApi } from '../api'
import ProductCard from '../components/ProductCard.vue'

const feed = ref(null)          // 首页聚合数据
const loading = ref(true)       // 首次加载中
const error = ref('')           // 加载失败文案
const bannerIndex = ref(0)      // 当前横幅

/** 当前横幅对象；数据未到时返回空对象，模板用可选链兜底。 */
const banner = computed(() => feed.value?.banners?.[bannerIndex.value] || {})

/**
 * 首屏右侧的产品渲染图：优先跟随横幅轮播切换，
 * 精选数据不足时退回第一张，避免出现空白画布。
 */
const heroProduct = computed(
  () => feed.value?.featured?.[bannerIndex.value] || feed.value?.featured?.[0] || null,
)

/** 切换横幅；点击圆点直接跳到对应位置。 */
function goBanner(index) {
  bannerIndex.value = index
}

/** 限时优惠折扣文案：用划线价与售价推导，保留一位小数。 */
function discount(item) {
  const list = Number(item.price?.list || 0)
  const sale = Number(item.price?.sale || 0)
  if (!list || !sale) return ''
  return `${(sale / list * 10).toFixed(1)} 折`
}

/** 加载首页数据；失败时保留错误提示与重试按钮。 */
async function load() {
  loading.value = true
  error.value = ''
  try {
    feed.value = await shopApi.home()
  } catch (err) {
    error.value = err.message
  } finally {
    loading.value = false
  }
}

onMounted(load)
</script>

<template>
  <div class="xl-page">
    <div v-if="loading" class="xl-skeleton-hero" aria-live="polite">正在为你挑选好物…</div>

    <div v-else-if="error" class="xl-error-box">
      <p>{{ error }}</p>
      <button type="button" class="xl-btn" @click="load">重新加载</button>
    </div>

    <template v-else>
      <!-- 首屏横幅 + 品类快捷入口 -->
      <section class="xl-hero xl-shell" aria-label="商城推荐">
        <div class="xl-hero-main" :class="`theme-${banner.theme}`">
          <div class="xl-hero-copy">
            <p class="xl-eyebrow">XINGLAN HOME</p>
            <h1>{{ banner.title }}</h1>
            <p>{{ banner.subtitle }}</p>
            <RouterLink class="xl-btn xl-btn-light" :to="banner.link">
              {{ banner.cta }}
            </RouterLink>
          </div>
          <div class="xl-hero-art" aria-hidden="true">
            <img
              v-if="heroProduct"
              :src="mediaUrl(heroProduct.image_url)"
              :alt="`${heroProduct.title} 商品图`"
            />
          </div>
          <div class="xl-hero-dots" role="tablist" aria-label="推荐横幅">
            <button
              v-for="(item, index) in feed.banners"
              :key="item.id"
              type="button"
              role="tab"
              :aria-selected="index === bannerIndex"
              :aria-label="item.title"
              @click="goBanner(index)"
            />
          </div>
        </div>

        <aside class="xl-hero-side" aria-label="服务承诺">
          <RouterLink to="/category/tv" class="xl-side-card side-tv">
            <strong>客厅影音</strong>
            <span>4K 大屏 · 送装一体</span>
          </RouterLink>
          <RouterLink to="/category/air_conditioner" class="xl-side-card side-ac">
            <strong>一级能效空调</strong>
            <span>静音睡眠 · 新一级</span>
          </RouterLink>
          <RouterLink to="/category/refrigerator" class="xl-side-card side-fridge">
            <strong>风冷无霜冰箱</strong>
            <span>分区储鲜 · 低噪运行</span>
          </RouterLink>
        </aside>
      </section>

      <!-- 品类入口 -->
      <section class="xl-shell xl-section">
        <div class="xl-category-row">
          <RouterLink
            v-for="category in feed.categories"
            :key="category.id"
            :to="`/category/${category.id}`"
            class="xl-category-chip"
          >
            <span class="xl-category-icon" aria-hidden="true">{{ category.name.slice(0, 1) }}</span>
            <strong>{{ category.name }}</strong>
            <small>{{ category.product_count }} 款在售</small>
          </RouterLink>
        </div>
      </section>

      <!-- 限时优惠 -->
      <section class="xl-shell xl-section">
        <div class="xl-section-head">
          <div>
            <p class="xl-eyebrow">LIMITED OFFER</p>
            <h2>限时优惠</h2>
          </div>
          <RouterLink class="xl-text-link" to="/category">全部商品 →</RouterLink>
        </div>
        <div class="xl-flash-grid">
          <RouterLink
            v-for="item in feed.flash"
            :key="item.product_id"
            :to="`/product/${item.product_id}`"
            class="xl-flash-card"
          >
            <img :src="mediaUrl(item.image_url)" :alt="item.title" loading="lazy" />
            <div>
              <p class="xl-flash-tag">{{ discount(item) }}</p>
              <h3>{{ item.title }}</h3>
              <p class="xl-price"><strong>{{ formatPrice(item.price.sale) }}</strong>
                <s>{{ formatPrice(item.price.list) }}</s>
              </p>
            </div>
          </RouterLink>
        </div>
      </section>

      <!-- 精选推荐 -->
      <section class="xl-shell xl-section">
        <div class="xl-section-head">
          <div>
            <p class="xl-eyebrow">STAR PICKS</p>
            <h2>星澜精选</h2>
          </div>
          <RouterLink class="xl-text-link" to="/category?sort=sales">按销量逛 →</RouterLink>
        </div>
        <div class="xl-product-grid">
          <ProductCard v-for="item in feed.featured" :key="item.product_id" :product="item" />
        </div>
      </section>

      <!-- 口碑与新品 -->
      <section class="xl-shell xl-section xl-split-section">
        <div>
          <div class="xl-section-head">
            <div>
              <p class="xl-eyebrow">TOP RATED</p>
              <h2>口碑之选</h2>
            </div>
          </div>
          <div class="xl-rank-list">
            <RouterLink
              v-for="(item, index) in feed.top_rated"
              :key="item.product_id"
              :to="`/product/${item.product_id}`"
              class="xl-rank-item"
            >
              <span class="xl-rank-no">{{ index + 1 }}</span>
              <img :src="mediaUrl(item.image_url)" :alt="item.title" loading="lazy" />
              <span class="xl-rank-info">
                <strong>{{ item.title }}</strong>
                <small>★ {{ Number(item.rating).toFixed(1) }} · {{ item.review_count }} 条评价</small>
              </span>
              <span class="xl-price"><strong>{{ formatPrice(item.price.sale) }}</strong></span>
            </RouterLink>
          </div>
        </div>

        <div>
          <div class="xl-section-head">
            <div>
              <p class="xl-eyebrow">NEW ARRIVALS</p>
              <h2>新品上架</h2>
            </div>
          </div>
          <div class="xl-new-grid">
            <RouterLink
              v-for="item in feed.new_arrivals.slice(0, 4)"
              :key="item.product_id"
              :to="`/product/${item.product_id}`"
              class="xl-new-card"
            >
              <img :src="mediaUrl(item.image_url)" :alt="item.title" loading="lazy" />
              <strong>{{ item.title }}</strong>
              <span class="xl-price"><strong>{{ formatPrice(item.price.sale) }}</strong></span>
            </RouterLink>
          </div>
        </div>
      </section>

      <!-- 服务承诺 -->
      <section class="xl-shell xl-section">
        <div class="xl-promise-row">
          <div><strong>送装一体</strong><span>送货与安装一次上门</span></div>
          <div><strong>全国联保</strong><span>整机三年质保</span></div>
          <div><strong>7 天无理由</strong><span>退换货无忧</span></div>
          <div><strong>以旧换新</strong><span>旧机折价回收</span></div>
        </div>
      </section>
    </template>
  </div>
</template>
