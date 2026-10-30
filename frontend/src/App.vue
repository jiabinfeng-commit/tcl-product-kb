<script setup>
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import { RouterLink, RouterView, useRoute, useRouter } from 'vue-router'
import AgentWidget from './components/AgentWidget.vue'
import { shopApi } from './api'
import { cartCount, refreshCart, resetShopData } from './demoStore'
import { authUser, clearAuth, isLoggedIn } from './identity'

const route = useRoute()
const router = useRouter()
const main = ref(null)
const keyword = ref('')
const accountOpen = ref(false)

/**
 * 页脚「售后服务」的深链：保持当前页面，只加上 ?panel=1。
 * 只跳到 /aftersales 会让用户离开正在看的商品；打开抽屉才是电商站的常规做法。
 */
const agentPanelLink = computed(() => ({ query: { ...route.query, panel: '1' } }))

/**
 * 搜索：把关键词带到分类页，由分类页统一请求与分页。
 * 空关键词直接跳「全部商品」，不留下空的 q 参数。
 */
function search() {
  const q = keyword.value.trim()
  router.push({ name: 'category', query: q ? { q } : {} })
}

/**
 * 退出登录：先注销服务端令牌，再清本地登录态与页面缓存。
 * 注销请求失败也继续清本地，避免用户被卡在已登录界面。
 */
async function logout() {
  accountOpen.value = false
  await shopApi.logout().catch(() => {})
  clearAuth()
  resetShopData()
  router.push({ name: 'home' })
}

/** 点击页面空白处收起账户菜单。 */
function closeMenu(event) {
  if (!event.target.closest?.('.xl-account')) accountOpen.value = false
}

/** 登录态变化后重新拉购物车：登录后应看到合并后的账户购物车。 */
function onAuthChanged() {
  refreshCart().catch(() => {})
}

onMounted(() => {
  refreshCart().catch(() => {})
  window.addEventListener('xl:auth-changed', onAuthChanged)
  document.addEventListener('click', closeMenu)
})

onUnmounted(() => {
  window.removeEventListener('xl:auth-changed', onAuthChanged)
  document.removeEventListener('click', closeMenu)
})

// 路由切换后把焦点移回主区域，读屏用户不会停留在旧页面内容上。
watch(
  () => route.fullPath,
  async () => {
    accountOpen.value = false
    await nextTick()
    main.value?.focus({ preventScroll: true })
  },
)
</script>

