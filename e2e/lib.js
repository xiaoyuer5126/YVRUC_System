// 点击测试共用的几样：以某人身份打开页面、直接调接口准备数据、每一步都查有没有 JS 报错。
import { readFileSync } from 'node:fs'
import { test as base, expect, request as pwRequest } from '@playwright/test'

export const BASE = process.env.BASE_URL || 'http://127.0.0.1:8080'
export const PASSWORD = process.env.DEMO_PASSWORD || 'devpass'
export const ADMIN_ID = '2025001'
const COOKIE = 'yvruc_session'

// 当前的协议版本，和前端用的是同一个文件里那一串
export const LEGAL_VERSION = readFileSync(new URL('../web/src/legal/index.js', import.meta.url), 'utf8')
  .match(/LEGAL_VERSION = '([^']+)'/)[1]

/** 演示登录，返回 { token, user }。令牌只在 Set-Cookie 里。
 *  默认顺带同意当前版本的用户协议与隐私政策：不同意的话一进平台就被同意框挡住，
 *  别的用例什么都点不了。要测同意框本身时传 { consent: false }。 */
export async function login(studentId, { consent = true } = {}) {
  const ctx = await pwRequest.newContext({ baseURL: BASE })
  const r = await ctx.post('/api/auth/demo-login', {
    headers: { 'X-YVRUC': '1' }, data: { student_id: studentId, password: PASSWORD } })
  if (!r.ok()) throw new Error(`演示登录 ${studentId} 失败：${r.status()} ${await r.text()}`)
  const cookie = r.headers()['set-cookie'] || ''
  const token = (cookie.match(new RegExp(`${COOKIE}=([^;]+)`)) || [])[1]
  const { user } = await r.json()
  await ctx.dispose()
  if (!token) throw new Error(`演示登录 ${studentId} 没拿到会话 cookie`)
  if (!consent) return { token, user }
  const agreed = await api({ token }, 'POST', '/api/me/legal-consent', { version: LEGAL_VERSION })
  return { token, user: agreed.user }
}

/** 以 who 的身份直接调接口（准备数据、查结果用，不经过页面）。identity 是身份视角。 */
export async function api(who, method, path, body, identity) {
  const ctx = await pwRequest.newContext({ baseURL: BASE })
  const headers = { 'X-YVRUC': '1', Cookie: `${COOKIE}=${who.token}` }
  if (identity) headers['X-Identity'] = identity
  const r = await ctx.fetch(path, { method, headers, data: body })
  const text = await r.text()
  await ctx.dispose()
  if (!r.ok()) throw new Error(`${method} ${path} → ${r.status()} ${text.slice(0, 300)}`)
  try { return JSON.parse(text) } catch { return text }
}

// 接口回 4xx 时浏览器会在控制台打一行「Failed to load resource」：那是业务上的拒绝
// （名额已满、没权限），页面会弹提示，不算 JS 报错。5xx 照算
const BENIGN = [/Failed to load resource: the server responded with a status of 4\d\d/]

/**
 * test 换成带 asUser 的版本：asUser(学号, 身份视角) 打开一个已登录的页面，
 * 并从此收集这个页面的 JS 报错（未捕获异常、console.error）。每个用例结束时
 * 断言一条报错都没有——「点了按钮就报错、页面照常显示」正是这套测试要抓的。
 */
export const test = base.extend({
  asUser: async ({ browser }, use) => {
    const opened = []
    await use(async (studentId, identity = 'student', { consent = true } = {}) => {
      const { token, user } = await login(studentId, { consent })
      const context = await browser.newContext()
      await context.addCookies([{ name: COOKIE, value: token, url: `${BASE}/api/`, httpOnly: true, sameSite: 'Lax' }])
      await context.addInitScript(([u, id]) => {
        localStorage.setItem('yvruc_user', u)
        localStorage.setItem('yvruc_locale', 'zh')
        if (!sessionStorage.getItem('yvruc_active_identity')) sessionStorage.setItem('yvruc_active_identity', id)
      }, [JSON.stringify(user), identity])
      const page = await context.newPage()
      page.errors = []
      page.on('pageerror', e => page.errors.push(`未捕获异常：${e.message}`))
      page.on('console', m => {
        if (m.type() !== 'error') return
        const text = m.text()
        if (!BENIGN.some(re => re.test(text))) page.errors.push(`console.error：${text.slice(0, 300)}`)
      })
      page.who = { token, user }
      opened.push(page)
      return page
    })
    for (const page of opened) {
      expect(page.errors, '页面上不该有 JS 报错').toEqual([])
      await page.context().close()
    }
  },
})

