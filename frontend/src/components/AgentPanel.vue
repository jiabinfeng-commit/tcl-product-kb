<script setup>
// 智能客服的对话主体：消息时间线 + 输入区。
//
// 抽屉（AgentWidget）与全屏页（AgentPage）共用这一个组件，差别只有
// mode 与外壳：抽屉要关闭按钮，全屏页不需要。
// 所有网络与状态逻辑在 useAgentChat 里，这里只负责渲染与交互。
import { nextTick, onMounted, ref, watch } from 'vue'

const props = defineProps({
  chat: { type: Object, required: true },        // useAgentChat() 的返回值
  mode: { type: String, default: 'drawer' },     // drawer | page
  autofocus: { type: Boolean, default: false },  // 打开抽屉时聚焦输入框
})

const emit = defineEmits(['close'])

const draft = ref('')            // 输入框内容
const listRef = ref(null)        // 消息列表容器，用于自动滚到底
const inputRef = ref(null)       // 输入框，打开抽屉时聚焦

// 三个快捷入口：覆盖「选型 / 查单 / 售后」三条主路径。
const QUICK = [
  '想买 55 寸电视，预算 4000 以内',
  '帮我看看订单到哪了',
  '空调不制冷了怎么办',
]

/** 滚到底部：新消息与流式追加时都要跟随，否则用户要手动往下翻。 */
async function scrollToBottom() {
  await nextTick()
  const el = listRef.value
  if (el) el.scrollTop = el.scrollHeight
}

/** 发送：清空输入框，交给 chat.send；失败文案由 chat.error 展示。 */
async function submit() {
  const text = draft.value.trim()
  if (!text) return
  draft.value = ''
  await props.chat.send(text)
  await scrollToBottom()
}

/** 点快捷入口：等价于用户自己说了这句话。 */
async function quick(text) {
  if (props.chat.busy.value) return
  draft.value = text
  await submit()
}

/**
 * 点「确认 / 取消」：本质上还是发一句用户消息。
 * 为什么不做成专用接口：确认必须走同一张图，图才知道草稿长什么样；
 * 另开接口就等于给前端开了一条能直接写库的路。
 */
async function decide(word) {
  if (props.chat.busy.value) return
  draft.value = ''
  await props.chat.send(word)
  await scrollToBottom()
}

/** Enter 发送、Shift+Enter 换行：与常见客服窗口一致。 */
function onKeydown(event) {
  if (event.key === 'Enter' && !event.shiftKey) {
    event.preventDefault()
    submit()
  }
}

/** 依据条目的展示文案：文档名 + 页码是核心，值放后面补充。 */
function evidenceText(item) {
  const source = [item.doc_title, item.page ? `第 ${item.page} 页` : '']
    .filter(Boolean)
    .join(' ')
  const value = item.value ? ` · ${item.value}` : ''
  return source ? `${source}${value}` : String(item.value || item.name || '')
}

// 消息变化就跟随滚动：工具时间线展开、正文追加都算变化。
watch(
  () => props.chat.messages.value.length,
  scrollToBottom,
)

onMounted(async () => {
  await props.chat.ensureSession()
  await props.chat.restore()
  await scrollToBottom()
  if (props.autofocus) inputRef.value?.focus()
})
</script>

