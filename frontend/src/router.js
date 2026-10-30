import { createRouter, createWebHistory } from 'vue-router'
import HomePage from './pages/HomePage.vue'
import CategoryPage from './pages/CategoryPage.vue'
import ProductPage from './pages/ProductPage.vue'
import CartPage from './pages/CartPage.vue'
import OrdersPage from './pages/OrdersPage.vue'
import GuidePage from './pages/GuidePage.vue'
import AftersalesPage from './pages/AftersalesPage.vue'
import StoresPage from './pages/StoresPage.vue'
import AdminLeadsPage from './pages/AdminLeadsPage.vue'
import NotFoundPage from './pages/NotFoundPage.vue'

// 路由表。
// history 模式配合 BASE_URL：生产环境商城挂在 /shop/ 下，
// 直接访问 /shop/product/12 也能由后端回落到 index.html。
const router = createRouter({
  history: createWebHistory(import.meta.env.BASE_URL),
  routes: [
    { path: '/', name: 'home', component: HomePage },                       // 首页
    { path: '/guide', name: 'guide', component: GuidePage },                 // 导购 Agent
    { path: '/aftersales', name: 'aftersales', component: AftersalesPage },  // 售后 Agent（P6）
    { path: '/stores', name: 'stores', component: StoresPage },              // 门店与留资（P7）
    { path: '/admin/leads', name: 'admin-leads', component: AdminLeadsPage }, // 留资工作台（只读）
    { path: '/category/:id?', name: 'category', component: CategoryPage },   // 列表，id 可省略
    { path: '/product/:id', name: 'product', component: ProductPage, props: true }, // 详情，id 作为 prop
    { path: '/cart', name: 'cart', component: CartPage },                    // 购物车（服务端）
    { path: '/orders', name: 'orders', component: OrdersPage },              // 订单（服务端）
    { path: '/:pathMatch(.*)*', name: 'not-found', component: NotFoundPage }, // 兜底 404
  ],
  // 前进/后退恢复原位置；普通跳转回到顶部
  scrollBehavior(to, from, savedPosition) {
    if (savedPosition) return savedPosition
    return { top: 0 }
  },
})

export default router
