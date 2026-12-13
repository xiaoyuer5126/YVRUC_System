/** 按页面拆开的脚本、样式没下下来时浏览器给的几种报法，和「已经由路由兜住」的记号。
 *
 * 路由（router.js 的 onError）接住页面切换时的这类失败：先再跳一次，还不行整页打开。
 * 可触发那次切换的 router.push 自己的 Promise 照样被拒，点按钮的地方没 catch 就冒成
 * unhandledrejection 或 Vue 的报错。路由接住时给这个错误对象打上记号，前端上报
 * （errorReport.js）看到记号就不报：用户那边已经有重试和整页打开，报上去只是噪声。
 * 页面里点开才加载的弹窗、组件（lazyComponent）和组件里自己 import() 的库
 * （retryImport）也照路由那套兜：先悄悄再取一次，还不行提示网络中断，同样打上
 * 记号不报。不兜的话人只觉得点了没反应（2026-12-12 iPhone 微信「我的报名」）。
 */
import { defineAsyncComponent } from 'vue'
import { ElMessage } from 'element-plus'
import { t } from './i18n'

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

const wait = ms => new Promise(resolve => setTimeout(resolve, ms))

/** 取一个按需加载的文件，没下下来就隔 300 毫秒再取一次（和路由一样）。
 *  第二次还失败就打上记号再抛出：调用的地方自己决定怎么提示。 */
export async function retryImport(load) {
  try {
    return await load()
  } catch (err) {
    if (!isChunkError(err)) throw err
  }
  await wait(300)
  try {
    return await load()
  } catch (err) {
    if (isChunkError(err)) markChunkHandled(err)
    throw err
  }
}

/** defineAsyncComponent 的替身：加载失败先重试一次，还不行弹「网络连接中断」，
 *  和接口请求没送出去时是同一句。 */
export function lazyComponent(load) {
  return defineAsyncComponent(() => retryImport(load).catch(err => {
    if (chunkHandled(err)) ElMessage.error(t('网络连接中断，请检查网络后重试'))
    throw err
  }))
}
