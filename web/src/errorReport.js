/** 前端报错上报：页面上没接住的错误报给后端，后端脱敏后转到错误监控。
 *
 * 收三种：window 的 error（同步异常）、unhandledrejection（没人 catch 的
 * Promise，点按钮后异步调接口那一类多半走这里）、Vue 的 errorHandler（组件
 * 渲染、setup、事件处理函数里抛的，Vue 接住后不会再冒到 window 上）。
 * 点了按钮就报错、页面却照常显示的那种问题，用户多半不会来说，只能靠这里发现。
 *
 * 带什么：错误类型与消息、堆栈、出错时所在页面的路由**模板**（/activity/:id，
 * 不带实际的编号和查询串：签到落地页的路径里就是签到码）、构建号、最近几次点击
 * 的按钮文字。不带：登录用户是谁、页面上的数据、请求和响应的内容。后端还会再
 * 盖一遍身份证号、手机号、长数字和令牌（backend/client_errors.py）。
 *
 * 没配错误监控时后端回 enabled=false，这个页面之后就不再上报。同一条错误一个
 * 页面只报一次，一个页面最多报 10 条：一个组件在循环里抛错时不至于刷屏。
 */
import { router } from './router'
import { chunkHandled } from './chunkError'

const MAX_PER_PAGE = 10
const MAX_CLICKS = 5
const seen = new Set()
let sent = 0
let disabled = import.meta.env.DEV      // 开发服务器上报错直接看控制台
const clicks = []

function routePattern() {
  const r = router.currentRoute.value
  const m = r.matched[r.matched.length - 1]
  return m ? m.path : location.pathname
}

// 只记按钮类元素上的字，并截短：表格单元格、输入框里的是数据，可能是人名
function noteClick(e) {
  const el = e.target instanceof Element
    && e.target.closest('button, [role="button"], [role="tab"], [role="menuitem"], a')
  if (!el) return
  const text = (el.getAttribute('aria-label') || el.innerText || '').trim()
    .replace(/\s+/g, ' ').slice(0, 20)
  clicks.push({ text: text || el.tagName.toLowerCase(), route: routePattern(), ts: Date.now() / 1000 })
  if (clicks.length > MAX_CLICKS) clicks.shift()
}

// 不算代码错误的几种，不报：
//   · 接口回了错误（api.js 抛的错带 status）：提示已经弹给用户，5xx 后端自己会报；
//   · 确认框点了取消、关掉（ElMessageBox 以 'cancel' / 'close' 拒绝）；
//   · 请求没送出去（api.js 抛的错带 network，也可能被包在 cause 里）：已经弹了
//     「网络连接中断」，多是手机到学校网关那一段断了，修不了。没经过 api.js 的
//     裸 fetch 失败（iPhone 上的「TypeError: Load failed」）没人提示，照报；
//   · 页面文件没下下来、路由已经接住（chunkError.js）：会自动重试或整页打开。
//     弹窗等按需加载的组件、组件里 import() 的库重试后还失败的也打了记号，
//     已经提示过网络中断；没经过 chunkError.js 那几个函数的同类失败照报；
//   · ResizeObserver 的循环提示：浏览器自己的告警，无害。
// 首页兜底判出的「页面加载失败」不经过这里（web/boot/boot.js 自己报），一律照报。
function networkHandled(err) {
  for (let e = err, i = 0; e && typeof e === 'object' && i < 5; e = e.cause, i++) {
    if (e.network === true) return true
  }
  return false
}

function ignorable(err) {
  if (err === 'cancel' || err === 'close') return true
  if (err && typeof err === 'object' && typeof err.status === 'number') return true
  if (networkHandled(err) || chunkHandled(err)) return true
  const msg = typeof err === 'string' ? err : err?.message
  return typeof msg === 'string' && msg.startsWith('ResizeObserver loop')
}

// 别的源加载的脚本（微信等内置浏览器注入的、浏览器插件）出错时，浏览器出于安全
// 只给一句「Script error.」，没有文件、行号、error 对象。我们的脚本都从本站加载，
// 出错会带全这些；这种查不了也修不了，报上去只会给管理员发没法处理的通知。
// 带了文件名的照报。后端也会挡一次（backend/client_errors.py）。
function opaqueScriptError(e) {
  return /^script error\.?$/i.test(String(e.message || '').trim()) && !e.filename
}

// 微信内置浏览器往页面里注入的通信脚本自己出的错，比如页面切到后台时
// 「window.weixinPostMessageHandlers.weixinDispatchMessage.postMessage」是 undefined。
// 堆栈里的文件名会记成页面地址，看着像我们的错，其实修不了。平台代码里不用这两个
// 名字，按名字挡不会误伤。后端也会挡一次（backend/client_errors.py）。
const WECHAT_INJECTED = /weixinPostMessageHandlers|WeixinJSBridge/

function wechatInjected(message, stack) {
  return WECHAT_INJECTED.test(String(message ?? '')) || WECHAT_INJECTED.test(String(stack ?? ''))
}

function report(kind, err, extra = {}) {
  if (disabled || sent >= MAX_PER_PAGE || ignorable(err)) return
  const isErr = err instanceof Error
  const message = isErr ? err.message : (() => {
    try { return typeof err === 'string' ? err : JSON.stringify(err) } catch { return String(err) }
  })()
  const stack = isErr && typeof err.stack === 'string' ? err.stack : ''
  if (wechatInjected(message, stack)) return
  const key = `${kind}|${message}|${stack.split('\n')[1] || ''}`
  if (seen.has(key)) return
  seen.add(key)
  sent++
  const body = {
    kind,
    type: isErr ? (err.name || 'Error') : typeof err,
    message: String(message ?? '').slice(0, 2000),
    stack: stack.slice(0, 16000),
    route: routePattern(),
    build: typeof __BUILD_ID__ === 'string' ? __BUILD_ID__ : '',
    clicks: clicks.slice(),
    ...extra,
  }
  // keepalive：报错后页面紧接着跳走、关掉时请求也能发出去
  fetch('/api/client-errors', {
    method: 'POST', keepalive: true,
    headers: { 'Content-Type': 'application/json', 'X-YVRUC': '1' },
    body: JSON.stringify(body),
  }).then(r => r.json()).then(d => { if (d && d.enabled === false) disabled = true })
    .catch(() => {})       // 上报自己失败了不再报，免得绕成圈
}

export function installErrorReport(app) {
  addEventListener('click', noteClick, { capture: true, passive: true })
  addEventListener('error', e => {
    // 图片、脚本加载失败也触发 error，但没有 error 对象，那不是代码的错
    if (!e.error && opaqueScriptError(e)) return
    if (e.error || e.message) report('error', e.error || e.message)
  })
  addEventListener('unhandledrejection', e => report('rejection', e.reason))
  const prev = app.config.errorHandler
  app.config.errorHandler = (err, instance, info) => {
    // 设了 errorHandler，Vue 就不再自己打印。照样打到控制台，开发和页面自检都靠它
    console.error(err)
    report('vue', err, {
      info: String(info || '').slice(0, 100),
      component: (instance?.$options?.name || instance?.$options?.__name || '').slice(0, 100),
    })
    if (prev) prev(err, instance, info)
  }
}
