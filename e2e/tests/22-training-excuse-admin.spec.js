// 管理端看培训请假：志愿者管理页列出请着假的人和原因；签到面板的场次按开始时间排，
// 培训名单的「岗位」写本人报的服务岗位，能只看已请假的人。
import { request as pwRequest } from '@playwright/test'
import { test, expect, login, api, ADMIN_ID, BASE, localTime, PNG } from '../lib.js'

let admin
test.beforeAll(async () => { admin = await login(ADMIN_ID) })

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

test('管理者看得到谁请了培训假、为什么，签到面板岗位列写服务岗位', async ({ asUser }) => {
  const stamp = Date.now()
  const TRAIN = `岗前培训${stamp % 10000}`
  const REASON = `与期中考试冲突${stamp % 1000}`
  const { id } = await api(admin, 'POST', '/api/staff/activities', {
    title: `培训请假管理测试 ${stamp}`, organizer: '校青协测试部', intro: '点击测试自动建的活动。',
    location: '世纪馆', contact_group_qr: await uploadQr(admin),
    contacts: [{ name: '测试联系人', phone: 'wx-e2e' }],
    reg_start: localTime(-60), reg_end: localTime(5 * 24 * 60),
  }, 'admin')
  const day = 6 * 24 * 60
  const east = await api(admin, 'POST', `/api/staff/activities/${id}/posts`, {
    name: '东门引导', location: '东门', quota: 5, service_task: '引导入场',
    periods: [{ start_time: localTime(day), end_time: localTime(day + 180) }],
  }, 'admin')
  // 培训比岗位早三天：场次下拉里它该排在最前面
  await api(admin, 'POST', `/api/staff/activities/${id}/shifts`, {
    name: TRAIN, kind: 'training', location: '排练厅',
    applies_to_positions: [],
    periods: [{ start_time: localTime(3 * 24 * 60), end_time: localTime(3 * 24 * 60 + 60) }],
  }, 'admin')
  await api(admin, 'POST', `/api/staff/activities/${id}/submit`,
    { department_id: 'council', publish_mode: 'auto' }, 'admin')
  await api(admin, 'POST', `/api/staff/activities/${id}/decide`, { approve: true }, 'admin')

  const users = (await api(admin, 'GET', '/api/staff/users?size=100', undefined, 'admin')).items
  const pool = users.filter(u => u.profile_complete && /^20\d{7}$/.test(u.student_id)
    && (u.roles || ['student']).includes('student'))
  const [other, stu] = [pool.at(-3), pool.at(-2)]
  expect(other, '演示数据里资料完整的学生不够三个').toBeTruthy()
  // 另一个人也报东门引导、不请假：名单上他排在请假的人前面
  const you = await login(other.student_id)
  const me = await login(stu.student_id)
  let detail = await api(me, 'GET', `/api/activities/${id}`)
  const g = detail.shifts.find(s => s.positions.some(p => p.id === east.id))
  for (const who of [me, you]) {
    await api(who, 'POST', `/api/activities/${id}/shifts/${g.id}/enroll`,
      { position_id: east.id, confirm_conflict: true })
  }
  detail = await api(me, 'GET', `/api/activities/${id}`)
  const att = detail.shifts.find(s => s.id === g.id).attached.find(a => a.name === TRAIN)
  await api(me, 'POST', `/api/activities/enrollments/${att.my_enrollment_id}/excuse`,
    { excused: true, reason: REASON })

  const page = await asUser(ADMIN_ID, 'admin')
  await page.goto(`/manage/${id}?tab=roster`)
  const card = page.locator('.wl-card').filter({ hasText: '培训/彩排请假' })
  await expect(card).toContainText('培训/彩排请假（1 人）')
  await expect(card).toContainText(stu.name)
  await expect(card).toContainText(TRAIN)
  await expect(card).toContainText('所在岗位：东门引导')
  await expect(card).toContainText(REASON)

  await page.goto(`/manage/${id}?tab=checkin`)
  // 场次下拉按开始时间排：培训在东门引导前面，大屏默认就是它
  await page.locator('.toolbar').filter({ hasText: '大屏显示' })
    .locator('.el-select').first().click()
  const opts = page.locator('.el-select-dropdown:visible .el-select-dropdown__item')
  await expect(opts.first()).toContainText(TRAIN)
  await expect(opts.nth(1)).toContainText('东门引导')
  await page.keyboard.press('Escape')

  const list = page.locator('.el-card').filter({ has: page.getByPlaceholder('输入姓名、学号或手机号') })
  const row = list.locator('.el-table__body tr').filter({ hasText: stu.name })
  await expect(row).toContainText('东门引导')
  await expect(row).toContainText('已请假')
  await expect(row).not.toContainText('待分配')
  const rows = list.locator('.el-table__body tr')
  await expect(rows).toHaveCount(2)
  await expect(rows.last()).toContainText(stu.name)
  // 状态筛选选「已请假」：只剩他一个
  await list.locator('.el-select').filter({ hasText: '全部状态' }).click()
  await page.locator('.el-select-dropdown__item:visible').filter({ hasText: '已请假' }).click()
  await expect(list.locator('.el-table__body tr')).toHaveCount(1)
  await expect(row).toBeVisible()
})
