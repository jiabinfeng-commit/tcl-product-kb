<script setup>
// 品类线性图标：首页品类入口用。
// 之前用「空/显/冰/电/洗」单字当图标，语义弱且像占位符；
// 这里统一成 24×24、1.5px 描边的线性图，和站内其它图标同一套画法。
defineProps({
  id: { type: String, required: true }, // 品类 id：tv / air_conditioner / refrigerator / washer / monitor / smart_lock
})
</script>

<template>
  <svg
    class="xl-category-svg"
    viewBox="0 0 24 24"
    aria-hidden="true"
    fill="none"
    stroke="currentColor"
    stroke-width="1.5"
    stroke-linecap="round"
    stroke-linejoin="round"
  >
    <!-- 电视：屏幕 + 底座 -->
    <template v-if="id === 'tv'">
      <rect x="3" y="4.5" width="18" height="12" rx="2" />
      <path d="M8 20h8M12 16.5V20" />
    </template>

    <!-- 空调：壁挂机 + 出风格栅 -->
    <template v-else-if="id === 'air_conditioner'">
      <rect x="3" y="6" width="18" height="8" rx="2" />
      <path d="M6.5 11h11M8 16.5c0 1.5-1 2-2.5 2M12 16.5c0 1.5-1 2-2.5 2M16 16.5c0 1.5-1 2-2.5 2" />
    </template>

    <!-- 冰箱：上下两门 + 把手 -->
    <template v-else-if="id === 'refrigerator'">
      <rect x="6" y="3.5" width="12" height="17" rx="2" />
      <path d="M6 10.5h12M15.5 6.5v2M15.5 13.5v2" />
    </template>

    <!-- 洗衣机：机身 + 滚筒 -->
    <template v-else-if="id === 'washer'">
      <rect x="5" y="3.5" width="14" height="17" rx="2" />
      <circle cx="12" cy="13" r="4" />
      <path d="M8 6.5h2" />
    </template>

    <!-- 显示器：窄边框 + 支架 -->
    <template v-else-if="id === 'monitor'">
      <rect x="2.5" y="5" width="19" height="11.5" rx="1.5" />
      <path d="M12 16.5V20M8 20h8" />
    </template>

    <!-- 智能门锁：锁体 + 锁梁 -->
    <template v-else-if="id === 'smart_lock'">
      <rect x="6" y="10" width="12" height="10" rx="2" />
      <path d="M9 10V7.5a3 3 0 0 1 6 0V10M12 14v2.5" />
    </template>

    <!-- 兜底：未知品类用方框，不显示随机文字 -->
    <template v-else>
      <rect x="4" y="4" width="16" height="16" rx="3" />
      <path d="M9 9h6v6H9z" />
    </template>
  </svg>
</template>
