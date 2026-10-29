<script setup>
// 通用空态/错误态组件：标题 + 可选说明 + 默认插槽放操作按钮。
defineProps({
  title: { type: String, required: true },       // 主文案，例如「购物车还是空的」
  description: { type: String, default: '' },    // 补充说明，可省略
})
</script>

<template>
  <div class="empty-state">
    <span class="empty-mark" aria-hidden="true">· · ·</span>
    <h3>{{ title }}</h3>
    <p v-if="description">{{ description }}</p>
    <div class="empty-actions">
      <slot />
    </div>
  </div>
</template>
