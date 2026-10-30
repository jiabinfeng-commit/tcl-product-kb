import { createRouter, createWebHistory } from 'vue-router'
import HomePage from './pages/HomePage.vue'
import CategoryPage from './pages/CategoryPage.vue'
import ProductPage from './pages/ProductPage.vue'
import CartPage from './pages/CartPage.vue'
import CheckoutPage from './pages/CheckoutPage.vue'
import OrdersPage from './pages/OrdersPage.vue'
import OrderDetailPage from './pages/OrderDetailPage.vue'
import LoginPage from './pages/LoginPage.vue'
import RegisterPage from './pages/RegisterPage.vue'
import AccountPage from './pages/AccountPage.vue'
// P10：导购与售后合并为同一个智能客服（全屏页），对话逻辑与右下角抽屉共用。
// 旧的 GuidePage / AftersalesPage 仍保留在 pages 下（旧接口继续可用），
// 但不再挂到路由上，避免出现两套入口、两套状态。
import AgentPage from './pages/AgentPage.vue'
import StoresPage from './pages/StoresPage.vue'
import AdminLeadsPage from './pages/AdminLeadsPage.vue'
import NotFoundPage from './pages/NotFoundPage.vue'
import { isLoggedIn } from './identity'

// 路由表。history 模式配合 BASE_URL：生产环境商城挂在 /shop/ 下，
// 直接访问 /shop/product/12 也能由后端回落到 index.html。
// meta.requiresAuth 的页面未登录时跳到登录页，并带上回跳地址。
const router = createRouter({
  history: createWebHistory(import.meta.env.BASE_URL),
  routes: [
    { path: '/', name: 'home', component: HomePage },
    // 两个旧路径都指向智能客服全屏页；meta.agent 让悬浮入口在这些页面隐藏。
    { path: '/guide', name: 'guide', component: AgentPage, meta: { agent: true } },
    { path: '/aftersales', name: 'aftersales', component: AgentPage, meta: { agent: true } },
    { path: '/stores', name: 'stores', component: StoresPage },
    { path: '/admin/leads', name: 'admin-leads', component: AdminLeadsPage },
    { path: '/category/:id?', name: 'category', component: CategoryPage },
    { path: '/product/:id', name: 'product', component: ProductPage, props: true },
    { path: '/cart', name: 'cart', component: CartPage },
    {
      path: '/checkout',
      name: 'checkout',
      component: CheckoutPage,
      meta: { requiresAuth: true },
    },
    {
      path: '/orders',
      name: 'orders',
      component: OrdersPage,
      meta: { requiresAuth: true },
    },
    {
      path: '/orders/:id',
      name: 'order-detail',
      component: OrderDetailPage,
      props: true,
      meta: { requiresAuth: true },
    },
    { path: '/login', name: 'login', component: LoginPage },
    { path: '/register', name: 'register', component: RegisterPage },
    {
      path: '/account',
      name: 'account',
      component: AccountPage,
      meta: { requiresAuth: true },
    },
    { path: '/:pathMatch(.*)*', name: 'not-found', component: NotFoundPage },
  ],
  // 前进/后退恢复原位置；普通跳转回到顶部
  scrollBehavior(to, from, savedPosition) {
    if (savedPosition) return savedPosition
    return { top: 0 }
  },
})

/** 全局登录守卫：需要账户的页面统一跳登录页，并记住原地址。 */
router.beforeEach((to) => {
  if (to.meta.requiresAuth && !isLoggedIn.value) {
    return { name: 'login', query: { redirect: to.fullPath } }
  }
  return true
})

export default router
