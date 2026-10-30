// 智能客服会话状态（P10）：抽屉与全屏页共用一份逻辑。
//
// 为什么抽成 composable 而不是写在组件里：
// 悬浮抽屉和 /guide 全屏页是同一套对话，只是外壳不同；逻辑写两份就会
// 出现「抽屉里能恢复会话、全屏页不能」这类不一致。
//
// 流式读取用 fetch + ReadableStream，而不是 EventSource：
// EventSource 只能发 GET，而发消息必须 POST（消息体在 body 里）。

import { computed, ref } from 'vue'
import { agentApi } from './api'

/** sessionStorage 的键：刷新页面后靠它恢复同一个会话。 */
const SESSION_KEY = 'xl_agent_session'

/**
 * 把 SSE 文本块解析成 {event, data} 列表。
 * 不完整的尾块留在 buffer 里，等下一次 chunk 拼上再解析。
 */
function parseSseChunk(buffer) {
  const events = []
  let index = buffer.indexOf('\n\n')
  while (index >= 0) {
    const raw = buffer.slice(0, index)
    buffer = buffer.slice(index + 2)
    let name = ''
    let data = ''
    for (const line of raw.split('\n')) {
      if (line.startsWith('event: ')) name = line.slice(7).trim()
      else if (line.startsWith('data: ')) data += line.slice(6)
    }
    if (name) {
      try {
        events.push({ event: name, data: data ? JSON.parse(data) : {} })
      } catch {
        // 半截 JSON 不该让整轮失败：丢掉这条，后续事件继续
      }
    }
    index = buffer.indexOf('\n\n')
  }
  return { events, rest: buffer }
}

/**
 * 创建一份对话状态。
 * 返回：
 *   messages   气泡列表（user / assistant，助手气泡里带工具时间线与依据）
 *   status     idle | sending，用于禁用输入框与显示「正在查询」
 *   send       发送一句话
 *   restore    从 sessionStorage 恢复会话历史
 *   reset      开新会话
 */
export function useAgentChat() {
  const messages = ref([])        // 气泡列表
  const status = ref('idle')      // idle | sending
  const sessionId = ref('')       // 当前会话 id
  const error = ref('')           // 最近一次错误文案

  /** 当前是否正在等待回答。 */
  const busy = computed(() => status.value === 'sending')

  /** 生成气泡 id：前端只用于 v-for key，不参与后端逻辑。 */
  function nextId() {
    return `m_${Date.now()}_${Math.random().toString(16).slice(2, 8)}`
  }

  /** 确保会话存在：没有就新建，并把 id 记进 sessionStorage。 */
  async function ensureSession() {
    if (sessionId.value) return sessionId.value
    const stored = sessionStorage.getItem(SESSION_KEY)
    if (stored) {
      // 先假设能恢复；真正失效时 restore() 会清掉并重新建
      sessionId.value = stored
      return stored
    }
    const created = await agentApi.createSession()
    sessionId.value = created.session_id
    sessionStorage.setItem(SESSION_KEY, created.session_id)
    messages.value = [{ id: nextId(), role: 'assistant', text: created.greeting, evidence: [], tools: [] }]
    return sessionId.value
  }

  /** 从后端投影恢复历史消息（刷新页面 / 重新打开抽屉时）。 */
  async function restore() {
    const stored = sessionStorage.getItem(SESSION_KEY)
    if (!stored) return
    try {
      const session = await agentApi.session(stored)
      sessionId.value = session.session_id
      // 刚建的会话在后端还没有消息：用后端返回的欢迎语补一条，
      // 否则刷新/重开抽屉后对话区是一片空白。
      if (!session.messages?.length) {
        messages.value = session.greeting
          ? [{ id: nextId(), role: 'assistant', text: session.greeting, evidence: [], tools: [] }]
          : []
        return
      }
      messages.value = session.messages.map((item) => ({
        id: nextId(),
        role: item.role,
        text: item.content,
        evidence: item.payload?.evidence || [],
        tools: [],
        degraded: Boolean(item.payload?.degraded),
      }))
    } catch {
      // 会话过期或不属于当前身份：清掉本地记录，下一次发送时新建
      sessionStorage.removeItem(SESSION_KEY)
      sessionId.value = ''
      messages.value = []
    }
  }

  /** 开一个新会话（清掉本地记录）。 */
  async function reset() {
    sessionStorage.removeItem(SESSION_KEY)
    sessionId.value = ''
    messages.value = []
    error.value = ''
    await ensureSession()
  }

  /**
   * 发送一句话并处理 SSE 事件。
   * 事件到气泡的映射：
   *   turn.start   → 插入助手占位气泡
   *   tool.call    → 占位气泡的工具列表新增一行（pending）
   *   tool.result  → 对应行填结果
   *   answer.delta → 追加正文
   *   answer.final → 写入依据与是否降级
   *   error        → 显示错误文案，气泡标记失败
   */
  async function send(text) {
    const content = (text || '').trim()
    if (!content || busy.value) return
    error.value = ''
    await ensureSession()
    messages.value.push({ id: nextId(), role: 'user', text: content, evidence: [], tools: [] })
    const reply = {
      id: nextId(), role: 'assistant', text: '', evidence: [], tools: [],
      degraded: false, pending: true,
    }
    messages.value.push(reply)
    status.value = 'sending'
    try {
      await agentApi.sendMessage(sessionId.value, content, (event, data) => {
        if (event === 'tool.call') {
          reply.tools.push({
            id: data.id, name: data.name, summary: data.args_summary,
            result: '', ok: true, done: false,
          })
        } else if (event === 'tool.result') {
          const line = reply.tools.find((item) => item.id === data.id)
            || reply.tools[reply.tools.length - 1]
          if (line) {
            line.result = data.summary
            line.ok = Boolean(data.ok)
            line.done = true
          }
        } else if (event === 'answer.delta') {
          reply.text += data.text || ''
        } else if (event === 'answer.final') {
          reply.text = data.text || reply.text
          reply.evidence = data.evidence || []
          reply.degraded = Boolean(data.degraded)
        } else if (event === 'error') {
          reply.text = reply.text || data.message || '这次回答失败了，请再试一次。'
          reply.failed = true
        }
      })
    } catch (err) {
      reply.text = reply.text || err.message
      reply.failed = true
      error.value = err.message
    } finally {
      reply.pending = false
      status.value = 'idle'
    }
  }

  return { messages, status, busy, sessionId, error, send, restore, reset, ensureSession }
}
