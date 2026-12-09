/** 按页面拆开的脚本、样式没下下来时浏览器给的几种报法，和「已经由路由兜住」的记号。
 *
 * 路由（router.js 的 onError）接住页面切换时的这类失败：先再跳一次，还不行整页打开。
 * 可触发那次切换的 router.push 自己的 Promise 照样被拒，点按钮的地方没 catch 就冒成
 * unhandledrejection 或 Vue 的报错。路由接住时给这个错误对象打上记号，前端上报
 * （errorReport.js）看到记号就不报：用户那边已经有重试和整页打开，报上去只是噪声。
 * 没打记号的同类失败（defineAsyncComponent 的组件、组件里自己 import() 的库）没人
 * 兜，照报。
 */
export const CHUNK_FAILED = /Failed to fetch dynamically imported module|Importing a module script failed|error loading dynamically imported module|Unable to preload CSS/i

const handled = new WeakSet()

export function isChunkError(err) {
  return CHUNK_FAILED.test(String(err?.message || err))
}

export function markChunkHandled(err) {
  if (err && typeof err === 'object') handled.add(err)
}

export function chunkHandled(err) {
  return !!err && typeof err === 'object' && handled.has(err)
}