export { expect }

/** 等 Element 的提示条出现并含这段文字。 */
export async function toast(page, text) {
  await expect(page.locator('.el-message').filter({ hasText: text }).first()).toBeVisible()
}

/** 当前打开的 Element 弹窗（el-dialog / el-drawer / 确认框），按标题找。 */
export function dialog(page, title) {
  return page.locator('.el-dialog:visible, .el-drawer:visible, .el-message-box:visible')
    .filter({ hasText: title }).last()
}

/** 当前打开的确认框（ElMessageBox）里点某个按钮。 */
export async function confirmBox(page, button = '确定') {
  const box = page.locator('.el-message-box:visible').last()
  await expect(box).toBeVisible()
  await box.getByRole('button', { name: button }).click()
}

/** 上海时间的「YYYY-MM-DDTHH:MM」，offsetMin 分钟之后。后端收的时间都是不带时区的本地时间。 */
export function localTime(offsetMin = 0) {
  return new Date(Date.now() + (offsetMin + 8 * 60) * 60_000).toISOString().slice(0, 16)
}

/** 管理端按标题找活动 id（标题要一字不差）。 */
export async function activityId(admin, title) {
  const d = await api(admin, 'GET', `/api/staff/activities?q=${encodeURIComponent(title)}&size=20`,
    undefined, 'admin')
  const hit = d.items.find(a => a.title === title)
  if (!hit) throw new Error(`演示数据里没有活动「${title}」`)
  return hit.id
}

/** 活动名单（已报名、候补/待确认、退选），管理员视角。 */
export function roster(admin, actId) {
  return api(admin, 'GET', `/api/staff/activities/${actId}/roster`, undefined, 'admin')
}

/** 活动详情页（宽屏）里某个岗位的那一行。 */
export function positionRow(page, name) {
  return page.locator('.el-table__body tr').filter({ hasText: name }).first()
}

/** 报名、转正成功后会弹「志愿者联络群」，有就关掉，免得挡住后面的点击。 */
export async function closeGroupQr(page) {
  const btn = page.locator('.el-dialog:visible').filter({ hasText: '志愿者联络群' })
    .getByRole('button', { name: '知道了' })
  await btn.waitFor({ state: 'visible', timeout: 3000 }).then(() => btn.click()).catch(() => {})
}

/** 表单里某个 label 那一项的输入框（el-input / textarea）。 */
export function field(scope, label) {
  return scope.locator('.el-form-item').filter({ has: scope.page().locator('.el-form-item__label', { hasText: label }) })
    .locator('input:not([type=file]), textarea').first()
}

/** Element 的日期时间选择器（桌面视口）：输入「YYYY-MM-DD HH:mm」后回车。 */
export async function pickTime(scope, placeholder, value) {
  const input = scope.getByPlaceholder(placeholder)
  await input.click()
  await input.fill(value.replace('T', ' '))
  await input.press('Enter')
  // 点一下弹窗标题收起面板。不能按 Esc：那会连弹窗一起关，表单填了一半会弹「放弃编辑」
  await scope.locator('.el-dialog__header').first().click()
  await expect(scope.page().locator('.el-picker-panel:visible')).toHaveCount(0)
}

/** el-select：点开后选含这段文字的选项。 */
export async function choose(page, select, optionText) {
  await select.click()
  await page.locator('.el-select-dropdown:visible .el-select-dropdown__item')
    .filter({ hasText: optionText }).first().click()
}

// 1×1 的 PNG：上传接口按文件头认图片，改个后缀不行
export const PNG = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==', 'base64')
