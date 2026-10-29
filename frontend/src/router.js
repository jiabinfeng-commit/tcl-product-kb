import { createRouter, createWebHistory } from 'vue-router'
import HomePage from './pages/HomePage.vue'
import CategoryPage from './pages/CategoryPage.vue'
import ProductPage from './pages/ProductPage.vue'
import CartPage from './pages/CartPage.vue'
import OrdersPage from './pages/OrdersPage.vue'
import GuidePage from './pages/GuidePage.vue'
import NotFoundPage from './pages/NotFoundPage.vue'

const router = createRouter({
  history: createWebHistory(import.meta.env.BASE_URL),
  routes: [
    { path: '/', name: 'home', component: HomePage },
    { path: '/guide', name: 'guide', component: GuidePage },
    { path: '/category/:id?', name: 'category', component: CategoryPage },
    { path: '/product/:id', name: 'product', component: ProductPage, props: true },
    { path: '/cart', name: 'cart', component: CartPage },
    { path: '/orders', name: 'orders', component: OrdersPage },
    { path: '/:pathMatch(.*)*', name: 'not-found', component: NotFoundPage },
  ],
  scrollBehavior(to, from, savedPosition) {
    if (savedPosition) return savedPosition
    return { top: 0 }
  },
})

export default router
