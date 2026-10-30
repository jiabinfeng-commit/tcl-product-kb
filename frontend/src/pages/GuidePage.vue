<script setup>
// 导购页（P3-C）：多轮对话 + 单轮结果卡片。
// 页面只负责展示：约束解析、状态继承、筛选与事实装配全部在后端。
// 会话 id 存在 sessionStorage，刷新页面会从 /sessions/{id} 恢复文字记录。
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import { RouterLink } from 'vue-router'
import { formatPrice, mediaUrl, shopApi } from '../api'
import { addToCart } from '../demoStore'

// 当前标签页的会话 id。用 sessionStorage 而不是 localStorage：
// 新开标签页就是一段新对话，不会两处同时改同一份状态。
const SESSION_KEY = 'tclshop.session.v1'

const message = ref('')           // 输入框内容
const result = ref(null)          // 本轮完整结果（候选/原文/轨迹/追问）
const transcript = ref([])        // 对话文字记录：[{role, content}]
const loading = ref(false)        // 请求进行中
const error = ref('')             // 请求失败提示
const sessionId = ref('')         // 后端会话 id
const chatLog = ref(null)         // 对话容器，用于自动滚到底部
const extractorMode = ref('llm')  // 'llm' 默认走真实模型（解析需求 + 组织回复，失败回退规则）/ 'rule' 纯规则、不调用模型
const addedId = ref(null)         // 刚加入购物车的 sku_id，用于按钮短暂反馈
const pendingSku = ref(null)      // 加购请求进行中的 sku_id：禁用按钮防连点
const addError = ref('')          // 加购失败文案（如 409 库存不足）
const failedSku = ref(null)       // 加购失败的 sku_id：只在该卡片下方显示错误，不刷满整页
let addedTimer = null             // 反馈文案的定时器，重复点击时先清掉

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
  // 否定条件单独展示，让用户看到「系统确实排除了」，而不是候选莫名变少。
  for (const level of c.excluded_energy_levels || []) chips.push(`排除${level}能效`)
  for (const name of c.excluded_category_names || []) chips.push(`排除${name}`)
  if (c.in_stock) chips.push('只看有货')
  if (c.scenario_name) chips.push(`${c.scenario_name}场景`)
  return chips
})

// 结构化追问：{topic, question, options:[{label,value}]}
const clarification = computed(() => result.value?.clarification || null)

// P4 场景偏好：{id, name, matched_keywords, mappings, ...}；只影响排序，不改变硬筛选。
const scenario = computed(() => result.value?.scenario || null)

// 会话进度：第几轮、已追问几次（最多 2 次，由后端保证）
const sessionMeta = computed(() => result.value?.session || null)

/** 把对话容器滚到底部，让最新消息可见。 */
function scrollToBottom() {
  nextTick(() => {
    if (chatLog.value) chatLog.value.scrollTop = chatLog.value.scrollHeight
  })
}

/** 把后端消息数组转成页面气泡；工具消息不进对话记录。 */
function toTranscript(messages) {
  return (messages || [])
    .filter((item) => item.role === 'user' || item.role === 'assistant')
    .map((item) => ({ role: item.role, content: item.content }))
}

/** 懒创建会话：第一次发送才建，避免用户只是打开页面就留下一堆空会话。 */
async function ensureSession() {
  if (sessionId.value) return
  const created = await shopApi.createSession()
  sessionId.value = created.session_id
  window.sessionStorage.setItem(SESSION_KEY, sessionId.value)
  transcript.value = toTranscript(created.messages)
  scrollToBottom()
}

/** 恢复当前标签页的会话；会话不存在（删库/换环境）时静默重来。 */
async function restoreSession() {
  const saved = window.sessionStorage.getItem(SESSION_KEY)
  if (!saved) return
  try {
    const found = await shopApi.session(saved)
    sessionId.value = saved
    transcript.value = toTranscript(found.messages)
    scrollToBottom()
  } catch {
    window.sessionStorage.removeItem(SESSION_KEY)
  }
}

/**
 * 清掉本地会话：会话 id、对话记录与本轮结果一起丢。
 * 身份切换后旧会话属于上一个用户，后端也会拒绝访问（404），
 * 所以这里不尝试迁移，直接开新对话。
 */
