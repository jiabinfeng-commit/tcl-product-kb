<script setup>
// 商品列表页：品类、关键词、价格区间、库存与排序筛选 + 分页。
// 筛选条件同步到 URL query，刷新/分享后仍是同一份结果。
import { computed, onMounted, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import { shopApi } from '../api'
import ProductCard from '../components/ProductCard.vue'
import EmptyState from '../components/EmptyState.vue'

const route = useRoute()
const router = useRouter()

const PAGE_SIZE = 24
const SORTS = [
  { value: 'default', label: '综合' },
  { value: 'sales', label: '销量' },
  { value: 'rating', label: '评分' },
  { value: 'price_asc', label: '价格 ↑' },
  { value: 'price_desc', label: '价格 ↓' },
  { value: 'new', label: '最新' },
]

const products = ref([])       // 当前页商品
const total = ref(0)           // 命中总数
const categories = ref([])     // 品类导航
const loading = ref(true)      // 加载中
const error = ref('')          // 错误文案
const minPrice = ref('')       // 价格下限输入
const maxPrice = ref('')       // 价格上限输入
const inStock = ref(false)     // 只看有货

/** 当前品类 id；路由没有 id 表示全部。 */
const categoryId = computed(() => route.params.id || '')
/** 当前关键词。 */
const keyword = computed(() => String(route.query.q || '').trim())
/** 当前排序。 */
const sort = computed(() => String(route.query.sort || 'default'))
/** 当前页码（从 1 开始）。 */
const page = computed(() => Math.max(1, Number(route.query.page) || 1))
/** 当前品类对象；全部商品时返回 null。 */
const category = computed(() =>
  categories.value.find((item) => item.id === categoryId.value) || null,
)
/** 总页数，至少 1 页。 */
const pageCount = computed(() => Math.max(1, Math.ceil(total.value / PAGE_SIZE)))
/** 可展示的页码窗口：最多 7 个，超出时省略两侧。 */
const pages = computed(() => {
  const totalPages = pageCount.value
  const current = page.value
  if (totalPages <= 7) return Array.from({ length: totalPages }, (_, i) => i + 1)
  const start = Math.max(2, Math.min(current - 2, totalPages - 5))
  return [1, ...Array.from({ length: 5 }, (_, i) => start + i), totalPages]
})

/**
 * 用新条件更新 URL；未变化的参数不重复写，保留浏览历史可回退。
 * 修改筛选条件时重置到第 1 页。
 */
function updateQuery(changes, resetPage = true) {
  const query = { ...route.query, ...changes }
  if (resetPage) delete query.page
  for (const key of Object.keys(query)) {
    if (query[key] === '' || query[key] === null || query[key] === undefined) {
      delete query[key]
    }
  }
  router.replace({ name: 'category', params: { id: route.params.id || undefined }, query })
}

/** 切换排序。 */
function changeSort(value) {
  updateQuery({ sort: value === 'default' ? '' : value })
}

/** 应用价格区间；反序由后端 400，这里先在前端给出提示并纠正。 */
function applyPrice() {
  let low = minPrice.value === '' ? '' : Math.max(0, Number(minPrice.value) || 0)
  let high = maxPrice.value === '' ? '' : Math.max(0, Number(maxPrice.value) || 0)
  if (low !== '' && high !== '' && Number(low) > Number(high)) {
    ;[low, high] = [high, low]
    minPrice.value = low
    maxPrice.value = high
  }
  updateQuery({ min_price: low, max_price: high })
}

/** 切换「只看有货」。 */
function toggleStock() {
  updateQuery({ in_stock: inStock.value ? '1' : '' })
}

/** 跳到指定页；滚动回列表顶部。 */
function goPage(target) {
  if (target < 1 || target > pageCount.value || target === page.value) return
  const query = { ...route.query }
  if (target === 1) delete query.page
  else query.page = String(target)
  router.push({ name: 'category', params: { id: route.params.id || undefined }, query })
}

/** 清空所有筛选，回到全部商品。 */
function resetFilters() {
  minPrice.value = ''
  maxPrice.value = ''
  inStock.value = false
  router.push({ name: 'category' })
}

/** 按当前 URL 条件拉取商品与品类。 */
async function load() {
  loading.value = true
  error.value = ''
  try {
    const payload = await shopApi.products({
      category: categoryId.value,
      q: keyword.value,
      min_price: route.query.min_price,
      max_price: route.query.max_price,
      in_stock: route.query.in_stock === '1' ? true : undefined,
      sort: sort.value,
      limit: PAGE_SIZE,
      offset: (page.value - 1) * PAGE_SIZE,
    })
    products.value = payload.products || []
    total.value = payload.total || 0
  } catch (err) {
    error.value = err.message
    products.value = []
    total.value = 0
  } finally {
    loading.value = false
  }
}

/** 首次进入加载品类导航，并回填 URL 里的筛选条件。 */
onMounted(async () => {
  minPrice.value = route.query.min_price || ''
  maxPrice.value = route.query.max_price || ''
  inStock.value = route.query.in_stock === '1'
  shopApi.categories().then((data) => {
    categories.value = data.categories || []
  }).catch(() => {})
  await load()
})

// 条件变化时重新请求；品类切换时也重置价格输入。
watch(
  () => [route.params.id, route.query.q, route.query.sort, route.query.page,
    route.query.min_price, route.query.max_price, route.query.in_stock],
  () => {
    minPrice.value = route.query.min_price || ''
    maxPrice.value = route.query.max_price || ''
    inStock.value = route.query.in_stock === '1'
    load()
  },
)
</script>

<template>
  <div class="xl-page">
    <div class="xl-shell">
      <nav class="xl-breadcrumb" aria-label="面包屑">
        <RouterLink to="/">首页</RouterLink>
        <span aria-hidden="true">/</span>
        <span>{{ category ? category.name : '全部商品' }}</span>
      </nav>

      <header class="xl-list-head">
        <div>
          <p class="xl-eyebrow">{{ category ? category.id.toUpperCase() : 'ALL PRODUCTS' }}</p>
          <h1>{{ category ? category.name : '全部商品' }}</h1>
          <p v-if="keyword" class="xl-list-keyword">
            搜索「{{ keyword }}」<RouterLink to="/category">清除</RouterLink>
          </p>
          <p v-else-if="category" class="xl-list-keyword">
            {{ category.price_min ? `¥${Math.round(category.price_min)} 起` : '' }}
            · {{ total }} 款在售
          </p>
        </div>
        <div class="xl-list-summary">共 <strong>{{ total }}</strong> 件商品</div>
      </header>

      <div class="xl-filter-bar">
        <div class="xl-sort-tabs" role="tablist" aria-label="排序">
          <button
            v-for="item in SORTS"
            :key="item.value"
            type="button"
            role="tab"
            :aria-selected="sort === item.value"
            :class="{ 'is-active': sort === item.value }"
            @click="changeSort(item.value)"
          >
            {{ item.label }}
          </button>
        </div>

        <form class="xl-price-filter" @submit.prevent="applyPrice">
          <input v-model="minPrice" type="number" min="0" placeholder="最低价" aria-label="最低价" />
          <span>—</span>
          <input v-model="maxPrice" type="number" min="0" placeholder="最高价" aria-label="最高价" />
          <button type="submit">确定</button>
        </form>

        <label class="xl-switch">
          <input v-model="inStock" type="checkbox" @change="toggleStock" />
          <span>只看有货</span>
        </label>
      </div>

      <div v-if="loading" class="xl-loading">正在加载商品…</div>
      <div v-else-if="error" class="xl-error-box">
        <p>{{ error }}</p>
        <button type="button" class="xl-btn" @click="load">重试</button>
      </div>

      <EmptyState
        v-else-if="!products.length"
        title="没有找到符合条件的商品"
        description="换个关键词，或放宽价格与库存条件再试试。"
      >
        <button type="button" class="xl-btn" @click="resetFilters">查看全部商品</button>
      </EmptyState>

      <template v-else>
        <div class="xl-product-grid">
          <ProductCard v-for="item in products" :key="item.product_id" :product="item" />
        </div>

        <nav v-if="pageCount > 1" class="xl-pagination" aria-label="分页">
          <button type="button" :disabled="page === 1" @click="goPage(page - 1)">上一页</button>
          <button
            v-for="number in pages"
            :key="number"
            type="button"
            :class="{ 'is-active': number === page }"
            :aria-current="number === page ? 'page' : undefined"
            @click="goPage(number)"
          >
            {{ number }}
          </button>
          <button type="button" :disabled="page === pageCount" @click="goPage(page + 1)">下一页</button>
        </nav>
      </template>
    </div>
  </div>
</template>
