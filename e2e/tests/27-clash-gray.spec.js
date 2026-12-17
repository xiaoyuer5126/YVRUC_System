// 本活动里和已报岗位冲突的岗位：「选中」「候补」灰着点不了，文字不变。
// 电脑上悬停说原因（时段重叠 / 手动设的不能同时报），手机上点一下弹出同一句；
// 退掉已报的岗位后马上恢复。用自己现建的活动，不碰演示数据里的活动。
import { request as pwRequest } from '@playwright/test'
import { test, expect, login, api, ADMIN_ID, BASE, positionRow, closeGroupQr,
         confirmBox, dialog, toast, localTime, PNG } from '../lib.js'

const PHONE = { width: 390, height: 844 }
let admin, actId, stu, names, posts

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
  // 甲、乙时段重叠；丙在另一天，与甲手动设了「不能同时报」
  names = { a: `冲突甲岗${n}`, b: `冲突乙岗${n}`, c: `冲突丙岗${n}` }
  const { id } = await api(admin, 'POST', '/api/staff/activities', {
    title: `冲突置灰测试 ${n}`, organizer: '校青协测试部', intro: '点击测试自动建的活动。',
    location: '世纪馆', contact_group_qr: await uploadQr(admin),
    contacts: [{ name: '测试联系人', phone: 'wx-e2e' }],
    reg_start: localTime(-60), reg_end: localTime(5 * 24 * 60),
  }, 'admin')
  actId = id
  const day = 6 * 24 * 60
  const post = (name, start, end) => api(admin, 'POST', `/api/staff/activities/${id}/posts`, {
    name, location: '东门', quota: 5, service_task: '引导入场',
    periods: [{ start_time: localTime(start), end_time: localTime(end) }],
  }, 'admin')
  posts = {
    a: await post(names.a, day, day + 180),
    b: await post(names.b, day + 60, day + 240),
    c: await post(names.c, day + 24 * 60, day + 24 * 60 + 120),
  }
  await api(admin, 'PUT', `/api/staff/activities/${id}/shift-conflicts`,
    { pairs: [[posts.a.shift_id, posts.c.shift_id]] }, 'admin')
  await api(admin, 'POST', `/api/staff/activities/${id}/submit`,
    { department_id: 'council', publish_mode: 'auto' }, 'admin')
  await api(admin, 'POST', `/api/staff/activities/${id}/decide`, { approve: true }, 'admin')

  const users = (await api(admin, 'GET', '/api/staff/users?size=100', undefined, 'admin')).items
  const pool = users.filter(u => u.profile_complete && /^20\d{7}$/.test(u.student_id)
    && (u.roles || ['student']).includes('student'))
  expect(pool.length, '演示数据里资料完整的学生不够').toBeGreaterThanOrEqual(5)
  stu = pool.at(-5).student_id
})

/** 灰按钮外面那层（悬停、点击都落在它上面） */
const clashIn = row => row.locator('[data-test="clash"]')

test('电脑：报上甲后乙、丙灰掉，悬停说原因；退掉甲马上恢复', async ({ asUser }) => {
  const page = await asUser(stu)
  await page.goto(`/activity/${actId}`)
  const rowA = positionRow(page, names.a)
  const rowB = positionRow(page, names.b)
  const rowC = positionRow(page, names.c)
  await expect(rowB.getByRole('button', { name: '选中' })).toBeEnabled()

  await rowA.getByRole('button', { name: '选中' }).click()
  await dialog(page, '确认报名').getByRole('button', { name: '确认报名', exact: true }).click()
  await toast(page, '报名成功')
  await closeGroupQr(page)

  // 不用刷新：报名成功后页面重拉数据，按钮跟着灰掉，文字还是「选中」
  await expect(rowB.getByRole('button', { name: '选中' })).toBeDisabled()
  await expect(rowC.getByRole('button', { name: '选中' })).toBeDisabled()
  await clashIn(rowB).hover()
  await expect(page.getByRole('tooltip').filter({ hasText: `与您已报的「${names.a}」时间重叠` }))
    .toBeVisible()
  await clashIn(rowC).hover()
  await expect(page.getByRole('tooltip').filter({ hasText: `与您已报的「${names.a}」不能同时报名` }))
    .toBeVisible()

  // 按岗位看是同一个按钮
  await page.locator('.el-radio-button').filter({ hasText: '按岗位看' }).click()
  await expect(positionRow(page, names.b).getByRole('button', { name: '选中' })).toBeDisabled()
  await page.locator('.el-radio-button').filter({ hasText: '按时间看' }).click()

  await rowA.getByRole('button', { name: '退选' }).click()
  await confirmBox(page)
  await toast(page, '退选成功')
  await expect(rowB.getByRole('button', { name: '选中' })).toBeEnabled()
  await expect(rowC.getByRole('button', { name: '选中' })).toBeEnabled()
  await expect(page.locator('[data-test="clash"]')).toHaveCount(0)
})

test('手机：点一下灰按钮弹出原因', async ({ asUser }) => {
  const me = await login(stu)
  await api(me, 'POST', `/api/activities/${actId}/shifts/${posts.a.shift_id}/enroll`,
    { position_id: posts.a.id })
  const page = await asUser(stu)
  await page.setViewportSize(PHONE)
  await page.goto(`/activity/${actId}`)
  const card = page.locator('.m-shift').filter({ hasText: names.b })
  await expect(card.getByRole('button', { name: '选中' })).toBeDisabled()
  await clashIn(card).click()
  await toast(page, `与您已报的「${names.a}」时间重叠`)
})