function clearLocalSession() {
  sessionId.value = ''
  window.sessionStorage.removeItem(SESSION_KEY)
  transcript.value = []
  result.value = null
  error.value = ''
  message.value = ''
}

/** 身份切换回调：由 App.vue 的 topbar 选择器广播。 */
function onIdentityChange() {
  clearLocalSession()
}

onMounted(() => {
  restoreSession()
  window.addEventListener('tclshop:identity-changed', onIdentityChange)
})

// 离开页面时移除监听，避免组件卸载后仍被全局事件持有。
onBeforeUnmount(() => {
  window.removeEventListener('tclshop:identity-changed', onIdentityChange)
})

/**
 * 发送一句话：先确保有会话，再追加用户气泡、请求后端、追加助手气泡。
 * 失败时把刚推入的用户气泡撤回，避免对话记录和真实状态对不上。
 */
async function send(text) {
  const value = (text ?? message.value).trim()
  if (!value || loading.value) return
  loading.value = true
  error.value = ''
  try {
    await ensureSession()
    transcript.value.push({ role: 'user', content: value })
    message.value = ''
    scrollToBottom()
    const reply = await shopApi.sessionMessage(
      sessionId.value, value, 3, extractorMode.value,
    )
    result.value = reply
    transcript.value.push({ role: 'assistant', content: reply.reply })
    scrollToBottom()
  } catch (err) {
    error.value = err.message
    if (transcript.value.at(-1)?.role === 'user') transcript.value.pop()
  } finally {
    loading.value = false
  }
}

/** 表单提交（Enter 或按钮）。 */
function submit() {
  send()
}

/** 点击示例：填入输入框并立即发送。 */
function useExample(text) {
  message.value = text
  send(text)
}

/** 点击追问选项：把选项 value 当作用户原话发回去，走同一套解析。 */
function useOption(option) {
  send(option.value)
}

/**
 * 点击放宽建议（P4）：后端给的建议带 value，点一下就把新条件发回去重试。
 * value 为空表示只能手改，按钮置灰，不制造「点了没反应」的困惑。
 */
function useRelaxation(tip) {
  if (!tip?.value || loading.value) return
  send(tip.value)
}

