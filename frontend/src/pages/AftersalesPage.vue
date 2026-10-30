<script setup>
// 售后页（P6）：红线拦截 → 确认型号 → 说明书排障 → 显式确认后报修。
// 页面只负责展示与收集确认动作：红线判断、检索、步骤抽取、
// 工单写入全部在后端；前端不生成任何排障建议。
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import { shopApi } from '../api'

// 售后会话 id 与导购会话分开存放：两套会话的 Agent 不同，不能互相覆盖。
const SESSION_KEY = 'tclshop.aftersales.v1'

const message = ref('')        // 输入框内容
const transcript = ref([])     // 对话记录：[{role, content}]
const sessionId = ref('')      // 后端售后会话 id
const devices = ref([])        // 当前身份名下设备（mock CRM）
const result = ref(null)       // 本轮结构化结果：kind/stage/steps/sources/ticket_draft
const ticket = ref(null)       // 已创建的维修工单（确认后才有）
const loading = ref(false)     // 正在请求后端
const confirming = ref(false)  // 正在提交报修确认
const error = ref('')          // 请求失败提示
const chatLog = ref(null)      // 对话容器，用于自动滚到底部

// 常见现象示例：点击后直接发出去，减少手输。
const examples = ['电视黑屏了', '冰箱不制冷', '洗衣机不排水', '空调有异响']

// 后端返回的步骤（每步带出处）；红线与拒答时为空数组。
const steps = computed(() => result.value?.steps || [])
// 报修草稿：后端按档案预填，前端只展示与提交，不改写字段。
const draft = computed(() => result.value?.ticket_draft || null)
// 是否处于「等用户点确认」阶段：决定「确认报修」按钮是否出现。
const canConfirm = computed(() => result.value?.kind === 'ticket_draft' && !ticket.value)
// 已解决提示：展示时隐藏报修按钮，避免诱导用户重复报修。
const isResolved = computed(() => result.value?.kind === 'resolved')

/** 把对话容器滚到底部，让最新消息可见。 */
function scrollToBottom() {
  nextTick(() => {
    if (chatLog.value) chatLog.value.scrollTop = chatLog.value.scrollHeight
  })
}

/** 把后端消息数组转成页面气泡；只保留用户与助手两种角色。 */
function toTranscript(messages) {
  return (messages || [])
    .filter((item) => item.role === 'user' || item.role === 'assistant')
    .map((item) => ({ role: item.role, content: item.content }))
}

/** 懒创建会话：第一次发送才建，避免只是打开页面就留下空会话。 */
async function ensureSession() {
  if (sessionId.value) return
  const created = await shopApi.createAftersalesSession()
  sessionId.value = created.session_id
  devices.value = created.devices || []
  window.sessionStorage.setItem(SESSION_KEY, sessionId.value)
  transcript.value = toTranscript(created.messages)
  scrollToBottom()
}

/**
 * 恢复当前标签页的售后会话。
 * 会话不存在（换环境/被清理）时静默重来，不弹错误打断用户。
 */
async function restoreSession() {
  const saved = window.sessionStorage.getItem(SESSION_KEY)
  if (!saved) return
  try {
    const found = await shopApi.aftersalesSession(saved)
    sessionId.value = saved
    devices.value = found.devices || []
    transcript.value = toTranscript(found.messages)
    scrollToBottom()
  } catch {
    window.sessionStorage.removeItem(SESSION_KEY)
  }
}

/** 清掉本地会话状态；身份切换后旧会话属于上一个用户，直接丢弃。 */
function resetLocal() {
  sessionId.value = ''
  window.sessionStorage.removeItem(SESSION_KEY)
  transcript.value = []
  result.value = null
  ticket.value = null
  error.value = ''
  message.value = ''
  devices.value = []
}

/**
 * 身份切换回调：由 App.vue 的顶部选择器广播。
 * 旧会话属于上一个身份，直接丢掉并按新身份开一段新会话，
 * 这样页面上的「名下设备」立即跟着切换。
 */
function onIdentityChange() {
  resetLocal()
  ensureSession().catch((err) => { error.value = err.message })
}

/**
 * 首屏：先尝试恢复本标签页的会话；没有就当场建一段。
 * 售后页一进来就要显示「名下设备」——欢迎语里也会列出设备，
 * 所以这里不像导购页那样等第一次发送才建会话。
 */
onMounted(async () => {
  window.addEventListener('tclshop:identity-changed', onIdentityChange)
  await restoreSession()
  if (!sessionId.value) {
    ensureSession().catch((err) => { error.value = err.message })
  }
})

