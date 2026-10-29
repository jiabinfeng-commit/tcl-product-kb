<script setup>
defineProps({
  title: { type: String, required: true },
  description: { type: String, default: '' },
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
