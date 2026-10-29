<script setup>
// 导购页：输入一句话 → POST /api/shop/guide → 展示回复、候选、出处与工具调用轨迹。
// 页面只负责展示，不理解需求、不拼参数：约束解析和事实装配都在后端。
import { computed, ref } from 'vue'
import { RouterLink } from 'vue-router'
import { formatPrice, mediaUrl, shopApi } from '../api'
import { addToCart } from '../demoStore'

const message = ref('')          // 用户输入的原话
const result = ref(null)         // 后端返回的完整导购结果
const loading = ref(false)       // 请求进行中
const error = ref('')            // 请求失败时的中文提示
const extractorMode = ref('rule') // 'rule' 规则抽取 / 'llm' 模型抽取（失败回退规则）
const addedId = ref(null)        // 刚加入购物车的 sku_id，用于按钮短暂反馈
let addedTimer = null            // 反馈文案的定时器，重复点击时先清掉

// 空态示例：覆盖四个品类+典型约束，点击即发送
const examples = [
  '7000 左右，75 寸电视，主要看电影',
  '300 升左右的冰箱，家里 3 口人',
  '3 匹空调，客厅 30 平，一级能效',
  '10 公斤洗烘一体机，预算 4000 以内',
]

// 把后端识别出的约束转成可读标签：品类/预算区间/槽位/能效/只看有货。
// 这是让用户核对「系统理解得对不对」的关键，避免黑箱推荐。
const constraintChips = computed(() => {
  const c = result.value?.constraints
  if (!c) return []
  const chips = []
  if (c.category_name) chips.push(`品类：${c.category_name}`)
  if (c.budget?.min != null && c.budget?.max != null) {
    chips.push(`预算：¥${c.budget.min}–¥${c.budget.max}`)
  } else if (c.budget?.max != null) {
    chips.push(`预算：≤ ¥${c.budget.max}`)
  } else if (c.budget?.min != null) {
    chips.push(`预算：≥ ¥${c.budget.min}`)
  }
  for (const slot of c.slots || []) {
    const unit = { screen_size_in: ' 英寸', monitor_size_in: ' 英寸', volume_l: ' L', cooling_w: ' W', wash_kg: ' kg' }[slot.kind] || ''
    chips.push(`${slot.label}：${slot.value}${unit}`)
  }
  if (c.energy_level) chips.push(`${c.energy_level}能效`)
  if (c.in_stock) chips.push('只看有货')
  return chips
})

/** 提交导购请求：空输入或请求进行中直接忽略，避免重复点击。 */
async function submit() {
  const text = message.value.trim()
  if (!text || loading.value) return
  loading.value = true
  error.value = ''
  try {
    result.value = await shopApi.guide(text, 3, extractorMode.value)
  } catch (err) {
    error.value = err.message
    result.value = null
  } finally {
    loading.value = false
  }
}

// 工具名 → 中文说明，用于「本次依据」面板
const toolLabels = {
  search_products: '筛选在售商品',
  search_docs: '检索说明书原文',
  compare_products: '型号逐项对比',
}

// 品类 id → 中文名，轨迹面板里展示入参用
const categoryLabels = {
  tv: '电视',
  refrigerator: '冰箱',
  air_conditioner: '空调',
  washer: '洗衣机',
  monitor: '显示器',
}

/**
 * 把一次工具调用的入参翻译成人话。
 * 文档检索看 query；商品筛选则拼品类、预算、槽位、能效和库存条件。
 */
function traceArgs(args) {
  if (!args) return '—'
  if (args.query) {
    const category = categoryLabels[args.category_id] || args.category_id
    return `“${args.query}”${category ? ` · ${category}` : ''}`
  }
  const parts = []
  if (args.category_id) parts.push(categoryLabels[args.category_id] || args.category_id)
  if (args.budget_min != null) parts.push(`预算 ≥ ¥${args.budget_min}`)
  if (args.budget_max != null) parts.push(`预算 ≤ ¥${args.budget_max}`)
  for (const slot of args.slots || []) {
    parts.push(`${slot.label || slot.kind} ${slot.value}`)
  }
  if (args.energy_level) parts.push(`${args.energy_level}能效`)
  if (args.in_stock) parts.push('只看有货')
  return parts.join(' · ') || '全部在售'
}

/** 把一次工具调用的结果概括成一行摘要（候选数 / 原文段数）。 */
function traceResult(entry) {
  const result = entry.result || {}
  if (result.candidates != null) {
    return `候选 ${result.candidates} 个；品类在售 ${result.total_in_category} 个`
  }
  if (result.sources != null) return `原文 ${result.sources} 段`
  return '—'
}

