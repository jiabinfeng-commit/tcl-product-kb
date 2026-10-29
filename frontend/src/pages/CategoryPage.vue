<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import { shopApi } from '../api'
import ProductCard from '../components/ProductCard.vue'
import EmptyState from '../components/EmptyState.vue'

const route = useRoute()
const router = useRouter()

const categories = ref([])
const products = ref([])
const total = ref(0)
const loading = ref(true)
const error = ref('')

const q = ref(String(route.query.q || ''))
const minPrice = ref('')
const maxPrice = ref('')
const inStock = ref(false)

const categoryId = computed(() => String(route.params.id || ''))
const activeCategory = computed(() => categories.value.find((item) => item.id === categoryId.value))
const heading = computed(() => {
  if (activeCategory.value) return activeCategory.value.name
  return q.value ? `搜索：${q.value}` : '全部商品'
})
const shownNote = computed(() => {
  if (loading.value || error.value) return ''
  if (total.value === 0) return ''
  if (total.value > products.value.length) {
    return `共 ${total.value} 件，当前显示前 ${products.value.length} 件。`
  }
  return `共 ${total.value} 件商品。`
})

async function loadCategories() {
  try {
    categories.value = (await shopApi.categories()).categories
  } catch {
    categories.value = []
  }
}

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

function applyFilters() {
  loadProducts()
}

function resetFilters() {
  minPrice.value = ''
  maxPrice.value = ''
  inStock.value = false
  loadProducts()
}

function clearSearch() {
  router.push({
    name: 'category',
    params: categoryId.value ? { id: categoryId.value } : {},
    query: {},
  })
}

watch(
  () => [route.params.id, route.query.q],
  () => {
    q.value = String(route.query.q || '')
    loadProducts()
  },
)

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
