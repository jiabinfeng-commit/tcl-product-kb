<script setup>
// 商品详情页：价格/库存/促销来自商城表，参数与出处来自知识库，
// 两块数据在后端汇合（store.product_detail），这里只负责展示。
import { computed, ref, watch } from 'vue'
import { RouterLink } from 'vue-router'
import { formatPrice, knowledgeBaseUrl, mediaUrl, shopApi } from '../api'
import { addToCart } from '../demoStore'
import EmptyState from '../components/EmptyState.vue'
import QuantityInput from '../components/QuantityInput.vue'

const props = defineProps({
  id: { type: String, required: true }, // 路由参数 product_id
})

const detail = ref(null)   // 后端详情：sku / product / inventory / promotions
const loading = ref(true)
const error = ref('')      // 加载失败提示（404 会特判文案）
const quantity = ref(1)    // 购买数量
const added = ref(false)   // 「已加入购物车」反馈
const adding = ref(false)  // 加购请求进行中：禁用按钮，防止连点重复加
const addError = ref('')   // 加购失败文案（如 409 库存不足）
const imageOk = ref(true)  // 商品图加载失败时回退占位图
let timer = null           // 反馈复位定时器

// 拆出常用子对象，模板里少写 detail.value.xxx
const sku = computed(() => detail.value?.sku || null)            // 商城侧：价格/库存
const knowledge = computed(() => detail.value?.product || null)  // 知识库侧：参数/出处
const parameters = computed(() => knowledge.value?.parameters || [])
// 促销类型 → 中文标签
const promotionLabels = { discount: '直降', threshold: '满减', coupon: '优惠券' }

/**
 * 加载详情。
 * 进入前先清空旧数据与图片失败状态，避免切换商品时闪现上一个商品的参数；
 * 出错（含 404）统一交给模板展示空态。
 */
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

/**
 * 加入购物车：缺货不可加；请求期间禁用按钮防止连点。
 * 成功后按钮显示 1.8 秒「已加入购物车」；失败（常见是 409 库存不足）
 * 把后端文案放在按钮下方，不静默吞掉。
 */
async function add() {
  if (!sku.value || !sku.value.stock.in_stock || adding.value) return
  adding.value = true
  addError.value = ''
  try {
    await addToCart(sku.value, quantity.value)
    added.value = true
    window.clearTimeout(timer)
    timer = window.setTimeout(() => {
      added.value = false
    }, 1800)
  } catch (err) {
    addError.value = err.message
  } finally {
    adding.value = false
  }
}

// 路由参数变化（点进另一个商品）时重新加载；immediate 让首次进入也执行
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
                :disabled="!sku.stock.in_stock || adding"
                @click="add"
              >
                {{ adding ? '正在加入…' : added ? '已加入购物车' : '加入购物车' }}
              </button>
            </div>
            <p class="card-note" aria-live="polite">
              <span v-if="addError" class="form-error">{{ addError }}</span>
              <span v-else-if="added">已加入购物车，可继续浏览或前往购物车。</span>
              <span v-else>价格、库存与促销为演示数据，购物车保存在服务端（演示）。</span>
            </p>
          </div>

          <ul class="assurance-list">
            <li>参数来自产品资料，逐条可溯源</li>
            <li>未收录的参数标注「暂未收录」，不推测</li>
            <li>下单预留库存，mock 支付才实扣（演示交易）</li>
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
          <a :href="knowledgeBaseUrl" class="btn">去产品知识库</a>
        </EmptyState>

        <p class="fine-print">
          参数与出处由产品知识库提供；价格、库存、促销为本演示站模拟数据。两条数据源的边界不混用。
        </p>
      </section>
    </template>
  </div>
</template>
