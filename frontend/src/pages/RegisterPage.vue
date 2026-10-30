<script setup>
// 注册页：手机号 + 密码 + 昵称；注册成功后直接登录并合并游客购物车。
import { computed, ref } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import { shopApi } from '../api'
import { readCartToken } from '../cartToken'
import { refreshCart } from '../demoStore'
import { setAuth } from '../identity'

const route = useRoute()
const router = useRouter()

const phone = ref('')
const nickname = ref('')
const password = ref('')
const confirm = ref('')
const error = ref('')
const submitting = ref(false)

/** 两次密码是否一致。 */
const mismatch = computed(() => Boolean(confirm.value) && password.value !== confirm.value)

/** 注册成功后跳回 redirect；没有回跳地址时进首页。 */
function redirectTarget() {
  const target = String(route.query.redirect || '')
  return target.startsWith('/') ? target : '/'
}

/** 提交注册：成功后直接写入登录态，不用再登录一次。 */
async function submit() {
  error.value = ''
  if (!/^1[3-9]\d{9}$/.test(phone.value.trim())) {
    error.value = '请输入 11 位手机号'
    return
  }
  if (password.value.length < 6) {
    error.value = '密码至少 6 位'
    return
  }
  if (password.value !== confirm.value) {
    error.value = '两次输入的密码不一致'
    return
  }
  submitting.value = true
  const guestToken = readCartToken('guest')
  try {
    const result = await shopApi.register(phone.value.trim(), password.value, nickname.value.trim())
    setAuth(result.token, result.user)
    if (guestToken) {
      await shopApi.mergeCart(guestToken).catch(() => {})
    }
    await refreshCart().catch(() => {})
    router.replace(redirectTarget())
  } catch (err) {
    error.value = err.message
  } finally {
    submitting.value = false
  }
}
</script>

<template>
  <div class="xl-auth-page">
    <div class="xl-auth-card">
      <div class="xl-auth-brand">
        <span class="xl-brand-mark" aria-hidden="true">星</span>
        <div>
          <strong>星澜 XINGLAN</strong>
          <small>注册即享新客券与会员积分</small>
        </div>
      </div>

      <h1>创建账号</h1>
      <p class="xl-muted">一个账号同步购物车、订单、收藏与优惠券</p>

      <form class="xl-auth-form" @submit.prevent="submit">
        <label>
          手机号
          <input v-model="phone" type="tel" maxlength="11" inputmode="numeric" autocomplete="tel" placeholder="请输入 11 位手机号" />
        </label>
        <label>
          昵称（选填）
          <input v-model="nickname" maxlength="20" placeholder="想让别人怎么称呼你" />
        </label>
        <label>
          密码
          <input v-model="password" type="password" maxlength="64" autocomplete="new-password" placeholder="至少 6 位" />
        </label>
        <label>
          确认密码
          <input v-model="confirm" type="password" maxlength="64" autocomplete="new-password" placeholder="再输入一次" />
        </label>
        <p v-if="mismatch" class="xl-alert">两次输入的密码不一致</p>
        <p v-if="error" class="xl-alert">{{ error }}</p>
        <button type="submit" class="xl-btn xl-btn-primary xl-btn-block" :disabled="submitting">
          {{ submitting ? '正在注册…' : '注册并登录' }}
        </button>
      </form>

      <p class="xl-auth-switch">
        已有账号？<RouterLink class="xl-text-link" to="/login">直接登录</RouterLink>
      </p>
      <RouterLink class="xl-auth-back" to="/">← 返回商城首页</RouterLink>
    </div>
  </div>
</template>
