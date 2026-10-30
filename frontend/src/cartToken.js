// 购物车令牌（P5）。服务端购物车用随机 token 定位，归属仍由 X-Demo-User 校验，
// 前端只把 token 按身份存在本机，避免分享一台电脑时两个身份串车。
import { currentUserId } from './identity'

// 键名带 v2：P2 的 `tclshop.cart.v1` 是整份购物车快照，
// 结构完全不同，不能共用同一个键，否则升级后会把旧数组当成 token 读出来。
const KEY_PREFIX = 'tclshop.carttoken.v2'

/** 某个身份的令牌存储键；默认取当前身份。 */
export function cartTokenKey(userId = currentUserId.value) {
  return `${KEY_PREFIX}:${userId}`
}

/** 读取某个身份的购物车令牌；没有或不可读时返回空串。 */
export function readCartToken(userId = currentUserId.value) {
  try {
    return window.localStorage.getItem(cartTokenKey(userId)) || ''
  } catch {
    return ''
  }
}

/** 保存令牌；写失败（隐私模式/配额满）不中断演示流程，只是刷新后要重新建车。 */
export function writeCartToken(token, userId = currentUserId.value) {
  if (!token) return
  try {
    window.localStorage.setItem(cartTokenKey(userId), token)
  } catch {
    // 演示环境不因为本地存储不可写而失败。
  }
}

/** 删除某个身份的令牌；后端已丢弃该车时调用，避免继续带一个失效 token。 */
export function clearCartToken(userId = currentUserId.value) {
  try {
    window.localStorage.removeItem(cartTokenKey(userId))
  } catch {
    // 同上：不可写时也不需要报错。
  }
}

/** 请求头：有令牌才带；没有就让后端按「空购物车」处理，不创建行。 */
export function cartTokenHeaders() {
  const token = readCartToken()
  return token ? { 'X-Cart-Token': token } : {}
}