// 组件卸载时移除监听，避免全局事件持有已卸载组件。
onBeforeUnmount(() => {
  window.removeEventListener('tclshop:identity-changed', onIdentityChange)
})

/**
 * 发送一句话：确保有会话 → 追加用户气泡 → 请求后端 → 追加助手气泡。
 * 失败时撤回刚推入的用户气泡，保证页面记录与后端状态一致。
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
    const reply = await shopApi.aftersalesMessage(sessionId.value, value)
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

/** 点击示例现象：填入并立即发送。 */
function useExample(text) {
  message.value = text
  send(text)
}

/** 点击名下设备：把型号当作用户原话发回去，走同一套确认逻辑。 */
function useDevice(device) {
  send(device.model)
}

/** 快捷回复：解决/没解决，避免用户手打关键字。 */
function quickReply(text) {
  send(text)
}

/** 开一段新会话：清掉本地状态并立即新建，方便演示多条独立售后记录。 */
function resetSession() {
  resetLocal()
  ensureSession().catch((err) => { error.value = err.message })
}

/**
 * 确认报修：必须由用户点击触发，前端固定传 confirmed=true。
 * 成功后在页面上展示工单号；重复提交由后端幂等，不会产生第二张工单。
 */
async function confirmReport() {
  if (!sessionId.value || confirming.value) return
  confirming.value = true
  error.value = ''
  try {
    const created = await shopApi.createServiceOrder(sessionId.value)
    ticket.value = created.ticket
    // 后端同时把确认结果写进会话记录；这里补一条气泡，刷新页面后仍在。
    transcript.value.push({
      role: 'assistant',
      content: created.already
        ? `这张报修已经提交过了，工单号 ${created.ticket.order_no}。`
        : `已提交报修，工单号 ${created.ticket.order_no}，状态「${created.ticket.status_text}」。`,
    })
    scrollToBottom()
  } catch (err) {
    error.value = err.message
  } finally {
    confirming.value = false
  }
}
</script>

