<script setup>
// 登录页：手机号 + 密码；登录后把游客购物车合并到账户，再回到原页面。
import { ref } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import { shopApi } from '../api'
import { readCartToken } from '../cartToken'
import { refreshCart } from '../demoStore'
import { setAuth } from '../identity'

const route = useRoute()
const router = useRouter()

const phone = ref('')
const password = ref('')
const error = ref('')
const submitting = ref(false)

/** 登录成功后跳回 redirect；没有回跳地址时进首页。 */
function redirectTarget() {
  const target = String(route.query.redirect || '')
  return target.startsWith('/') ? target : '/'
}

/** 提交登录：成功后合并游客购物车并刷新。 */
async function submit() {
  error.value = ''
  if (!/^1[3-9]\d{9}$/.test(phone.value.trim())) {
    error.value = '请输入 11 位手机号'
    return
  }
  if (!password.value) {
    error.value = '请输入密码'
    return
  }
  submitting.value = true
  const guestToken = readCartToken('guest')
  try {
    const result = await shopApi.login(phone.value.trim(), password.value)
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
          <small>登录后同步购物车、订单与优惠券</small>
        </div>
      </div>

      <h1>欢迎回来</h1>
      <p class="xl-muted">使用手机号登录星澜商城账户</p>

      <form class="xl-auth-form" @submit.prevent="submit">
        <label>
          手机号
          <input
            v-model="phone"
            type="tel"
            maxlength="11"
            inputmode="numeric"
            autocomplete="tel"
            placeholder="请输入 11 位手机号"
          />
        </label>
        <label>
          密码
          <input
            v-model="password"
            type="password"
            maxlength="64"
            autocomplete="current-password"
            placeholder="请输入密码"
          />
        </label>
        <p v-if="error" class="xl-alert">{{ error }}</p>
        <button type="submit" class="xl-btn xl-btn-primary xl-btn-block" :disabled="submitting">
          {{ submitting ? '登录中…' : '登录' }}
        </button>
      </form>

      <p class="xl-auth-switch">
        还没有账号？<RouterLink class="xl-text-link" to="/register">立即注册</RouterLink>
      </p>
      <RouterLink class="xl-auth-back" to="/">← 返回商城首页</RouterLink>
    </div>
  </div>
</template>
