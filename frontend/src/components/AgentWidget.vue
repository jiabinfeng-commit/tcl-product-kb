<script setup>
// 右下角悬浮入口 + 侧边抽屉（P10）。
//
// 为什么做成悬浮入口而不是导航栏：
// 导购/售后是「随时想问一句」的能力，不像商品分类那样需要常驻一级导航；
// 电商站普遍用悬浮客服按钮承载这类入口（用户已形成预期）。
//
// 交互要点：
//   · 桌面：右侧 420px 抽屉；移动端：底部 90vh 面板
//   · Esc / 点遮罩 关闭；关闭后焦点回到悬浮按钮
//   · ?panel=1 可直接打开（页脚「售后服务」等入口用它做深链）
//   · 手机关闭时收到回答 → 按钮上出红点
//   · 全屏页（/guide、/aftersales）本身就在对话里，不再显示悬浮按钮
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import AgentPanel from './AgentPanel.vue'
import { useAgentChat } from '../agentChat'

const route = useRoute()
const router = useRouter()
const chat = useAgentChat()

const open = ref(false)        // 抽屉是否展开
const unread = ref(false)      // 关闭状态下收到了新回答
const hint = ref(false)        // 首次进入的引导气泡
const launcher = ref(null)     // 悬浮按钮，关闭时把焦点还给它
const panelHost = ref(null)    // 抽屉容器，打开时把焦点移进去

/** 全屏对话页（meta.agent）自己不显示悬浮入口，否则会和页面内容重复。 */
const hidden = computed(() => Boolean(route.meta.agent))

/** 打开抽屉：清未读、隐藏引导、下次渲染后聚焦。 */
async function show() {
  open.value = true
  unread.value = false
  hint.value = false
  if (route.query.panel !== undefined) {
    // 深链打开后把参数摘掉，避免刷新又被强制打开
    router.replace({ query: { ...route.query, panel: undefined } })
  }
  await nextTick()
  panelHost.value?.querySelector('textarea')?.focus()
}

/** 关闭抽屉：焦点回到悬浮按钮，键盘用户不会「丢焦点」。 */
async function hide() {
  open.value = false
  await nextTick()
  launcher.value?.focus()
}

/** Esc 关闭：只在抽屉打开时监听，避免污染其他页面的快捷键。 */
function onKeydown(event) {
  if (event.key === 'Escape' && open.value) hide()
}

/**
 * 关闭状态下新出现助手回答 → 打红点。
 * 判断依据：抽屉没开、最后一条是助手消息、且带正文。
 */
watch(
  () => chat.messages.value.length,
  () => {
    if (open.value) return
    const last = chat.messages.value[chat.messages.value.length - 1]
    if (last && last.role === 'assistant' && last.text) unread.value = true
  },
)

// 换页面时收起抽屉：用户点导航说明他要去别处，不该被遮罩挡住。
// 只看 path 不看 fullPath：show() 会把自己加的 ?panel=1 从地址栏摘掉，
// 若监听 fullPath，这次「清理参数」就会被当成换页，抽屉刚开就被关。
watch(() => route.path, () => { open.value = false })

// ?panel=1 深链：首屏直接展开。
watch(
  () => route.query.panel,
  (value) => { if (value !== undefined && !hidden.value) show() },
  { immediate: true },
)

/** 首次进入的引导：只在桌面显示一次，7 天内不再打扰。 */
const HINT_KEY = 'xl_agent_hint'
function scheduleHint() {
  const last = Number(localStorage.getItem(HINT_KEY) || 0)
  if (Date.now() - last < 7 * 86400_000) return
  setTimeout(() => {
    if (!open.value && !hidden.value) hint.value = true
  }, 2500)
  setTimeout(() => { hint.value = false }, 9000)
  localStorage.setItem(HINT_KEY, String(Date.now()))
}

onMounted(() => {
  document.addEventListener('keydown', onKeydown)
  scheduleHint()
})

onUnmounted(() => {
  document.removeEventListener('keydown', onKeydown)
})
</script>

<template>
  <div v-if="!hidden" class="agent-widget">
    <!-- 遮罩：点击即关闭；透明度只在抽屉展开时生效 -->
    <div
      v-if="open"
      class="agent-overlay"
      aria-hidden="true"
      @click="hide"
    />

    <!-- 抽屉外壳：桌面右侧滑入，移动端底部弹出（样式见 styles.css） -->
    <div
      v-if="open"
      ref="panelHost"
      class="agent-drawer"
      role="dialog"
      aria-modal="true"
      aria-label="智能客服"
    >
      <AgentPanel :chat="chat" mode="drawer" autofocus @close="hide" />
    </div>

    <div v-if="hint" class="agent-hint" role="status">
      选型、查单、售后，都可以问一句
    </div>

    <button
      ref="launcher"
      type="button"
      class="agent-launcher"
      :aria-expanded="open"
      aria-label="打开智能客服"
      @click="open ? hide() : show()"
    >
      <!-- 对话气泡图标：与站内其他线性图标同一套描边 -->
      <svg
        viewBox="0 0 24 24"
        aria-hidden="true"
        fill="none"
        stroke="currentColor"
        stroke-width="1.6"
        stroke-linecap="round"
        stroke-linejoin="round"
      >
        <path d="M4.5 6.5h15v9h-8.5L7 19v-3.5H4.5z" />
        <path d="M9 11h6" />
      </svg>
      <span v-if="unread" class="agent-unread" aria-label="有新回答" />
    </button>
  </div>
</template>
