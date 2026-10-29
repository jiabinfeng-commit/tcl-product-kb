<script setup>
import { computed, ref, watch } from 'vue'
import { RouterLink } from 'vue-router'
import { formatPrice, mediaUrl, shopApi } from '../api'
import { addToCart } from '../demoStore'
import EmptyState from '../components/EmptyState.vue'
import QuantityInput from '../components/QuantityInput.vue'

const props = defineProps({
  id: { type: String, required: true },
})

const detail = ref(null)
const loading = ref(true)
const error = ref('')
const quantity = ref(1)
const added = ref(false)
const imageOk = ref(true)
let timer = null

const sku = computed(() => detail.value?.sku || null)
const knowledge = computed(() => detail.value?.product || null)
const parameters = computed(() => knowledge.value?.parameters || [])
const promotionLabels = { discount: '直降', threshold: '满减', coupon: '优惠券' }

async function load() {
  loading.value = true
  error.value = ''
  detail.value = null
  imageOk.value = true
  try {
    detail.value = await shopApi.product(props.id)
  } catch (err) {
    error.value = err.message
  } finally {
    loading.value = false
  }
}

function add() {
  if (!sku.value || !sku.value.stock.in_stock) return
  addToCart(sku.value, quantity.value)
  added.value = true
  window.clearTimeout(timer)
  timer = window.setTimeout(() => {
    added.value = false
  }, 1800)
}

watch(() => props.id, load, { immediate: true })
</script>

<template>
  <div class="page section-shell page-detail">
    <p v-if="loading" class="state-note">正在加载商品…</p>

    <EmptyState
      v-else-if="error"
      title="没有找到这个商品"
      :description="error === '未找到这个在售商品' ? '它可能已下架，或链接里的商品编号不正确。' : error"
    >
      <RouterLink to="/category" class="btn">返回商品列表</RouterLink>
      <RouterLink to="/" class="btn btn-ghost">返回首页</RouterLink>
    </EmptyState>

    <template v-else-if="detail && sku">
      <nav class="breadcrumb" aria-label="面包屑">
        <RouterLink to="/">首页</RouterLink>
        <span aria-hidden="true">/</span>
        <RouterLink :to="`/category/${sku.category_id}`">{{ sku.category_name }}</RouterLink>
        <span aria-hidden="true">/</span>
        <span aria-current="page">{{ sku.model }}</span>
      </nav>

      <div class="detail-grid">
        <div class="detail-media">
          <img
            v-if="sku.image_url && imageOk"
            :src="mediaUrl(sku.image_url)"
            :alt="`${sku.title} 商品图`"
            @error="imageOk = false"
          />
          <div v-else class="image-placeholder image-placeholder-large" role="img" :aria-label="`${sku.model} 商品图待补充`">
            <svg viewBox="0 0 48 48" aria-hidden="true">
              <rect x="9" y="12" width="30" height="24" rx="3" />
              <path d="M9 20h30M17 28h8" />
            </svg>
            <span>商品图待补充</span>
          </div>
        </div>

        <div class="detail-info">
          <p class="eyebrow">{{ sku.category_name }} · {{ sku.model }}</p>
          <h1>{{ sku.title }}</h1>
          <p class="detail-model">商品编码 {{ sku.sku_code }} · 型号 {{ sku.model }}</p>

          <div class="price-panel">
            <p class="price-line">
              <strong class="price-now price-large">{{ formatPrice(sku.price.sale) }}</strong>
              <s v-if="sku.price.list > sku.price.sale" class="price-list">
                {{ formatPrice(sku.price.list) }}
              </s>
              <span class="mock-chip">演示价</span>
            </p>
            <p class="stock" :class="sku.stock.in_stock ? 'in-stock' : 'out-stock'">
              {{ sku.stock.in_stock ? `现货 · 全国库存 ${sku.stock.available} 件` : '暂时缺货' }}
            </p>

            <ul v-if="detail.promotions.length" class="promotion-list" aria-label="演示促销">
              <li v-for="promotion in detail.promotions" :key="promotion.code">
                <span class="promotion-kind">{{ promotionLabels[promotion.kind] || promotion.kind }}</span>
                <span>{{ promotion.title }}</span>
              </li>
            </ul>

            <div class="buy-row">
              <QuantityInput v-model="quantity" label="购买数量" />
              <button
                type="button"
                class="btn btn-wide"
                :disabled="!sku.stock.in_stock"
                @click="add"
              >
                {{ added ? '已加入购物车' : '加入购物车' }}
              </button>
            </div>
            <p class="card-note" aria-live="polite">
              <span v-if="added">已加入购物车，可继续浏览或前往购物车。</span>
              <span v-else>价格、库存与促销为演示数据，加入购物车仅保存在本机。</span>
            </p>
          </div>

          <ul class="assurance-list">
            <li>参数来自产品资料，逐条可溯源</li>
            <li>未收录的参数标注「暂未收录」，不推测</li>
            <li>下单与支付将在后续版本接入</li>
          </ul>
        </div>
      </div>

      <section class="section detail-params" aria-labelledby="params-heading">
        <header class="section-head">
          <div>
            <p class="eyebrow">规格参数</p>
            <h2 id="params-heading">参数与出处</h2>
          </div>
          <p class="result-count">共 {{ parameters.length }} 项</p>
        </header>

        <div v-if="parameters.length" class="table-wrap">
          <table class="param-table">
            <caption class="sr-only">{{ sku.title }} 的参数、取值与来源</caption>
            <thead>
              <tr>
                <th scope="col">参数</th>
                <th scope="col">取值</th>
                <th scope="col">来源</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="parameter in parameters" :key="parameter.key">
                <th scope="row">{{ parameter.name }}</th>
                <td>{{ parameter.value }}</td>
                <td>
                  <a
                    v-if="parameter.open_url"
                    :href="parameter.open_url"
                    target="_blank"
                    rel="noopener"
                    class="source-link"
                  >
                    {{ parameter.doc_title || '查看原文' }}<template v-if="parameter.page"> · 第 {{ parameter.page }} 页</template>
                  </a>
                  <span v-else-if="parameter.doc_title">
                    {{ parameter.doc_title }}<template v-if="parameter.page"> · 第 {{ parameter.page }} 页</template>
                  </span>
                  <span v-else class="source-missing">暂无出处</span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>

        <EmptyState
          v-else
          title="这个型号暂未收录结构化参数"
          description="没有参数不代表不支持。可以到产品知识库按型号查询资料原文。"
        >
          <a href="/" class="btn">去产品知识库</a>
        </EmptyState>

        <p class="fine-print">
          参数与出处由产品知识库提供；价格、库存、促销为本演示站模拟数据。两条数据源的边界不混用。
        </p>
      </section>
    </template>
  </div>
</template>
