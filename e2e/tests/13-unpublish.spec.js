// 撤回发布：没人报名的已发布活动，管理员在活动页顶上点「撤回发布」→ 确认 →
// 回到待发布；志愿者打开旧链接看到「该活动暂未发布」。
import { request as pwRequest } from '@playwright/test'
import { test, expect, login, api, ADMIN_ID, BASE, toast, confirmBox, localTime,
         PNG } from '../lib.js'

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

test('撤回发布：确认后回到待发布，志愿者看到暂未发布', async ({ asUser }) => {
  const title = `撤回发布测试 ${Date.now()}`
  // 建活动、审批通过即发布都不是这条要测的，直接调接口
  const { id } = await api(admin, 'POST', '/api/staff/activities', {
    title, organizer: '校青协测试部', intro: '点击测试自动建的活动。', location: '世纪馆',
    contact_group_qr: await uploadQr(admin),
    contacts: [{ name: '测试联系人', phone: 'wx-e2e' }],
    reg_start: localTime(-60), reg_end: localTime(4 * 24 * 60),
  }, 'admin')
  await api(admin, 'POST', `/api/staff/activities/${id}/posts`, {
    name: '现场引导', location: '', quota: 5, service_task: '引导入场',
    periods: [{ start_time: localTime(5 * 24 * 60), end_time: localTime(5 * 24 * 60 + 180) }],
  }, 'admin')
  await api(admin, 'POST', `/api/staff/activities/${id}/submit`,
    { department_id: 'council', publish_mode: 'auto' }, 'admin')
  await api(admin, 'POST', `/api/staff/activities/${id}/decide`, { approve: true }, 'admin')

  const page = await asUser(ADMIN_ID, 'admin')
  await page.goto(`/manage/${id}`)
  await page.getByRole('button', { name: '撤回发布' }).click()
  const box = page.locator('.el-message-box:visible')
  await expect(box.getByText('撤回发布', { exact: true })).toBeVisible()
  await expect(box.getByText('撤回后活动将从活动广场下架，回到「待发布」状态，岗位和设置保持不变，'
    + '可随时重新发布。重新发布时不会再次发送上新提醒。确定撤回吗？')).toBeVisible()
  await confirmBox(page)
  await toast(page, '已撤回发布')
  await expect(page.getByRole('button', { name: '立即发布' })).toBeVisible()
  const d = await api(admin, 'GET', `/api/staff/activities?q=${encodeURIComponent(title)}&size=5`,
    undefined, 'admin')
  expect(d.items.find(a => a.id === id)?.status).toBe('approved')

  const users = (await api(admin, 'GET', '/api/staff/users?size=100', undefined, 'admin')).items
  const stu = users.find(u => u.profile_complete && /^20\d{7}$/.test(u.student_id)
    && (u.roles || ['student']).includes('student'))
  const vp = await asUser(stu.student_id)
  await vp.goto(`/activity/${id}`)
  await expect(vp.getByText('该活动暂未发布')).toBeVisible()
})
