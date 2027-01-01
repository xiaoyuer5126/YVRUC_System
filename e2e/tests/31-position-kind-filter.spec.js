// 活动详情岗位区的「可报名 / 仅候补 / 不可报名」筛选：三类各自勾选，至少留一个；
// 分类跟报名按钮一致，本人报上的岗位怎么勾都显示；名额、暂停变了刷新后跟着挪类，
// 筛完一个不剩时写明。用自己现建的活动，不碰演示数据里的活动。
import { request as pwRequest } from '@playwright/test'
import { test, expect, login, api, ADMIN_ID, BASE, positionRow, localTime, PNG } from '../lib.js'

const PHONE = { width: 390, height: 844 }
let admin, actId, stu, other, names, posts

async function uploadQr(who) {
  const ctx = await pwRequest.newContext({ baseURL: BASE })
  const r = await ctx.post('/api/staff/upload-image', {
    headers: { 'X-YVRUC': '1', Cookie: `yvruc_session=${who.token}`, 'X-Identity': 'admin' },
    multipart: { file: { name: 'qr.png', mimeType: 'image/png', buffer: PNG } } })
  const body = await r.json()
  await ctx.dispose()
  if (!r.ok()) throw new Error(`上传二维码失败：${r.status()} ${JSON.stringify(body)}`)
  return body.id
}

test.beforeAll(async () => {
  admin = await login(ADMIN_ID)
  const n = Date.now() % 10000
  names = { open: `筛选空位岗${n}`, wait: `筛选候补岗${n}`, full: `筛选满员岗${n}`,
            mine: `筛选我的岗${n}` }
  const { id } = await api(admin, 'POST', '/api/staff/activities', {
    title: `岗位筛选测试 ${n}`, organizer: '校青协测试部', intro: '点击测试自动建的活动。',
    location: '世纪馆', contact_group_qr: await uploadQr(admin),
    contacts: [{ name: '测试联系人', phone: 'wx-e2e' }],
    reg_start: localTime(-60), reg_end: localTime(5 * 24 * 60),
  }, 'admin')
  actId = id
  // 各在不同的一天，互不冲突
  const day = 24 * 60
  const post = (name, k, quota, waitlist) => api(admin, 'POST', `/api/staff/activities/${id}/posts`, {
    name, location: '东门', quota, waitlist_quota: waitlist, service_task: '引导入场',
    periods: [{ start_time: localTime((6 + k) * day), end_time: localTime((6 + k) * day + 120) }],
  }, 'admin')
  posts = {
    open: await post(names.open, 0, 5, 3),
    wait: await post(names.wait, 1, 1, 3),
    full: await post(names.full, 2, 1, 0),
    mine: await post(names.mine, 3, 1, 0),
  }
  await api(admin, 'POST', `/api/staff/activities/${id}/submit`,
    { department_id: 'council', publish_mode: 'auto' }, 'admin')
  await api(admin, 'POST', `/api/staff/activities/${id}/decide`, { approve: true }, 'admin')

  const users = (await api(admin, 'GET', '/api/staff/users?size=100', undefined, 'admin')).items
  const pool = users.filter(u => u.profile_complete && /^20\d{7}$/.test(u.student_id)
    && (u.roles || ['student']).includes('student'))
  expect(pool.length, '演示数据里资料完整的学生不够').toBeGreaterThanOrEqual(8)
  const [filler, a, b] = [pool.at(-8), pool.at(-7), pool.at(-6)].map(u => u.student_id)
  stu = a
  other = b
  // filler 占掉候补岗和满员岗的唯一名额；stu 报上「我的岗」（满员、不设候补）。
  // 用例失败重试时 beforeAll 会再建一个同时段的活动，跨活动冲突直接确认
  const enroll = async (who, p) => api(await login(who), 'POST',
    `/api/activities/${id}/shifts/${p.shift_id}/enroll`, { position_id: p.id, confirm_conflict: true })
  await enroll(filler, posts.wait)
  await enroll(filler, posts.full)
  await enroll(stu, posts.mine)
})


async function shot(page, name) {  // 临时：把截图打进日志（CI 机器没有中文字体，现挂一份）
  // 页面的 CSP 只许同源样式和字体：CSS 内联进去，字体文件走同源地址、由这里代取
  const css = await (await fetch('https://fonts.googleapis.com/css2?family=Noto+Sans+SC:wght@400;600&display=block',
    { headers: { 'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36' } })).text()
  await page.route('**/__gf/**', async r => {
    const u = decodeURIComponent(r.request().url().split('/__gf/')[1])
    const f = await fetch(u)
    await r.fulfill({ body: Buffer.from(await f.arrayBuffer()), contentType: 'font/woff2' })
  })
  const local = css.replace(/url\((https:\/\/fonts\.gstatic\.com[^)]+)\)/g, (_, u) => `url(/__gf/${encodeURIComponent(u)})`)
  await page.addStyleTag({ content: local + " * { font-family: 'Noto Sans SC', sans-serif !important; }" })
  await page.waitForTimeout(2000)
  await page.evaluate(() => document.fonts.ready)
  await page.locator('.toolbar').evaluate(el => el.scrollIntoView({ block: 'start' }))
  await page.waitForTimeout(500)
  await page.evaluate(() => document.fonts.ready)
  const b = (await page.screenshot({ type: 'jpeg', quality: 70 })).toString('base64')
  for (let i = 0; i < b.length; i += 4000) console.log(`SHOT ${name} ${i / 4000} ${b.slice(i, i + 4000)}`)
}

