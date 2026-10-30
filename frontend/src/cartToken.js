// 购物车令牌。服务端购物车用随机 token 定位，归属由登录身份校验；
// 前端按「登录用户 / 游客」分别保存，换账号不会串车。
import { cartOwner } from './identity'

// 键名带 v3：早期演示版本的键结构不同，不能与旧缓存混读。
const KEY_PREFIX = 'xl.shop.cart.v3'

/** 某个归属方的令牌存储键；默认取当前登录用户或 guest。 */
export function cartTokenKey(owner = cartOwner.value) {
  return `${KEY_PREFIX}:${owner}`
}

/** 读取某个归属方的购物车令牌；没有或不可读时返回空串。 */
export function readCartToken(owner = cartOwner.value) {
  try {
    return window.localStorage.getItem(cartTokenKey(owner)) || ''
  } catch {
    return ''
  }
}

/** 保存令牌；写失败（隐私模式/配额满）只影响刷新后的恢复。 */
export function writeCartToken(token, owner = cartOwner.value) {
  if (!token) return
  try {
    window.localStorage.setItem(cartTokenKey(owner), token)
  } catch {
    // 存储不可写不影响本次会话。
  }
}

/** 删除某个归属方的令牌；后端已丢弃该车时调用，避免继续带失效 token。 */
export function clearCartToken(owner = cartOwner.value) {
  try {
    window.localStorage.removeItem(cartTokenKey(owner))
  } catch {
    // 同上。
  }
}

/** 请求头：有令牌才带；没有就让后端按「空购物车」处理，不创建行。 */
export function cartTokenHeaders() {
  const token = readCartToken()
  return token ? { 'X-Cart-Token': token } : {}
}