<template>
  <div class="page section-shell guide-page">
    <header class="page-head">
      <div>
        <p class="eyebrow">售后服务 · 智能排障</p>
        <h1>先确认机器，再按说明书排障</h1>
        <p class="page-lead">
          排障步骤只取自产品说明书的原文，每步标出文档与页码；
          说明书里没有的现象会直接说「查不到」，不用常识补答。
          拆机、电路、制冷剂、燃气四类问题一律转人工，不给自行处置建议。
        </p>
      </div>
      <div class="session-bar">
        <span class="session-meta">红线 4 类 · 报修需确认</span>
        <button type="button" class="btn-ghost btn-small" @click="resetSession">新会话</button>
      </div>
    </header>

    <section
      v-if="transcript.length"
      ref="chatLog"
      class="chat-log"
      aria-label="售后对话记录"
      aria-live="polite"
    >
      <article
        v-for="(entry, index) in transcript"
        :key="index"
        class="chat-msg"
        :class="entry.role === 'user' ? 'is-user' : 'is-assistant'"
      >
        <span class="chat-role">{{ entry.role === 'user' ? '你' : '售后' }}</span>
        <p class="chat-bubble">{{ entry.content }}</p>
      </article>
    </section>

    <form class="guide-form" @submit.prevent="submit">
      <label for="aftersales-input" class="sr-only">描述故障现象</label>
      <textarea
        id="aftersales-input"
        v-model="message"
        rows="3"
        maxlength="500"
        placeholder="例如：55T7E 开机黑屏；洗衣机不排水；冰箱不制冷"
        @keydown.enter.exact.prevent="submit"
      ></textarea>
      <div class="guide-form-foot">
        <span class="guide-hint">Enter 发送 · Shift+Enter 换行</span>
        <button type="submit" class="btn" :disabled="loading || !message.trim()">
          {{ loading ? '正在查说明书…' : '发送' }}
        </button>
      </div>
    </form>

    <div v-if="transcript.length <= 1 && !loading" class="example-row" aria-label="示例现象">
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

    <p v-if="loading" class="state-note">正在检索说明书原文…</p>
    <p v-else-if="error" class="state-note is-error">{{ error }}</p>

    <!-- 名下设备：确认型号时点一下即可，不用手打完整型号 -->
    <section v-if="devices.length" class="device-row" aria-label="名下设备">
      <span class="example-label">名下设备：</span>
      <button
        v-for="device in devices"
        :key="device.device_id"
        type="button"
        class="example-chip"
        :disabled="loading"
        @click="useDevice(device)"
      >
        {{ device.model }}（保修至 {{ device.warranty_end || '未登记' }}）
      </button>
    </section>

    <!-- 红线：固定文案，不列步骤、不带出处，强调转人工 -->
    <section v-if="result?.kind === 'redline'" class="aftersales-banner is-danger" aria-live="assertive">
      <strong>涉及安全操作，已停止给出建议</strong>
      <p>{{ result.reply }}</p>
    </section>

    <!-- 排障步骤：每步带出处；kind=excerpt 时提示是原文摘录 -->
    <section v-if="steps.length" class="guide-answer" aria-live="polite">
      <div class="guide-answer-head">
        <!-- compose=llm 表示步骤由模型从原文里挑选整理；出处仍逐条可回查 -->
        <span class="mode-chip">{{ result?.compose === 'llm' ? '按说明书整理的自检步骤' : '说明书原文步骤' }}</span>
        <span class="guide-answer-meta">共 {{ steps.length }} 步</span>
      </div>
      <ol class="step-list">
        <li v-for="step in steps" :key="step.index" class="step-item">
          <p class="step-text">{{ step.text }}</p>
          <p class="step-source">
            《{{ step.source?.doc_title || '产品资料' }}》
            {{ step.source?.page ? `第 ${step.source.page} 页` : '页码未标注' }}
            <a
              v-if="step.source?.open_url"
              :href="step.source.open_url"
              target="_blank"
              rel="noopener"
              class="source-link"
            >打开原文</a>
            <span v-if="step.kind === 'excerpt'" class="step-kind">原文摘录</span>
            <span v-else-if="step.rewritten" class="step-kind">模型改写，出处可回查</span>
          </p>
        </li>
      </ol>
      <div class="quick-replies" aria-label="排障结果反馈">
        <button type="button" class="example-chip" :disabled="loading" @click="quickReply('解决了')">解决了</button>
        <button type="button" class="example-chip" :disabled="loading" @click="quickReply('没解决')">没解决</button>
      </div>
    </section>

    <!-- 报修草稿：字段全部来自档案与已确认设备，用户确认才写库 -->
    <section v-if="draft" class="ticket-card" aria-live="polite">
      <h2 class="section-title">报修信息（待确认）</h2>
      <dl class="ticket-fields">
        <div><dt>联系人</dt><dd>{{ draft.name || '未登记' }}</dd></div>
        <div><dt>电话</dt><dd>{{ draft.phone || '未登记' }}</dd></div>
        <div><dt>型号</dt><dd>{{ draft.model }}</dd></div>
        <div><dt>现象</dt><dd>{{ draft.symptom }}</dd></div>
        <div><dt>地址</dt><dd>{{ [draft.address?.city, draft.address?.district, draft.address?.detail].filter(Boolean).join(' ') || '未登记' }}</dd></div>
        <div><dt>保修截止</dt><dd>{{ draft.warranty_end || '未登记' }}</dd></div>
      </dl>
      <p class="fine-print">草稿不是工单：只有点击「确认报修」才会写入维修工单。</p>
      <div class="ticket-actions">
        <button
          v-if="canConfirm"
          type="button"
          class="btn"
          :disabled="confirming"
          @click="confirmReport"
        >{{ confirming ? '提交中…' : '确认报修' }}</button>
        <button type="button" class="btn-ghost" :disabled="loading" @click="quickReply('取消')">取消</button>
      </div>
    </section>

    <!-- 已创建工单：展示工单号与状态，重复确认不会新建 -->
    <section v-if="ticket" class="ticket-card is-created" aria-live="polite">
      <h2 class="section-title">维修工单已创建</h2>
      <dl class="ticket-fields">
        <div><dt>工单号</dt><dd>{{ ticket.order_no }}</dd></div>
        <div><dt>型号</dt><dd>{{ ticket.model }}</dd></div>
        <div><dt>现象</dt><dd>{{ ticket.symptom }}</dd></div>
        <div><dt>状态</dt><dd><span class="status-chip is-created">{{ ticket.status_text }}</span></dd></div>
      </dl>
      <p class="fine-print">报修已登记，服务网点会在 24 小时内电话联系你，请保持电话畅通。</p>
    </section>

    <p v-if="isResolved" class="fine-print">
      问题已解决，本次没有创建工单。之后再次出现可以重新描述现象。
    </p>
  </div>
</template>
