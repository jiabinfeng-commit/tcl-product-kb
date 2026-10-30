<script setup>
import { nextTick, onMounted, ref, watch } from 'vue'
import { RouterLink, RouterView, useRoute } from 'vue-router'
import { cartCount, refreshCart, refreshOrders, resetShopData } from './demoStore'
import { currentUserId, demoUsers, setCurrentUser } from './identity'
import { knowledgeBaseUrl } from './api'

const route = useRoute()
const main = ref(null)

/**
 * 切换演示身份（P4 mock 登录）。
 * 购物车与订单是身份私有数据：先清掉页面上的旧副本，再切换身份、
 * 按新身份重新拉取（各身份有自己的购物车令牌）。
 * 导购会话由 GuidePage 监听事件后重建。
 * 拉取失败只体现在页面错误提示里，不阻断切换。
 */
async function switchUser(event) {
  resetShopData()
  setCurrentUser(event.target.value)
  await Promise.allSettled([refreshCart(), refreshOrders()])
}

// 首屏也拉一次：刷新页面后直接显示服务端购物车与订单，而不是空列表。
onMounted(() => {
  Promise.allSettled([refreshCart(), refreshOrders()])
})

// 路由切换后把焦点移回主区域，读屏用户不会停留在旧页面内容上。
// preventScroll 避免焦点移动打断浏览器的滚动恢复。
watch(
  () => route.fullPath,
  async () => {
    await nextTick()
    main.value?.focus({ preventScroll: true })
  },
)
</script>

<template>
  <a class="skip-link" href="#main">跳到主内容</a>

  <p class="demo-strip" role="note">
    演示站：商品价格、库存与促销均为模拟数据（<code>is_mock</code>），不代表真实经营信息。
  </p>

  <header class="site-header">
    <div class="nav-shell">
      <RouterLink class="brand" to="/" aria-label="TCL 家电商城首页">
        <span class="brand-mark">TCL</span>
        <span class="brand-divider" aria-hidden="true"></span>
        <span class="brand-name">家电商城</span>
      </RouterLink>

      <nav class="main-nav" aria-label="主导航">
        <RouterLink to="/" class="nav-link" exact-active-class="is-active">首页</RouterLink>
        <RouterLink to="/guide" class="nav-link" active-class="is-active">导购</RouterLink>
        <RouterLink to="/aftersales" class="nav-link" active-class="is-active">售后</RouterLink>
        <RouterLink to="/stores" class="nav-link" active-class="is-active">门店</RouterLink>
        <RouterLink to="/category" class="nav-link" active-class="is-active">全部商品</RouterLink>
        <RouterLink to="/cart" class="nav-link" active-class="is-active">
          购物车
          <span v-if="cartCount" class="count-badge" aria-label="购物车商品件数">{{ cartCount }}</span>
        </RouterLink>
        <RouterLink to="/orders" class="nav-link" active-class="is-active">订单</RouterLink>
        <a :href="knowledgeBaseUrl" class="nav-link nav-link-muted">产品知识库</a>
      </nav>

      <label class="identity-picker" title="演示身份：会话、购物车与订单按身份隔离">
        <span class="identity-label">身份</span>
        <select :value="currentUserId" aria-label="切换演示身份" @change="switchUser">
          <option v-for="user in demoUsers" :key="user.id" :value="user.id">
            {{ user.name }}
          </option>
        </select>
      </label>
    </div>
  </header>

  <main id="main" ref="main" tabindex="-1" class="site-main">
    <RouterView />
  </main>

  <footer class="site-footer">
    <div class="footer-shell">
      <div>
        <p class="footer-brand">TCL 家电商城 · 演示站</p>
        <p class="footer-copy">
          商品参数与出处来自产品知识库；价格、库存、门店与促销为演示数据。
          参数查不到时如实标注，不用推测值补位。
        </p>
      </div>
      <nav class="footer-links" aria-label="页脚导航">
        <RouterLink to="/category">全部商品</RouterLink>
        <RouterLink to="/cart">购物车</RouterLink>
        <RouterLink to="/orders">订单</RouterLink>
        <RouterLink to="/stores">门店与留资</RouterLink>
        <RouterLink to="/admin/leads">留资工作台</RouterLink>
        <a :href="knowledgeBaseUrl">产品知识库</a>
      </nav>
    </div>
  </footer>
</template>
