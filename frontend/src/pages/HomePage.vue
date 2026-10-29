<script setup>
// 首页：品类入口 + 推荐商品 + 数据概览 + 跳转搜索。
import { onMounted, ref } from 'vue'
import { RouterLink, useRouter } from 'vue-router'
import { formatPrice, shopApi } from '../api'
import ProductCard from '../components/ProductCard.vue'

const router = useRouter()
const categories = ref([]) // 品类卡片
const featured = ref([])   // 推荐商品（取前 8 个）
const stats = ref(null)    // 在售型号数/门店数等演示概览
const loading = ref(true)
const error = ref('')
const query = ref('')      // 首页搜索词

/**
 * 首屏数据：品类、推荐商品、概览三请求并行，
 * 任一失败整体进入错误态（首页信息不完整时不如明确提示）。
 */
async function load() {
  loading.value = true
  error.value = ''
  try {
    const [categoryData, productData, statsData] = await Promise.all([
      shopApi.categories(),
      shopApi.products({ limit: 8 }),
      shopApi.stats(),
    ])
    categories.value = categoryData.categories
    featured.value = productData.products
    stats.value = statsData
  } catch (err) {
    error.value = err.message
  } finally {
    loading.value = false
  }
}

/** 把搜索词带进列表页路由；空搜索词跳到全部商品。 */
function search() {
  const value = query.value.trim()
  router.push({ name: 'category', query: value ? { q: value } : {} })
}

onMounted(load)
</script>

<template>
  <div class="page">
    <section class="hero section-shell">
      <div class="hero-copy">
        <p class="eyebrow">参数有出处 · 价格有标注</p>
        <h1>先选对，<br />再买对。</h1>
        <p class="hero-lead">
          电视、空调、冰箱、洗衣机、显示器。按真实参数筛选，推荐理由能点回原文；
          查不到的参数，我们直接说查不到。
        </p>

        <form class="hero-search" role="search" @submit.prevent="search">
          <label class="sr-only" for="home-search">按型号或关键词搜索商品</label>
          <input
            id="home-search"
            v-model="query"
            type="search"
            placeholder="试试「55T7E」或「电视」"
            autocomplete="off"
          />
          <button type="submit" class="btn">搜索</button>
        </form>

        <ul v-if="stats" class="hero-stats" aria-label="商城数据概览">
          <li><strong>{{ stats.on_sale_skus }}</strong><span>款在售型号</span></li>
          <li><strong>{{ categories.length }}</strong><span>个品类</span></li>
          <li><strong>{{ stats.stores }}</strong><span>家演示门店</span></li>
        </ul>
      </div>

      <aside class="hero-panel" aria-label="选购原则">
        <p class="panel-kicker">我们的三条规矩</p>
        <ol class="rule-list">
          <li>
            <strong>查不到 ≠ 不支持</strong>
            <span>未收录参数如实标注「暂未收录」，不拿相近型号顶替。</span>
          </li>
          <li>
            <strong>每条参数带出处</strong>
            <span>参数可追到资料名与页码，点开即可核对原文。</span>
          </li>
          <li>
            <strong>演示数据有标记</strong>
            <span>价格、库存、促销均为模拟值，不冒充真实经营信息。</span>
          </li>
        </ol>
      </aside>
    </section>

    <section class="section section-shell" aria-labelledby="category-heading">
      <header class="section-head">
        <div>
          <p class="eyebrow">按品类逛</p>
          <h2 id="category-heading">从你的房间开始</h2>
        </div>
        <RouterLink to="/category" class="text-link">查看全部商品</RouterLink>
      </header>

      <p v-if="loading" class="state-note">正在加载品类…</p>
      <p v-else-if="error" class="state-note is-error">{{ error }}</p>
      <div v-else class="category-grid">
        <RouterLink
          v-for="(category, index) in categories"
          :key="category.id"
          :to="`/category/${category.id}`"
          class="category-card"
        >
          <span class="category-index">{{ String(index + 1).padStart(2, '0') }}</span>
          <span class="category-name">{{ category.name }}</span>
          <span class="category-meta">{{ category.product_count }} 款 · {{ formatPrice(category.price_min) }} 起</span>
          <span class="category-arrow" aria-hidden="true">→</span>
        </RouterLink>
      </div>
    </section>

    <section class="section section-shell section-soft" aria-labelledby="featured-heading">
      <header class="section-head">
        <div>
          <p class="eyebrow">精选</p>
          <h2 id="featured-heading">参数清楚，买得明白</h2>
        </div>
        <RouterLink to="/category" class="text-link">更多型号</RouterLink>
      </header>

      <p v-if="loading" class="state-note">正在加载商品…</p>
      <p v-else-if="error" class="state-note is-error">{{ error }}</p>
      <div v-else class="product-grid">
        <ProductCard v-for="product in featured" :key="product.sku_id" :product="product" />
      </div>
      <p v-if="!loading && !error" class="fine-print">
        价格与库存为演示数据（is_mock）；参数与出处来自产品知识库。
      </p>
    </section>
  </div>
</template>