/** 点击示例：填入输入框并立即提交。 */
function useExample(text) {
  message.value = text
  submit()
}

/** 加入购物车：缺货不可加；成功后在按钮上显示 1.8 秒「已加入」。 */
function add(candidate) {
  if (!candidate.stock.in_stock) return
  addToCart(candidate, 1)
  addedId.value = candidate.sku_id
  window.clearTimeout(addedTimer)
  addedTimer = window.setTimeout(() => {
    addedId.value = null
  }, 1800)
}
</script>

<template>
  <div class="page section-shell guide-page">
    <header class="page-head">
      <div>
        <p class="eyebrow">导购 Agent · 演示</p>
        <h1>先说需求，再给有依据的候选</h1>
        <p class="page-lead">
          系统只从在售商品和说明书参数里找答案。每条推荐都带参数出处；
          参数没收录就标注「暂未收录」，没有候选就如实说明，不编造。
        </p>
      </div>
    </header>

    <form class="guide-form" @submit.prevent="submit">
      <label for="guide-input" class="sr-only">描述你的需求</label>
      <textarea
        id="guide-input"
        v-model="message"
        rows="3"
        maxlength="500"
        placeholder="例如：7000 左右，75 寸电视，主要看电影"
        @keydown.enter.exact.prevent="submit"
      ></textarea>
      <div class="guide-form-foot">
        <div class="guide-form-options">
          <span class="guide-hint">Enter 发送 · Shift+Enter 换行</span>
          <div class="extractor-toggle" role="group" aria-label="需求理解方式">
            <button
              type="button"
              :class="{ 'is-active': extractorMode === 'rule' }"
              :aria-pressed="extractorMode === 'rule'"
              @click="extractorMode = 'rule'"
            >规则</button>
            <button
              type="button"
              :class="{ 'is-active': extractorMode === 'llm' }"
              :aria-pressed="extractorMode === 'llm'"
              @click="extractorMode = 'llm'"
            >模型</button>
          </div>
          <span class="guide-hint">
            {{ extractorMode === 'llm' ? '模型只解析需求，参数与价格仍来自数据库' : '规则抽取，不调用模型' }}
          </span>
        </div>
        <button type="submit" class="btn" :disabled="loading || !message.trim()">
          {{ loading ? '正在筛选…' : '开始导购' }}
        </button>
      </div>
    </form>

    <div v-if="!result && !loading" class="example-row" aria-label="示例问题">
      <span class="example-label">试试：</span>
      <button
        v-for="example in examples"
        :key="example"
        type="button"
        class="example-chip"
        @click="useExample(example)"
      >
        {{ example }}
      </button>
    </div>

    <p v-if="loading" class="state-note">正在读参数、查资料、核对出处…</p>
    <p v-else-if="error" class="state-note is-error">{{ error }}</p>

    <template v-else-if="result">
      <section class="guide-answer" aria-live="polite">
        <div class="guide-answer-head">
          <div class="mode-chips">
            <span class="mode-chip">
              {{ result.mode === 'knowledge' ? '资料检索' : result.refused ? '无候选' : '选型结果' }}
            </span>
            <span
              v-if="result.extractor?.source === 'llm'"
              class="mode-chip is-llm"
              title="模型只负责把需求解析成结构化条件"
            >模型理解</span>
            <span
              v-else-if="result.extractor?.fallback"
              class="mode-chip is-fallback"
              :title="result.extractor.reason"
            >模型失败 · 已回退规则</span>
          </div>
          <span v-if="result.constraints" class="guide-answer-meta">
            已识别 {{ constraintChips.length }} 个条件
          </span>
        </div>
        <p class="guide-reply">{{ result.reply }}</p>
        <div v-if="constraintChips.length" class="constraint-row">
          <span v-for="chip in constraintChips" :key="chip" class="constraint-chip">{{ chip }}</span>
        </div>

        <template v-if="result.refused">
          <div v-if="result.relaxations?.length" class="relax-box">
            <p class="relax-title">可以这样放宽：</p>
            <ul>
              <li v-for="tip in result.relaxations" :key="tip">{{ tip }}</li>
            </ul>
          </div>
          <p v-if="result.next_question" class="next-question">{{ result.next_question }}</p>
        </template>
        <p v-else-if="result.next_question" class="next-question">{{ result.next_question }}</p>
      </section>

      <section v-if="result.mode === 'knowledge' && result.sources?.length" class="knowledge-block">
        <h2 class="section-title">资料原文与出处</h2>
        <ol class="knowledge-list">
          <li v-for="(source, index) in result.sources" :key="index" class="knowledge-item">
            <div class="knowledge-head">
              <strong>{{ source.doc_title || '产品资料' }}</strong>
              <span>{{ source.page ? `第 ${source.page} 页` : '页码未标注' }}</span>
              <a
                v-if="source.open_url"
                :href="source.open_url"
                target="_blank"
                rel="noopener"
                class="source-link"
              >打开原文</a>
            </div>
            <p class="knowledge-text">{{ source.text }}</p>
          </li>
        </ol>
      </section>

      <section v-if="result.candidates?.length" class="guide-results">
        <div class="section-head">
          <div>
            <p class="eyebrow">候选</p>
            <h2 class="section-title">按条件匹配度排序</h2>
          </div>
          <p class="result-count">共 {{ result.candidates.length }} 个</p>
        </div>

        <article
          v-for="candidate in result.candidates"
          :key="candidate.sku_id"
          class="guide-card"
        >
          <RouterLink :to="`/product/${candidate.product_id}`" class="guide-card-media" tabindex="-1" aria-hidden="true">
            <img v-if="candidate.image_url" :src="mediaUrl(candidate.image_url)" :alt="`${candidate.title} 商品图`" loading="lazy" />
            <span v-else class="image-placeholder">
              <svg viewBox="0 0 48 48" aria-hidden="true">
                <rect x="9" y="12" width="30" height="24" rx="3" />
                <path d="M9 20h30M17 28h8" />
              </svg>
              <span>商品图待补充</span>
            </span>
            <span class="mock-ribbon">演示价</span>
          </RouterLink>

          <div class="guide-card-body">
            <div class="guide-card-head">
              <div>
                <p class="product-category">{{ candidate.category_name }}</p>
                <h3 class="guide-card-title">
                  <RouterLink :to="`/product/${candidate.product_id}`">{{ candidate.title }}</RouterLink>
                </h3>
                <p class="product-model">型号 {{ candidate.model }}</p>
              </div>
              <div class="guide-price">
                <strong class="price-now">{{ formatPrice(candidate.price.sale) }}</strong>
                <span class="stock" :class="candidate.stock.in_stock ? 'in-stock' : 'out-stock'">
                  {{ candidate.stock.in_stock ? `现货 ${candidate.stock.available} 件` : '暂时缺货' }}
                </span>
              </div>
            </div>

            <ul class="reason-list" aria-label="推荐理由">
              <li v-for="(reason, index) in candidate.reasons" :key="index">
                {{ reason }}
                <a
                  v-if="candidate.facts[index]?.source?.open_url"
                  :href="candidate.facts[index].source.open_url"
                  target="_blank"
                  rel="noopener"
                  class="source-link"
                >出处</a>
              </li>
            </ul>

            <div class="guide-card-foot">
              <span class="guide-evidence-note">
                {{ candidate.matched_slots.length ? `命中：${candidate.matched_slots.join('、')}` : '按品类与演示数据排序' }}
              </span>
              <button
                type="button"
                class="btn btn-small"
                :disabled="!candidate.stock.in_stock"
                @click="add(candidate)"
              >
                {{ addedId === candidate.sku_id ? '已加入' : '加入购物车' }}
              </button>
            </div>
          </div>
        </article>
      </section>

      <details v-if="result.trace?.length" class="trace-panel">
        <summary>本次依据：{{ result.trace.length }} 次工具调用</summary>
        <ol class="trace-list">
          <li v-for="entry in result.trace" :key="entry.step">
            <span class="trace-step" aria-hidden="true">{{ entry.step }}</span>
            <div>
              <p class="trace-head">
                <code>{{ entry.tool }}</code>
                <span>{{ toolLabels[entry.tool] || entry.tool }}</span>
                <span class="trace-ms">{{ entry.elapsed_ms }} ms</span>
              </p>
              <p class="trace-line">入参：{{ traceArgs(entry.args) }}</p>
              <p class="trace-line">结果：{{ traceResult(entry) }}</p>
            </div>
          </li>
        </ol>
      </details>

      <p class="fine-print">
        价格、库存与促销为演示数据；参数来自产品资料并保留页码出处。
        导购当前只理解品类、预算、尺寸/容量/匹数/公斤、能效与「只看有货」。
      </p>
    </template>
  </div>
</template>
