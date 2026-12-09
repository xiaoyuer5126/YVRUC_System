// 前端报错上报（web/src/errorReport.js）不报已经兜住的两类：页面切换时页面文件没下下来
// （路由会再跳一次或整页打开）、请求没送出去且已弹「网络连接中断」。没兜住的同类照报。
import { test, expect, ADMIN_ID } from '../lib.js'

// 截下上报请求，回「监控开着」，让页面继续报
async function captureReports(page) {
  const reports = []
  await page.route('**/api/client-errors', route => {
    reports.push(route.request().postDataJSON())
    return route.fulfill({ json: { enabled: true, accepted: true } })
  })
  return reports
}

// 这些用例故意制造失败：控制台里的这几种是预期的，别的报错照样算
function dropExpected(page, patterns) {
  const rest = page.errors.filter(e => !patterns.some(re => re.test(e)))
  page.errors.length = 0
  page.errors.push(...rest)
}

test('点「消息」时页面文件没下下来：路由接住重试，不上报', async ({ asUser }) => {
  const page = await asUser(ADMIN_ID, 'admin')
  const reports = await captureReports(page)
  await page.goto('/manage')
  await expect(page.getByRole('button', { name: '消息', exact: true })).toBeVisible()
  // 前两次请求掐断：路由再跳一次也失败，整页打开时才下下来
  let aborted = 0
  await page.route(/\/assets\/MessagesView-[^/]*\.js$/, route => {
    if (aborted < 2) { aborted++; return route.abort() }
    return route.continue()
  })
  await page.getByRole('button', { name: '消息', exact: true }).click()
  await expect(page).toHaveURL(/\/messages/, { timeout: 15_000 })
  await expect.poll(() => aborted).toBeGreaterThan(0)
  await page.waitForTimeout(1000)
  expect(reports.map(r => r.message)).toEqual([])
  dropExpected(page, [/dynamically imported module|Failed to load resource/])
})

test('网络中断已提示的不报；裸 fetch 失败和没被兜住的页面文件失败照报', async ({ asUser }) => {
  const page = await asUser(ADMIN_ID, 'admin')
  const reports = await captureReports(page)
  await page.goto('/manage')
  await expect(page.getByRole('button', { name: '消息', exact: true })).toBeVisible()
  await page.evaluate(() => {
    // api.js 在请求没送出去时抛的错：带 network；被别处包一层放进 cause 的也算
    const net = Object.assign(new Error('网络连接中断，请检查网络后重试'), { network: true })
    Promise.reject(net)
    Promise.reject(new Error('保存失败', { cause: net }))
    // 没经过 api.js 的裸 fetch 失败，没人提示用户
    Promise.reject(new TypeError('Load failed'))
    // 路由没接住的页面文件失败（比如异步组件）
    Promise.reject(new TypeError('Failed to fetch dynamically imported module: /assets/GeoMap-x.js'))
  })
  await expect.poll(() => reports.length).toBe(2)
  await page.waitForTimeout(500)
  expect(reports.map(r => r.message).sort()).toEqual([
    'Failed to fetch dynamically imported module: /assets/GeoMap-x.js',
    'Load failed',
  ])
  expect(reports.every(r => r.kind === 'rejection')).toBe(true)
  dropExpected(page, [/网络连接中断|保存失败|Load failed|dynamically imported module/])
})