<template>
  <section class="agent-panel" :class="`agent-panel-${mode}`" aria-label="智能客服对话">
    <!-- 抽屉自带标题；全屏页的标题在 AgentPage 里，这里不重复一遍 -->
    <header v-if="mode === 'drawer'" class="agent-head">
      <div>
        <p class="agent-eyebrow">XINGLAN SERVICE</p>
        <h2>智能客服</h2>
        <p class="agent-sub">选型 · 答疑 · 查单 · 售后</p>
      </div>
      <button
        type="button"
        class="agent-close"
        aria-label="关闭智能客服"
        @click="emit('close')"
      >
        ×
      </button>
    </header>

    <div ref="listRef" class="agent-list" role="log" aria-live="polite">
      <div
        v-for="message in chat.messages.value"
        :key="message.id"
        class="agent-row"
        :class="`agent-row-${message.role}`"
      >
        <!-- 工具调用折叠成一行时间线：用户关心「查了什么」，不关心原始 JSON -->
        <details v-if="message.tools?.length" class="agent-tools">
          <summary>查询过程（{{ message.tools.length }} 步）</summary>
          <ul>
            <li v-for="tool in message.tools" :key="tool.id" :class="{ 'is-failed': !tool.ok }">
              <span class="agent-tool-name">{{ tool.summary }}</span>
              <span class="agent-tool-result">{{ tool.done ? tool.result : '查询中…' }}</span>
            </li>
          </ul>
        </details>

        <p v-if="message.text" class="agent-bubble">{{ message.text }}</p>

        <!-- 等待首字节时的占位，避免用户以为没点上 -->
        <p v-if="message.pending && !message.text" class="agent-bubble agent-bubble-wait">
          正在查询…
        </p>

        <!-- 确认闸门：写操作只到这里为止，按钮点的还是「发一句话」，
             真正的提交在同一张图的 commit 节点里，前端拿不到草稿令牌 -->
        <!-- 正文里已经有一句「要把它加入购物车吗？…」，卡片只放按钮，不再重复一遍 -->
        <div
          v-if="message.confirm"
          class="agent-confirm"
          :aria-label="message.confirm.summary"
        >
          <div class="agent-confirm-actions">
            <button
              type="button"
              class="agent-confirm-ok"
              :disabled="chat.busy.value"
              @click="decide('确认')"
            >
              确认
            </button>
            <button
              type="button"
              class="agent-confirm-cancel"
              :disabled="chat.busy.value"
              @click="decide('取消')"
            >
              取消
            </button>
          </div>
        </div>

        <details v-if="message.evidence?.length" class="agent-evidence">
          <summary>依据（{{ message.evidence.length }} 条）</summary>
          <ul>
            <li v-for="(item, index) in message.evidence" :key="index">
              <a v-if="item.open_url" :href="item.open_url" target="_blank" rel="noopener">
                {{ evidenceText(item) }}
              </a>
              <span v-else>{{ evidenceText(item) }}</span>
            </li>
          </ul>
        </details>

        <p v-if="message.degraded" class="agent-degraded">
          这次用了标准回答（自动校验没通过模型版），事实仍然来自知识库。
        </p>
      </div>

      <!-- 首次进入的快捷入口：放在欢迎语下方靠近输入框，对话一开始就不再占地方 -->
      <div v-if="chat.messages.value.length <= 1" class="agent-quick">
        <button v-for="item in QUICK" :key="item" type="button" @click="quick(item)">
          {{ item }}
        </button>
      </div>
    </div>

    <form class="agent-input" @submit.prevent="submit">
      <textarea
        ref="inputRef"
        v-model="draft"
        rows="1"
        maxlength="500"
        placeholder="说说你的需求，比如「3000 到 4000 的电视」"
        aria-label="输入你的问题"
        @keydown="onKeydown"
      />
      <button type="submit" class="agent-send" :disabled="chat.busy.value || !draft.trim()">
        {{ chat.busy.value ? '查询中' : '发送' }}
      </button>
    </form>
    <p class="agent-note">回答里的型号、价格与页码都会标注出处；查不到会直接说没有。</p>
  </section>
</template>

<style scoped>
/* 对话主体：高度占满外壳，消息区自己滚动，输入区固定在底部。 */
.agent-panel {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
  background: #fff;
}

.agent-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  padding: 20px 20px 14px;
  border-bottom: 1px solid var(--xl-line, #e8eaef);
}

