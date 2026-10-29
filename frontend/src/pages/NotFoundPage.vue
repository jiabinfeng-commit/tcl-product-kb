<script setup>
import { RouterLink } from 'vue-router'
import EmptyState from '../components/EmptyState.vue'
</script>

<template>
  <div class="page section-shell page-list">
    <EmptyState
      title="这个页面不存在"
      description="链接可能写错了，或商品已经下架。可以回到首页重新找。"
    >
      <RouterLink to="/" class="btn">返回首页</RouterLink>
      <RouterLink to="/category" class="btn btn-ghost">浏览全部商品</RouterLink>
    </EmptyState>
  </div>
</template>
