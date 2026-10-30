<script setup>
// 门店与到店留资（P7）。
// 只按城市匹配门店——不做定位、不读浏览器位置；留资手机号可以留空，
// 由后端按固定规则生成可复现的演示号码。页面不生成任何门店或号码数据。
import { onMounted, ref } from 'vue'
import { shopApi } from '../api'

// 可选城市（来自 mock 门店）
const cities = ref([])
// 当前选中的城市
const city = ref('')
// 与当前城市匹配的门店
const stores = ref([])
// 可选意向品类
const categories = ref([])
// 表单字段：姓名 / 手机号 / 意向品类
const name = ref('')
const phone = ref('')
const categoryId = ref('')
// 请求与提交状态
const loading = ref(false)
const submitting = ref(false)
const error = ref('')
// 提交成功后的留资记录（手机号已脱敏）
const lead = ref(null)

// 来源会话：如果用户先在导购页聊过，记住会话 id，留资时一并提交，
// 便于回溯「这句话是从哪段对话来的」。没有会话就留空。
const sessionKey = 'tclshop.session.v1'

/** 读取可选城市与品类；失败时只显示错误，不阻塞页面结构。 */
async function loadOptions() {
  try {
    const [storePayload, categoryPayload] = await Promise.all([
      shopApi.stores(''),
      shopApi.categories(),
    ])
    cities.value = storePayload.cities || []
    categories.value = categoryPayload.categories || []
    if (!city.value && cities.value.length) {
      city.value = cities.value[0]
      await loadStores()
    }
  } catch (err) {
    error.value = err.message
  }
}

/** 按城市拉取门店；品类只影响排序（经营该品类的门店排在前面）。 */
async function loadStores() {
  if (!city.value) return
  loading.value = true
  error.value = ''
  try {
    const payload = await shopApi.stores(city.value, categoryId.value, 5)
    stores.value = payload.stores || []
  } catch (err) {
    error.value = err.message
    stores.value = []
  } finally {
    loading.value = false
  }
}

/** 切换城市：清掉上一城市的门店，再按新城市匹配。 */
async function onCityChange() {
  lead.value = null
  stores.value = []
  await loadStores()
}

/** 切换意向品类：重新匹配（只影响门店排序，不影响城市过滤）。 */
async function onCategoryChange() {
  lead.value = null
  await loadStores()
}

/**
 * 提交留资：手机号留空时由后端生成演示号码。
 * 成功后展示脱敏号码与匹配门店；任何失败都保留用户填的内容。
 */
async function submit() {
  if (!city.value || submitting.value) return
  submitting.value = true
  error.value = ''
  try {
    lead.value = await shopApi.createLead({
      city: city.value,
      phone: phone.value.trim(),
      categoryId: categoryId.value,
      sourceSession: window.sessionStorage.getItem(sessionKey) || '',
      name: name.value.trim(),
    })
  } catch (err) {
    error.value = err.message
  } finally {
    submitting.value = false
  }
}

onMounted(loadOptions)
</script>

<template>
  <div class="page section-shell stores-page">
    <header class="page-head">
      <div>
        <p class="eyebrow">门店与到店服务 · P7 演示</p>
        <h1>按城市找到体验店，留个联系方式</h1>
        <p class="page-lead">
          门店只按城市匹配，系统不会读取你的位置。留资单里的手机号可以自己填，
          也可以留空——留空时按固定规则生成演示号码，同一个身份、同一组条件每次生成都一样。
          门店地址与电话都是虚构数据。
        </p>
      </div>
    </header>

    <section class="store-picker" aria-label="选择城市">
      <label>
        <span>城市</span>
        <select v-model="city" @change="onCityChange">
          <option v-for="item in cities" :key="item" :value="item">{{ item }}</option>
        </select>
      </label>
      <label>
        <span>意向品类（可选）</span>
        <select v-model="categoryId" @change="onCategoryChange">
          <option value="">不限</option>
          <option v-for="item in categories" :key="item.id" :value="item.id">{{ item.name }}</option>
        </select>
      </label>
    </section>

    <p v-if="loading" class="state-note">正在匹配门店…</p>
    <p v-else-if="error" class="state-note is-error">{{ error }}</p>

    <section v-if="stores.length" class="store-list" aria-label="匹配门店">
      <article v-for="store in stores" :key="store.store_id" class="store-card">
        <div>
          <h2 class="store-name">{{ store.name }}</h2>
          <p class="store-address">{{ store.city }}{{ store.district }} · {{ store.address }}</p>
        </div>
        <p class="store-phone">电话 {{ store.phone }}</p>
      </article>
    </section>
    <p v-else-if="city && !loading" class="state-note">这个城市暂时没有匹配到门店。</p>

    <form v-if="!lead" class="lead-form" @submit.prevent="submit">
      <h2 class="section-title">到店留资</h2>
      <div class="lead-fields">
        <label>
          <span>称呼（可选）</span>
          <input v-model="name" maxlength="40" placeholder="例如：王女士" />
        </label>
        <label>
          <span>手机号（可选）</span>
          <input v-model="phone" maxlength="11" inputmode="numeric" placeholder="留空则生成演示号码" />
        </label>
      </div>
      <p class="fine-print">
        提交后只写一张演示留资单（is_mock=true），不会真的联系你，也不会发短信。
      </p>
      <button type="submit" class="btn" :disabled="submitting || !city">
        {{ submitting ? '提交中…' : '提交留资' }}
      </button>
    </form>

    <section v-else class="lead-card" aria-live="polite">
      <h2 class="section-title">留资已提交</h2>
      <dl class="lead-fields">
        <div><dt>编号</dt><dd>{{ lead.lead_id }}</dd></div>
        <div><dt>城市</dt><dd>{{ lead.city }}</dd></div>
        <div><dt>手机号</dt><dd>{{ lead.phone_masked }}</dd></div>
        <div><dt>状态</dt><dd><span class="status-chip is-created">{{ lead.status_text }}</span></dd></div>
      </dl>
      <p class="fine-print">
        工作台可以看到这条记录（手机号脱敏展示），门店会按登记的方式联系你。
        这是演示数据，不会真正外呼。
      </p>
      <div class="lead-actions">
        <button type="button" class="btn-ghost" @click="lead = null">再留一次</button>
      </div>
    </section>
  </div>
</template>
