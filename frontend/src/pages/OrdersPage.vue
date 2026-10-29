<script setup>
// 订单页：只读展示本机保存的演示订单，可一键清空。
// 订单来自 demoStore.checkoutDemo()，不涉及后端交易。
import { RouterLink } from 'vue-router'
import { formatDate, formatPrice } from '../api'
import { clearOrders, orders } from '../demoStore'
import EmptyState from '../components/EmptyState.vue'
</script>

<template>
  <div class="page section-shell page-orders">
    <nav class="breadcrumb" aria-label="面包屑">
      <RouterLink to="/">首页</RouterLink>
      <span aria-hidden="true">/</span>
      <span aria-current="page">订单</span>
    </nav>

    <header class="page-head">
      <div>
        <p class="eyebrow">订单</p>
        <h1>你的演示订单</h1>
        <p class="page-lead">
          当前订单只保存在本机浏览器，状态固定为「演示订单 · 未支付」。真实下单、库存扣减与支付在 P5 接入。
        </p>
      </div>
      <button v-if="orders.items.length" type="button" class="btn btn-ghost btn-small" @click="clearOrders">
        清空演示订单
      </button>
    </header>

    <EmptyState
      v-if="!orders.items.length"
      title="还没有订单"
      description="在购物车点击「去结算（演示）」即可生成一笔本地演示订单，用来验证页面流程。"
    >
      <RouterLink to="/category" class="btn">去选购</RouterLink>
      <RouterLink to="/cart" class="btn btn-ghost">查看购物车</RouterLink>
    </EmptyState>

    <ul v-else class="order-list">
      <li v-for="order in orders.items" :key="order.id" class="order-card">
        <header class="order-head">
          <div>
            <p class="order-no">订单号 {{ order.id }}</p>
            <p class="order-time">{{ formatDate(order.created_at) }}</p>
          </div>
          <span class="status-chip">{{ order.status }}</span>
        </header>

        <ul class="order-items">
          <li v-for="item in order.items" :key="item.sku_id">
            <div>
              <RouterLink :to="`/product/${item.product_id}`">{{ item.title }}</RouterLink>
              <span class="order-model">型号 {{ item.model }}</span>
            </div>
            <span>{{ formatPrice(item.price.sale) }} × {{ item.quantity }}</span>
          </li>
        </ul>

        <footer class="order-foot">
          <span class="mock-chip">演示数据</span>
          <strong>合计 {{ formatPrice(order.total) }}</strong>
        </footer>
      </li>
    </ul>

    <p class="fine-print">
      演示订单不会进入数据库，也不会触发库存扣减；刷新或清空浏览器数据后即消失。
    </p>
  </div>
</template>
