// 培训挂在几个岗位下面：活动页只在本人报的岗位下面标「您需要参加」；右侧冲突框不列
// 本活动的报名；「我的报名」的培训行显示地点、能直接请假和销假。
import { request as pwRequest } from '@playwright/test'
import { test, expect, login, api, ADMIN_ID, BASE, toast, localTime, PNG } from '../lib.js'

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

test('培训只在本人报的岗位下标红，「我的报名」里能请假', async ({ asUser }) => {
  const stamp = Date.now()
  const TRAIN = `集中培训${stamp % 10000}`
  // 建活动、审批通过即发布都不是这条要测的，直接调接口
  const { id } = await api(admin, 'POST', '/api/staff/activities', {
    title: `培训请假测试 ${stamp}`, organizer: '校青协测试部', intro: '点击测试自动建的活动。',
    location: '世纪馆', contact_group_qr: await uploadQr(admin),
    contacts: [{ name: '测试联系人', phone: 'wx-e2e' }],
    reg_start: localTime(-60), reg_end: localTime(5 * 24 * 60),
  }, 'admin')
  // 两个岗位时段重叠：本人只报东门，西门不该出现在冲突框里，也不该标「您需要参加」
  const day = 6 * 24 * 60
  const east = await api(admin, 'POST', `/api/staff/activities/${id}/posts`, {
    name: '东门引导', location: '东门', quota: 5, service_task: '引导入场',
    periods: [{ start_time: localTime(day), end_time: localTime(day + 180) }],
  }, 'admin')
  const west = await api(admin, 'POST', `/api/staff/activities/${id}/posts`, {
    name: '西门引导', location: '西门', quota: 5, service_task: '引导入场',
    periods: [{ start_time: localTime(day + 60), end_time: localTime(day + 240) }],
  }, 'admin')
  // 培训不填地点：「我的报名」里应显示活动地点
  await api(admin, 'POST', `/api/staff/activities/${id}/shifts`, {
    name: TRAIN, kind: 'training', location: '',
    applies_to_positions: [east.id, west.id],
    periods: [{ start_time: localTime(3 * 24 * 60), end_time: localTime(3 * 24 * 60 + 60) }],
  }, 'admin')
  await api(admin, 'POST', `/api/staff/activities/${id}/submit`,
    { department_id: 'council', publish_mode: 'auto' }, 'admin')
  await api(admin, 'POST', `/api/staff/activities/${id}/decide`, { approve: true }, 'admin')

  const users = (await api(admin, 'GET', '/api/staff/users?size=100', undefined, 'admin')).items
  const stu = users.filter(u => u.profile_complete && /^20\d{7}$/.test(u.student_id)
    && (u.roles || ['student']).includes('student')).at(-1)
  expect(stu, '演示数据里没有资料完整的学生').toBeTruthy()
  const me = await login(stu.student_id)
  const detail = await api(me, 'GET', `/api/activities/${id}`)
  const g = detail.shifts.find(s => s.positions.some(p => p.id === east.id))
  await api(me, 'POST', `/api/activities/${id}/shifts/${g.id}/enroll`, { position_id: east.id })

  const page = await asUser(stu.student_id)
  await page.goto(`/activity/${id}`)
  const items = page.locator('.att-item:visible').filter({ hasText: TRAIN })
  for (const view of ['按时间看', '按岗位看']) {
    await page.locator('.el-radio-button').filter({ hasText: view }).click()
    await expect(items, `${view}：培训挂在两个岗位下面`).toHaveCount(2)
    await expect(items.filter({ hasText: '您需要参加' }), `${view}：只在东门下面标`).toHaveCount(1)
    await expect(items.filter({ hasText: '我无法参加' })).toHaveCount(1)
  }
  await expect(page.getByText('您有时间冲突的志愿活动')).toHaveCount(0)

  await page.goto('/my')
  const row = page.locator('.el-table__body tr').filter({ hasText: TRAIN }).first()
  await expect(row).toContainText('随岗位的报名产生')
  await expect(row).toContainText('世纪馆')
  await expect(row).not.toContainText('岗位待分配')
  await row.getByRole('button', { name: '请假', exact: true }).click()
  const box = page.locator('.el-message-box:visible').last()
  await box.locator('input').fill('与专业课时间冲突')
  await box.getByRole('button', { name: '提交请假' }).click()
  await toast(page, '已请假，负责人会看到')
  await expect(row).toContainText('已请假')
  await row.getByRole('button', { name: '销假', exact: true }).click()
  await toast(page, '已销假')
  await expect(row.getByRole('button', { name: '请假', exact: true })).toBeVisible()
})
