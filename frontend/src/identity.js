// mock 登录身份（P4）。前端只负责选择与持久化身份 id，
// 真正的归属校验在后端：会话、购物车、订单都按 X-Demo-User 隔离。
import { computed, ref } from 'vue'

// 与后端 shop/identity.py 的白名单保持一致；新增身份时两边一起改。
export const demoUsers = [
  { id: 'demo-user', name: '普通用户', note: '有基础档案' },
  { id: 'demo-vip', name: 'VIP 用户', note: '有历史订单' },
  { id: 'demo-guest', name: '游客', note: '无档案' },
]

const STORAGE_KEY = 'tclshop.identity.v1'

/** 读取本地保存的身份；未知值回落到普通用户，避免旧缓存把页面弄坏。 */
function readSaved() {
  try {
    const saved = window.localStorage.getItem(STORAGE_KEY)
    return demoUsers.some((user) => user.id === saved) ? saved : 'demo-user'
  } catch {
    return 'demo-user'
  }
}

/** 当前身份 id；api.js 每次请求都会读取它。 */
export const currentUserId = ref(readSaved())

/** 当前身份对象，页面展示用。 */
export const currentUser = computed(
  () => demoUsers.find((user) => user.id === currentUserId.value) || demoUsers[0],
)

/**
 * 切换身份：写 localStorage 并广播事件。
 * 导购页监听事件后会清空当前会话，避免跨身份继承约束。
 */
export function setCurrentUser(userId) {
  if (!demoUsers.some((user) => user.id === userId)) return
  currentUserId.value = userId
  try {
    window.localStorage.setItem(STORAGE_KEY, userId)
  } catch {
    // 隐私模式下不可写：本次会话仍然生效，只是刷新后回到默认身份。
  }
  window.dispatchEvent(new CustomEvent('tclshop:identity-changed', { detail: userId }))
}

/** 请求头：所有写身份相关的接口都带这个头；未知值由后端回落到 demo-user。 */
export function identityHeaders() {
  return { 'X-Demo-User': currentUserId.value }
}