/** 开一段新对话：清掉本地会话 id、记录和本轮结果，立即建新会话。 */
function resetSession() {
  clearLocalSession()
  ensureSession().catch((err) => { error.value = err.message })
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
  smart_lock: '智能门锁',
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

/**
 * 加入购物车：缺货不可加；请求期间记录 pendingSku 禁用该卡片按钮。
 * 成功后在按钮上显示 1.8 秒「已加入」；失败把后端文案放到卡片下方。
 */
async function add(candidate) {
  if (!candidate.stock.in_stock || pendingSku.value) return
  pendingSku.value = candidate.sku_id
  addError.value = ''
  failedSku.value = null
  try {
    await addToCart(candidate, 1)
    addedId.value = candidate.sku_id
    window.clearTimeout(addedTimer)
    addedTimer = window.setTimeout(() => {
      addedId.value = null
    }, 1800)
  } catch (err) {
    addError.value = err.message
    failedSku.value = candidate.sku_id
  } finally {
    pendingSku.value = null
  }
}
</script>

<template>
  <div class="page section-shell guide-page">
    <header class="page-head">
      <div>
        <p class="eyebrow">智能导购 · 多轮理解</p>
        <h1>先说需求，再给有依据的候选</h1>
        <p class="page-lead">
          系统只从在售商品和说明书参数里找答案。每条推荐都带参数出处；
          参数没收录就标注「暂未收录」，没有候选就如实说明，不编造。
          一轮没问全的信息，可以下一轮接着补。
        </p>
      </div>
      <div class="session-bar">
        <span v-if="sessionMeta" class="session-meta">
          第 {{ sessionMeta.turn }} 轮 · 已追问 {{ sessionMeta.asked.length }}/2
        </span>
        <button type="button" class="btn-ghost btn-small" @click="resetSession">新会话</button>
      </div>
    </header>

    <section
      v-if="transcript.length"
      ref="chatLog"
      class="chat-log"
      aria-label="对话记录"
      aria-live="polite"
    >
      <article
        v-for="(entry, index) in transcript"
        :key="index"
        class="chat-msg"
        :class="entry.role === 'user' ? 'is-user' : 'is-assistant'"
      >
        <span class="chat-role">{{ entry.role === 'user' ? '你' : '导购' }}</span>
        <p class="chat-bubble">{{ entry.content }}</p>
      </article>
    </section>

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
            {{ extractorMode === 'llm' ? '模型解析需求并组织回复，型号、价格与出处仍来自数据库' : '规则抽取，不调用模型' }}
          </span>
        </div>
        <button type="submit" class="btn" :disabled="loading || !message.trim()">
          {{ loading ? '正在筛选…' : '继续导购' }}
        </button>
      </div>
    </form>

    <div v-if="transcript.length <= 1 && !loading" class="example-row" aria-label="示例问题">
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

    <template v-if="result">
      <section class="guide-answer" aria-live="polite">
        <div class="guide-answer-head">
          <div class="mode-chips">
            <span class="mode-chip">
              {{ result.mode === 'knowledge' ? '资料检索' : result.refused ? '无候选' : '选型结果' }}
            </span>
            <span
              v-if="scenario"
              class="mode-chip is-scenario"
              :title="`命中的场景词：${(scenario.matched_keywords || []).join('、')}。场景只影响排序，不改变筛选条件。`"
            >场景：{{ scenario.name }}</span>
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
            本轮累计 {{ constraintChips.length }} 个条件
          </span>
        </div>
        <div v-if="constraintChips.length" class="constraint-row">
          <span v-for="chip in constraintChips" :key="chip" class="constraint-chip">{{ chip }}</span>
        </div>

        <div v-if="clarification" class="clarify-box">
          <p class="clarify-question">{{ clarification.question }}</p>
          <div class="clarify-options">
            <button
              v-for="option in clarification.options"
              :key="option.value"
              type="button"
              class="clarify-chip"
              :disabled="loading"
              @click="useOption(option)"
            >{{ option.label }}</button>
          </div>
        </div>

        <template v-if="result.refused && !clarification">
          <div v-if="result.relaxations?.length" class="relax-box">
            <p class="relax-title">可以这样放宽（点一下就重试）：</p>
            <div class="relax-options">
              <button
                v-for="(tip, index) in result.relaxations"
                :key="index"
                type="button"
                class="relax-chip"
                :class="{ 'is-static': !tip.value }"
                :disabled="loading || !tip.value"
                @click="useRelaxation(tip)"
              >{{ tip.label }}</button>
            </div>
          </div>
          <p v-if="result.next_question" class="next-question">{{ result.next_question }}</p>
        </template>
        <p v-else-if="result.next_question && !clarification" class="next-question">
          {{ result.next_question }}
        </p>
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
            <span class="mock-ribbon">星澜自营</span>
          </RouterLink>

          <div class="guide-card-body">
            <div class="guide-card-head">
              <div>
                <p class="product-category">{{ candidate.category_name }}</p>
                <h3 class="guide-card-title">
                  <RouterLink :to="`/product/${candidate.product_id}`">{{ candidate.title }}</RouterLink>
                </h3>
                <p class="product-model">型号 {{ candidate.display_model || candidate.model }}</p>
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
                {{ candidate.matched_slots.length ? `命中：${candidate.matched_slots.join('、')}` : '按品类与销量排序' }}
              </span>
              <button
                type="button"
                class="btn btn-small"
                :disabled="!candidate.stock.in_stock || pendingSku === candidate.sku_id"
                @click="add(candidate)"
              >
                {{ pendingSku === candidate.sku_id ? '加入中…' : addedId === candidate.sku_id ? '已加入' : '加入购物车' }}
              </button>
            </div>
            <p v-if="addError && failedSku === candidate.sku_id" class="form-error" aria-live="polite">
              {{ addError }}
            </p>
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
        价格与库存实时同步；参数来自产品资料并保留页码出处。
        多轮只继承你明确说过的条件，最多追问 2 轮；当前理解品类、预算、
        尺寸/容量/匹数/公斤、能效与「只看有货」。
      </p>
    </template>
  </div>
</template>