.agent-eyebrow {
  margin: 0 0 4px;
  font-size: 10px;
  letter-spacing: 0.16em;
  color: var(--xl-muted, #8a90a0);
}

.agent-head h2 {
  margin: 0;
  font-size: 18px;
  line-height: 1.2;
}

.agent-sub {
  margin: 4px 0 0;
  font-size: 12px;
  color: var(--xl-muted, #6b7280);
}

.agent-close {
  border: 0;
  background: transparent;
  font-size: 24px;
  line-height: 1;
  color: var(--xl-muted, #6b7280);
  cursor: pointer;
  padding: 2px 6px;
}

.agent-list {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 16px 16px 8px;
  display: flex;
  flex-direction: column;
  gap: 12px;
  background: #fafbfc;
}

.agent-quick {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 4px;
}

.agent-quick button {
  border: 1px solid var(--xl-line, #e2e5eb);
  background: #fff;
  border-radius: 999px;
  padding: 7px 12px;
  font-size: 12px;
  color: var(--xl-ink, #14213a);
  cursor: pointer;
}

.agent-quick button:hover {
  border-color: var(--xl-blue, #1a5cff);
  color: var(--xl-blue, #1a5cff);
}

.agent-row {
  display: flex;
  flex-direction: column;
  gap: 6px;
  max-width: 100%;
}

.agent-row-user {
  align-items: flex-end;
}

.agent-bubble {
  margin: 0;
  padding: 10px 13px;
  border-radius: 14px;
  font-size: 13.5px;
  line-height: 1.65;
  white-space: pre-wrap;
  word-break: break-word;
  background: #fff;
  border: 1px solid var(--xl-line, #e8eaef);
  max-width: 92%;
}

.agent-row-user .agent-bubble {
  background: var(--xl-blue, #1a5cff);
  border-color: transparent;
  color: #fff;
}

.agent-bubble-wait {
  color: var(--xl-muted, #8a90a0);
}

.agent-tools,
.agent-evidence {
  font-size: 12px;
  color: var(--xl-muted, #6b7280);
  background: #f2f4f7;
  border-radius: 10px;
  padding: 8px 10px;
  max-width: 100%;
}

.agent-tools ul,
.agent-evidence ul {
  margin: 6px 0 0;
  padding-left: 16px;
  display: grid;
  gap: 4px;
}

.agent-tools li {
  display: flex;
  justify-content: space-between;
  gap: 10px;
}

.agent-tools li.is-failed .agent-tool-result {
  color: #b42318;
}

.agent-tool-name {
  color: var(--xl-ink, #14213a);
}

.agent-evidence a {
  color: var(--xl-blue, #1a5cff);
  text-decoration: none;
}

.agent-evidence a:hover {
  text-decoration: underline;
}

.agent-degraded {
  margin: 0;
  font-size: 11.5px;
  color: #8a6d3b;
}

/* 确认闸门：跟着助手气泡走，宽度与气泡一致，不像输入框那样撑满 */
.agent-confirm {
  display: inline-flex;
  padding: 10px 12px;
  border: 1px solid var(--xl-line, #e2e5eb);
  border-radius: 12px;
  background: #f5f8ff;
}

.agent-confirm-actions {
  display: flex;
  gap: 8px;
}

.agent-confirm-actions button {
  padding: 6px 16px;
  border-radius: 999px;
  font-size: 12.5px;
  cursor: pointer;
}

.agent-confirm-ok {
  border: 1px solid var(--xl-blue, #1a5cff);
  background: var(--xl-blue, #1a5cff);
  color: #fff;
}

.agent-confirm-cancel {
  border: 1px solid var(--xl-line, #e2e5eb);
  background: #fff;
  color: var(--xl-muted, #6b7688);
}

.agent-confirm-actions button:disabled {
  opacity: .55;
  cursor: default;
}

.agent-input {
  display: flex;
  gap: 8px;
  align-items: flex-end;
  padding: 12px 16px 6px;
  border-top: 1px solid var(--xl-line, #e8eaef);
  background: #fff;
}

.agent-input textarea {
  flex: 1;
  resize: none;
  min-height: 40px;
  max-height: 108px;
  padding: 10px 12px;
  border: 1px solid var(--xl-line, #e2e5eb);
  border-radius: 12px;
  font: inherit;
  font-size: 13.5px;
  line-height: 1.5;
  outline: none;
}

.agent-input textarea:focus {
  border-color: var(--xl-blue, #1a5cff);
}

.agent-send {
  height: 40px;
  padding: 0 18px;
  border: 0;
  border-radius: 12px;
  background: var(--xl-blue, #1a5cff);
  color: #fff;
  font-size: 13.5px;
  cursor: pointer;
}

.agent-send:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.agent-note {
  margin: 0;
  padding: 0 16px 12px;
  font-size: 11px;
  color: var(--xl-muted, #9aa1ae);
}

/* 全屏模式：内容居中，最大宽度与商品页一致，避免一行拉得过长。
   高度扣掉顶栏 + 页头，保证输入框不用滚动就能看见。 */
.agent-panel-page {
  max-width: 760px;
  margin: 0 auto;
  height: calc(100vh - 320px);
  min-height: 480px;
  border: 1px solid var(--xl-line, #e8eaef);
  border-radius: 18px;
  overflow: hidden;
}

@media (max-width: 720px) {
  .agent-panel-page {
    height: calc(100dvh - 300px);
    min-height: 380px;
    border-radius: 14px;
  }
}
</style>