/** 三个勾选按钮之一。「不可报名」里含「可报名」，按整段文字认 */
const kind = (page, label) => page.locator('[data-test="kind-filter"] .el-checkbox-button')
  .filter({ hasText: new RegExp(`^\\s*${label} \\d+\\s*$`) })

test('电脑：三类各自勾选，至少留一个；本人报上的岗位始终显示', async ({ asUser }) => {
  const page = await asUser(stu)
  await page.goto(`/activity/${actId}`)
  await expect(kind(page, '可报名')).toHaveText(/可报名 1/)
  await expect(kind(page, '仅候补')).toHaveText(/仅候补 1/)
  await expect(kind(page, '不可报名')).toHaveText(/不可报名 1/)
  await expect(page.locator('[data-test="kind-filter"] .el-checkbox-button.is-checked')).toHaveCount(3)
  await shot(page, 'desktop-all')
  // 按钮和分类是同一套判断
  await expect(positionRow(page, names.open).getByRole('button', { name: '选中' })).toBeEnabled()
  await expect(positionRow(page, names.wait).getByRole('button', { name: '候补' })).toBeEnabled()
  await expect(positionRow(page, names.full).getByRole('button', { name: '候补' })).toBeDisabled()

  await kind(page, '可报名').click()
  await expect(positionRow(page, names.open)).toHaveCount(0)
  await expect(positionRow(page, names.wait)).toBeVisible()
  await expect(positionRow(page, names.mine)).toBeVisible()
  await shot(page, 'desktop-filtered')

  await kind(page, '仅候补').click()
  await expect(positionRow(page, names.wait)).toHaveCount(0)
  await expect(positionRow(page, names.full)).toBeVisible()
  await expect(positionRow(page, names.mine)).toBeVisible()

  // 最后一个勾点不掉：只剩它时它就灰着点不了
  await expect(kind(page, '不可报名')).toHaveClass(/is-checked/)
  await expect(kind(page, '不可报名')).toHaveClass(/is-disabled/)
  await expect(positionRow(page, names.full)).toBeVisible()

  // 按岗位看用的是同一份筛选
  await page.locator('.el-radio-button').filter({ hasText: '按岗位看' }).click()
  await expect(positionRow(page, names.open)).toHaveCount(0)
  await expect(positionRow(page, names.full)).toBeVisible()
  await expect(positionRow(page, names.mine)).toBeVisible()
  await kind(page, '可报名').click()
  await expect(positionRow(page, names.open)).toBeVisible()
  await page.locator('.el-radio-button').filter({ hasText: '按时间看' }).click()
})

test('手机：只看仅候补；岗位暂停后刷新跟着挪类，一个不剩时写明', async ({ asUser }) => {
  const page = await asUser(other)
  await page.setViewportSize(PHONE)
  await page.goto(`/activity/${actId}`)
  const card = name => page.locator('.m-shift').filter({ hasText: name })
  await expect(kind(page, '不可报名')).toHaveText(/不可报名 2/)
  await kind(page, '可报名').click()
  await kind(page, '不可报名').click()
  await expect(card(names.wait)).toBeVisible()
  await expect(card(names.open)).toHaveCount(0)
  await expect(card(names.full)).toHaveCount(0)
  await expect(card(names.mine)).toHaveCount(0)
  await shot(page, 'phone-wait')

  await api(admin, 'POST', `/api/staff/posts/${posts.wait.id}/pause`, { paused: true }, 'admin')
  await page.getByRole('button', { name: '刷新' }).first().click()
  await expect(kind(page, '仅候补')).toHaveText(/仅候补 0/)
  await expect(kind(page, '不可报名')).toHaveText(/不可报名 3/)
  await expect(card(names.wait)).toHaveCount(0)
  await expect(page.getByText('没有符合所选类别的岗位')).toBeVisible()
  await shot(page, 'phone-empty')
})

test('临时：手机全貌截图', async ({ asUser }) => {
  const page = await asUser(stu)
  await page.setViewportSize(PHONE)
  await page.goto(`/activity/${actId}`)
  await expect(kind(page, '可报名')).toBeVisible()
  await shot(page, 'phone-all')
})
