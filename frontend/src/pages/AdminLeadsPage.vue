<script setup>
// 留资工作台（P7）：只读列表，手机号脱敏。
// 演示环境不做鉴权；真实接入时必须加登录与权限，这里的接口也会随之收紧。
import { onMounted, ref } from 'vue'
import { formatDate, shopApi } from '../api'

// 当前筛选城市（空串表示全部）
const city = ref('')
// 可选城市
const cities = ref([])
// 留资记录（手机号已在后端脱敏）
const leads = ref([])
// 总数与分页
const total = ref(0)
const limit = ref(50)
const offset = ref(0)
// 加载状态与错误
const loading = ref(false)
const error = ref('')

/** 拉取留资列表；城市筛选与分页都走后端，前端不再过滤。 */
async function load() {
  loading.value = true
  error.value = ''
  try {
    const payload = await shopApi.adminLeads(city.value, limit.value, offset.value)
    leads.value = payload.leads || []
    total.value = payload.total || 0
    cities.value = payload.cities || []
  } catch (err) {
    error.value = err.message
    leads.value = []
  } finally {
    loading.value = false
  }
}

/** 切换城市：回到第一页重新拉取。 */
function onCityChange() {
  offset.value = 0
  load()
}

/** 翻页：只在范围内移动，避免请求负偏移。 */
function go(delta) {
  const next = offset.value + delta * limit.value
  if (next < 0 || next >= total.value) return
  offset.value = next
  load()
}

onMounted(load)
</script>

<template>
  <div class="page section-shell admin-page">
    <header class="page-head">
      <div>
        <p class="eyebrow">留资工作台 · P7 演示</p>
        <h1>到店留资列表</h1>
        <p class="page-lead">
          只读列表，手机号脱敏展示。演示环境没有登录与权限控制；
          真实接入时需要加上鉴权与操作审计。
        </p>
      </div>
      <div class="session-bar">
        <button type="button" class="btn-ghost btn-small" :disabled="loading" @click="load">刷新</button>
      </div>
    </header>

    <section class="store-picker" aria-label="筛选">
      <label>
        <span>城市</span>
        <select v-model="city" @change="onCityChange">
          <option value="">全部</option>
          <option v-for="item in cities" :key="item" :value="item">{{ item }}</option>
        </select>
      </label>
      <span class="session-meta">共 {{ total }} 条 · 当前第 {{ Math.floor(offset / limit) + 1 }} 页</span>
    </section>

    <p v-if="loading" class="state-note">正在读取留资…</p>
    <p v-else-if="error" class="state-note is-error">{{ error }}</p>

    <table v-if="leads.length" class="lead-table">
      <thead>
        <tr>
          <th scope="col">编号</th>
          <th scope="col">称呼</th>
          <th scope="col">手机号</th>
          <th scope="col">城市</th>
          <th scope="col">意向品类</th>
          <th scope="col">来源会话</th>
          <th scope="col">状态</th>
          <th scope="col">提交时间</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="item in leads" :key="item.lead_id">
          <td>{{ item.lead_id }}</td>
          <td>{{ item.name }}</td>
          <td>{{ item.phone_masked }}</td>
          <td>{{ item.city }}</td>
          <td>{{ item.category_id || '不限' }}</td>
          <td class="cell-session">{{ item.source_session || '—' }}</td>
          <td><span class="status-chip is-created">{{ item.status_text }}</span></td>
          <td>{{ formatDate(item.created_at) }}</td>
        </tr>
      </tbody>
    </table>
    <p v-else-if="!loading" class="state-note">还没有留资记录。</p>

    <div v-if="total > limit" class="lead-actions">
      <button type="button" class="btn-ghost btn-small" :disabled="offset === 0" @click="go(-1)">上一页</button>
      <button type="button" class="btn-ghost btn-small"
              :disabled="offset + limit >= total" @click="go(1)">下一页</button>
    </div>
  </div>
</template>
