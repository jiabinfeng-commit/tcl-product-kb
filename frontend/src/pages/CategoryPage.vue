<script setup>
// 商品列表页：品类筛选 + 关键词 + 价格区间 + 只看有货。
// 筛选状态分两处：品类/关键词来自路由（可分享链接），价格/库存是页面本地状态。
import { computed, onMounted, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import { shopApi } from '../api'
import ProductCard from '../components/ProductCard.vue'
import EmptyState from '../components/EmptyState.vue'

const route = useRoute()
const router = useRouter()

const categories = ref([])   // 品类导航（只含有在售商品的品类）
const products = ref([])     // 当前页商品
const total = ref(0)         // 命中总数（可能大于已展示条数）
const loading = ref(true)    // 列表请求进行中
const error = ref('')        // 请求失败提示

const q = ref(String(route.query.q || '')) // 搜索词，初始值来自 URL
const minPrice = ref('')                   // 价格下限输入，空串表示不限
const maxPrice = ref('')                   // 价格上限输入，空串表示不限
const inStock = ref(false)                 // 只看有货

// 路由里的品类 id；/category 时为空串表示全部
const categoryId = computed(() => String(route.params.id || ''))
const activeCategory = computed(() => categories.value.find((item) => item.id === categoryId.value))
// 页面标题：品类名 > 搜索词 > 全部商品
const heading = computed(() => {
  if (activeCategory.value) return activeCategory.value.name
  return q.value ? `搜索：${q.value}` : '全部商品'
})
// 结果条数说明；加载中/出错/零结果时不显示
const shownNote = computed(() => {
  if (loading.value || error.value) return ''
  if (total.value === 0) return ''
  if (total.value > products.value.length) {
    return `共 ${total.value} 件，当前显示前 ${products.value.length} 件。`
  }
  return `共 ${total.value} 件商品。`
})

/** 加载品类导航；失败就退化成空数组，页面的商品列表仍可用。 */
async function loadCategories() {
  try {
    categories.value = (await shopApi.categories()).categories
  } catch {
    categories.value = []
  }
}

/**
 * 按当前筛选条件请求商品列表。
 * 空筛选值不放进 params，避免发出无意义参数；
 * limit 固定 60（演示库规模足够，一次取完不做分页）。
 */
async function loadProducts() {
  loading.value = true
  error.value = ''
  const params = { limit: 60 }
  if (categoryId.value) params.category = categoryId.value
  if (q.value.trim()) params.q = q.value.trim()
  if (minPrice.value !== '') params.min_price = Number(minPrice.value)
  if (maxPrice.value !== '') params.max_price = Number(maxPrice.value)
  if (inStock.value) params.in_stock = true
  try {
    const data = await shopApi.products(params)
    products.value = data.products
    total.value = data.total
  } catch (err) {
    error.value = err.message
    products.value = []
    total.value = 0
  } finally {
    loading.value = false
  }
}

/** 「筛选」按钮：本地条件已实时存入 ref，直接重新请求即可。 */
function applyFilters() {
  loadProducts()
}

/** 清空价格与库存条件（保留品类和搜索词）后重新请求。 */
function resetFilters() {
  minPrice.value = ''
  maxPrice.value = ''
  inStock.value = false
  loadProducts()
}

/** 清除搜索词：改路由会触发下面的 watch，从而自动重新加载。 */
function clearSearch() {
  router.push({
    name: 'category',
    params: categoryId.value ? { id: categoryId.value } : {},
    query: {},
  })
}

// 路由变化（切换品类 / 从别处带搜索词进来）时同步搜索框并重新加载
watch(
  () => [route.params.id, route.query.q],
  () => {
    q.value = String(route.query.q || '')
    loadProducts()
  },
)

// 首次进入：并行加载品类导航与商品列表
onMounted(() => {
  loadCategories()
  loadProducts()
})
</script>

<template>
  <div class="page section-shell page-list">
    <nav class="breadcrumb" aria-label="面包屑">
      <RouterLink to="/">首页</RouterLink>
      <span aria-hidden="true">/</span>
      <span aria-current="page">{{ heading }}</span>
    </nav>

    <header class="page-head">
      <div>
        <p class="eyebrow">商品列表</p>
        <h1>{{ heading }}</h1>
        <p class="page-lead">
          按真实参数与演示库存筛选。价格与库存带 <code>is_mock</code> 标记，参数出处可点开核对。
        </p>
      </div>
      <p v-if="shownNote" class="result-count" aria-live="polite">{{ shownNote }}</p>
    </header>

    <nav class="category-tabs" aria-label="商品品类">
      <RouterLink to="/category" class="tab" exact-active-class="is-active">全部</RouterLink>
      <RouterLink
        v-for="category in categories"
        :key="category.id"
        :to="`/category/${category.id}`"
        class="tab"
        active-class="is-active"
      >
        {{ category.name }}<span class="tab-count">{{ category.product_count }}</span>
      </RouterLink>
    </nav>

    <p v-if="route.query.q" class="search-summary">
      搜索「{{ route.query.q }}」
      <button type="button" class="text-button" @click="clearSearch">清除搜索</button>
    </p>

    <form class="filter-bar" @submit.prevent="applyFilters">
      <div class="filter-field">
        <label for="filter-min">最低价</label>
        <input id="filter-min" v-model="minPrice" type="number" min="0" step="1" inputmode="numeric" placeholder="不限" />
      </div>
      <div class="filter-field">
        <label for="filter-max">最高价</label>
        <input id="filter-max" v-model="maxPrice" type="number" min="0" step="1" inputmode="numeric" placeholder="不限" />
      </div>
      <label class="filter-check">
        <input v-model="inStock" type="checkbox" />
        <span>只看有货</span>
      </label>
      <div class="filter-actions">
        <button type="submit" class="btn btn-small">应用筛选</button>
        <button type="button" class="btn btn-ghost btn-small" @click="resetFilters">重置</button>
      </div>
    </form>

    <p v-if="loading" class="state-note">正在加载商品…</p>
    <p v-else-if="error" class="state-note is-error">{{ error }}</p>

    <template v-else>
      <div v-if="products.length" class="product-grid">
        <ProductCard v-for="product in products" :key="product.sku_id" :product="product" />
      </div>
      <EmptyState
        v-else
        title="没有同时满足这些条件的型号"
        description="我们没有找到符合条件的商品。可以放宽价格区间、取消「只看有货」，或换一个关键词。"
      >
        <button type="button" class="btn" @click="resetFilters">清除筛选条件</button>
        <RouterLink to="/" class="btn btn-ghost">返回首页</RouterLink>
      </EmptyState>
    </template>

    <p class="fine-print">
      提示：搜索结果只代表当前商城在售范围；参数未收录时详情页会明确标注，不做推测。
    </p>
  </div>
</template>
