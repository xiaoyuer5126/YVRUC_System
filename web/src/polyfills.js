/** 老浏览器补丁。main.js 的第一个 import，先于 Element Plus 等库执行。
 *
 * iOS 13 及更早的 Safari 内核（含微信内置浏览器）里，MediaQueryList 还不是
 * EventTarget，只有老写法 addListener/removeListener。Element Plus 的抽屉
 * （经 @vueuse/core 的 useMediaQuery 监听横竖屏）等库直接调
 * addEventListener('change')，在这些机器上抛「addEventListener is not a
 * function」，抽屉打不开。这里给原型补上这两个方法，只处理 'change'，
 * 映射到老写法；浏览器自己有的不动。
 */

export function patchMediaQueryList(proto) {
  if (!proto || typeof proto.addEventListener === 'function') return false
  if (typeof proto.addListener !== 'function') return false
  // 监听者可以是带 handleEvent 的对象，老写法只认函数：包一层，记下来好移除
  const wrapped = new WeakMap()
  const fnOf = listener => {
    if (typeof listener === 'function') return listener
    if (!listener || typeof listener.handleEvent !== 'function') return null
    if (!wrapped.has(listener)) wrapped.set(listener, e => listener.handleEvent(e))
    return wrapped.get(listener)
  }
  proto.addEventListener = function (type, listener) {
    const fn = type === 'change' && fnOf(listener)
    if (fn) this.addListener(fn)
  }
  proto.removeEventListener = function (type, listener) {
    const fn = type === 'change' && fnOf(listener)
    if (fn) this.removeListener(fn)
  }
  return true
}

if (typeof window !== 'undefined' && typeof window.matchMedia === 'function') {
  const proto = window.MediaQueryList
    ? window.MediaQueryList.prototype
    : Object.getPrototypeOf(window.matchMedia('all'))
  patchMediaQueryList(proto)
}