<template>
  <a class="skip-link" href="#main">跳到主内容</a>

  <div class="xl-topbar">
    <div class="xl-shell xl-topbar-inner">
      <span>星澜官方商城 · 官方直营 · 全国联保</span>
      <span class="xl-topbar-links">
        <span>满 ¥1,999 免基础运费</span>
        <span>7 天无理由退货</span>
        <RouterLink to="/stores">线下体验店</RouterLink>
      </span>
    </div>
  </div>

  <header class="xl-header">
    <div class="xl-shell xl-header-inner">
      <RouterLink class="xl-brand" to="/" aria-label="星澜商城首页">
        <span class="xl-brand-mark" aria-hidden="true">星</span>
        <span class="xl-brand-text">
          <strong>星澜</strong>
          <small>XINGLAN</small>
        </span>
      </RouterLink>

      <form class="xl-search" role="search" @submit.prevent="search">
        <input
          v-model="keyword"
          type="search"
          maxlength="60"
          placeholder="搜索电视、空调、冰箱、洗衣机…"
          aria-label="搜索商品"
        />
        <button type="submit" aria-label="搜索">搜索</button>
      </form>

      <div class="xl-header-actions">
        <div class="xl-account">
          <button
            type="button"
            class="xl-icon-btn"
            :aria-expanded="accountOpen"
            aria-haspopup="menu"
            @click="accountOpen = !accountOpen"
          >
            <!-- 账户入口图标：线性人头轮廓，替代原来的「人」字占位 -->
            <svg
              class="xl-icon"
              viewBox="0 0 24 24"
              aria-hidden="true"
              fill="none"
              stroke="currentColor"
              stroke-width="1.5"
              stroke-linecap="round"
              stroke-linejoin="round"
            >
              <circle cx="12" cy="8" r="3.5" />
              <path d="M5.5 20c0-3.4 2.9-5.5 6.5-5.5s6.5 2.1 6.5 5.5" />
            </svg>
            <span>{{ isLoggedIn ? authUser?.nickname : '登录 / 注册' }}</span>
          </button>
          <div v-if="accountOpen" class="xl-account-menu" role="menu">
            <template v-if="isLoggedIn">
              <RouterLink to="/account" role="menuitem">个人中心</RouterLink>
              <RouterLink to="/orders" role="menuitem">我的订单</RouterLink>
              <RouterLink to="/account?tab=favorites" role="menuitem">我的收藏</RouterLink>
              <RouterLink to="/account?tab=coupons" role="menuitem">优惠券</RouterLink>
              <button type="button" role="menuitem" @click="logout">退出登录</button>
            </template>
            <template v-else>
              <RouterLink to="/login" role="menuitem">登录</RouterLink>
              <RouterLink to="/register" role="menuitem">注册新账号</RouterLink>
            </template>
          </div>
        </div>

        <RouterLink class="xl-icon-btn" to="/account?tab=favorites">
          <!-- 收藏图标：线性心形，和账户、购物车同一套描边 -->
          <svg
            class="xl-icon"
            viewBox="0 0 24 24"
            aria-hidden="true"
            fill="none"
            stroke="currentColor"
            stroke-width="1.5"
            stroke-linecap="round"
            stroke-linejoin="round"
          >
            <path d="M12 19.5S4.5 15.2 4.5 10a3.9 3.9 0 0 1 7.5-1.7A3.9 3.9 0 0 1 19.5 10c0 5.2-7.5 9.5-7.5 9.5Z" />
          </svg>
          <span>收藏</span>
        </RouterLink>

        <RouterLink class="xl-icon-btn xl-cart-btn" to="/cart">
          <!-- 购物车图标：线性手提袋，与 DJI 店头的细描边一致 -->
          <svg
            class="xl-icon"
            viewBox="0 0 24 24"
            aria-hidden="true"
            fill="none"
            stroke="currentColor"
            stroke-width="1.5"
            stroke-linecap="round"
            stroke-linejoin="round"
          >
            <path d="M5.5 8h13l-1 12h-11l-1-12Z" />
            <path d="M9 8V6.5a3 3 0 0 1 6 0V8" />
          </svg>
          <span>购物车</span>
          <span v-if="cartCount" class="xl-cart-count" aria-label="购物车商品件数">
            {{ cartCount }}
          </span>
        </RouterLink>
      </div>
    </div>

    <nav class="xl-nav" aria-label="主导航">
      <div class="xl-shell xl-nav-inner">
        <RouterLink to="/" exact-active-class="is-active">首页</RouterLink>
        <RouterLink to="/category" active-class="is-active">全部商品</RouterLink>
        <RouterLink to="/category/tv" active-class="is-active">电视</RouterLink>
        <RouterLink to="/category/air_conditioner" active-class="is-active">空调</RouterLink>
        <RouterLink to="/category/refrigerator" active-class="is-active">冰箱</RouterLink>
        <RouterLink to="/category/washer" active-class="is-active">洗衣机</RouterLink>
        <RouterLink to="/category/monitor" active-class="is-active">显示器</RouterLink>
      </div>
    </nav>
  </header>

  <main id="main" ref="main" tabindex="-1" class="xl-main">
    <RouterView />
  </main>

  <footer class="xl-footer">
    <div class="xl-shell">
      <div class="xl-footer-promises">
        <div><strong>送装一体</strong><span>大家电送货上门并安装</span></div>
        <div><strong>全国联保</strong><span>整机三年 · 核心部件更长</span></div>
        <div><strong>7 天无理由</strong><span>签收次日起算，退换无忧</span></div>
        <div><strong>以旧换新</strong><span>旧机折价，上门回收</span></div>
      </div>
      <div class="xl-footer-main">
        <div>
          <p class="xl-footer-brand">星澜 XINGLAN</p>
          <p class="xl-footer-copy">
            星澜家居科技旗下官方商城。商品参数与说明出处来自产品知识库，
            参数查不到时如实标注，不用推测值补位。
          </p>
        </div>
        <nav class="xl-footer-links" aria-label="页脚导航">
          <RouterLink to="/category">全部商品</RouterLink>
          <RouterLink to="/cart">购物车</RouterLink>
          <RouterLink to="/orders">我的订单</RouterLink>
          <RouterLink to="/account">个人中心</RouterLink>
          <RouterLink to="/stores">门店与体验</RouterLink>
          <!-- 页脚售后入口直接唤起右下角客服抽屉，不打断当前浏览 -->
          <RouterLink :to="agentPanelLink">售后服务</RouterLink>
        </nav>
      </div>
      <p class="xl-footer-bottom">© 2026 星澜家居科技有限公司 · 沪ICP备 2026000000 号</p>
    </div>
  </footer>

  <!-- 智能客服悬浮入口：全站常驻（全屏对话页自身会隐藏） -->
  <AgentWidget />
</template>
