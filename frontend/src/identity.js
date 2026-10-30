// 登录态与请求身份头。
// 令牌只存在本机 localStorage，所有接口通过 Authorization: Bearer 带给后端；
// 未登录时后端按游客处理，购物车令牌单独隔离（见 cartToken.js）。
import { computed, ref } from 'vue'

const TOKEN_KEY = 'xl.shop.token.v1'
const USER_KEY = 'xl.shop.user.v1'

/** 读取本地令牌；隐私模式不可读时按未登录处理。 */
function readToken() {
  try {
    return window.localStorage.getItem(TOKEN_KEY) || ''
  } catch {
    return ''
  }
}

/** 读取缓存的用户对象；损坏的 JSON 直接丢弃，等 /auth/me 重新拉。 */
function readUser() {
  try {
    const raw = window.localStorage.getItem(USER_KEY)
    return raw ? JSON.parse(raw) : null
  } catch {
    return null
  }
}

/** 当前登录令牌；为空表示游客。 */
export const authToken = ref(readToken())

/** 当前登录用户公开对象（不含密码哈希）。 */
export const authUser = ref(readUser())

/** 是否已登录。 */
export const isLoggedIn = computed(() => Boolean(authToken.value && authUser.value))

/** 购物车归属键：登录用户用 user_id，游客固定 guest。 */
export const cartOwner = computed(() => authUser.value?.user_id || 'guest')

/**
 * 写入登录态：保存令牌与用户对象，并广播事件。
 * 广播用于让页面刷新购物车、收藏与订单，不需要层层传参。
 */
export function setAuth(token, user) {
  authToken.value = token || ''
  authUser.value = user || null
  try {
    if (token) window.localStorage.setItem(TOKEN_KEY, token)
    if (user) window.localStorage.setItem(USER_KEY, JSON.stringify(user))
  } catch {
    // 存储不可写时只在本次会话生效，不阻断登录。
  }
  window.dispatchEvent(new CustomEvent('xl:auth-changed', { detail: user }))
}

/** 清除登录态；调用前应把游客购物车合并到账户。 */
export function clearAuth() {
  authToken.value = ''
  authUser.value = null
  try {
    window.localStorage.removeItem(TOKEN_KEY)
    window.localStorage.removeItem(USER_KEY)
  } catch {
    // 同上。
  }
  window.dispatchEvent(new CustomEvent('xl:auth-changed', { detail: null }))
}

/**
 * 请求头：已登录带 Bearer；游客带固定的游客身份，让游客购物车、
 * 订单与登录用户彻底隔离。后端找不到该身份时回落演示用户，不影响接口。
 */
export function identityHeaders() {
  return authToken.value
    ? { Authorization: `Bearer ${authToken.value}` }
    : { 'X-Demo-User': 'demo-guest' }
}
