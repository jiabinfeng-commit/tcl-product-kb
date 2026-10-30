<script setup>
// 智能客服全屏页（/guide、/aftersales）。
//
// 保留这两个路径有两个原因：
//   1. 旧链接、收藏夹里的地址不能 404；
//   2. 大屏幕/分享场景下，用户希望直接看到完整对话而不是抽屉。
// 对话逻辑与抽屉完全共用（useAgentChat + AgentPanel），
// 这里只多包一层页面标题与留白。
import { onMounted } from 'vue'
import { useRoute } from 'vue-router'
import AgentPanel from '../components/AgentPanel.vue'
import { useAgentChat } from '../agentChat'

const route = useRoute()
const chat = useAgentChat()

onMounted(async () => {
  // 支持 /guide?q=想买55寸电视 这类带问题的深链：恢复会话后直接发送
  const question = String(route.query.q || '').trim()
  if (question) await chat.send(question)
})
</script>

<template>
  <div class="xl-shell agent-page">
    <header class="agent-page-head">
      <p class="agent-page-eyebrow">XINGLAN SERVICE</p>
      <h1>智能客服</h1>
      <p>选型、答疑、查单、售后，一句话开始。回答里的型号、价格与页码都来自产品知识库与订单数据。</p>
    </header>
    <AgentPanel :chat="chat" mode="page" />
  </div>
</template>

<style scoped>
/* 页面外层只负责标题与居中；对话高度由 AgentPanel 的 page 模式决定。 */
.agent-page {
  padding: 32px 18px 56px;
}

.agent-page-head {
  max-width: 760px;
  margin: 0 auto 18px;
}

.agent-page-eyebrow {
  margin: 0 0 6px;
  font-size: 11px;
  letter-spacing: 0.18em;
  color: var(--xl-muted, #8a90a0);
}

.agent-page-head h1 {
  margin: 0 0 8px;
  font-size: 26px;
}

.agent-page-head p {
  margin: 0;
  font-size: 13.5px;
  line-height: 1.7;
  color: var(--xl-muted, #5b6270);
}

/* 手机上顶栏已经占掉不少高度：页头收紧，把空间留给对话 */
@media (max-width: 720px) {
  .agent-page {
    padding: 18px 12px 32px;
  }

  .agent-page-head {
    margin-bottom: 12px;
  }

  .agent-page-head h1 {
    font-size: 22px;
  }

  .agent-page-head p {
    font-size: 12.5px;
  }
}
</style>
