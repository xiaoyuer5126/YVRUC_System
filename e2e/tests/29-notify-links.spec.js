// 发通知带链接：管理者在「发送通知」里加链接（网址不对当场提示），志愿者在「消息通知」
// 里看到正文网址可点、每个链接一个按钮，点「复制链接」不跳页。
import { request as pwRequest } from '@playwright/test'
import { test, expect, login, api, ADMIN_ID, BASE, toast, localTime, PNG, dialog } from '../lib.js'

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

test('发通知带链接：站内可点可复制', async ({ asUser }) => {
  const stamp = Date.now()
  const start = 55 * 24 * 60 + (stamp % 7000)
  const { id } = await api(admin, 'POST', '/api/staff/activities', {
    title: `通知链接测试 ${stamp}`, organizer: '校青协测试部', intro: '点击测试自动建的活动。',
    location: '世纪馆', contact_group_qr: await uploadQr(admin),
    contacts: [{ name: '测试联系人', phone: 'wx-e2e' }],
    reg_start: localTime(-60), reg_end: localTime(5 * 24 * 60),
  }, 'admin')
  const post = await api(admin, 'POST', `/api/staff/activities/${id}/posts`, {
    name: '引导', location: '', quota: 5, service_task: '引导',
    // 排在别的用例都不用的日子：同一个演示学生在别的用例里报过岗位，时段撞了报不上
    periods: [{ start_time: localTime(start), end_time: localTime(start + 60) }],
  }, 'admin')
  await api(admin, 'POST', `/api/staff/activities/${id}/submit`,
    { department_id: 'council', publish_mode: 'auto' }, 'admin')
  await api(admin, 'POST', `/api/staff/activities/${id}/decide`, { approve: true }, 'admin')

  const users = (await api(admin, 'GET', '/api/staff/users?size=100', undefined, 'admin')).items
  const stu = users.filter(u => u.profile_complete && /^20\d{7}$/.test(u.student_id)
    && (u.roles || ['student']).includes('student')).at(-3)
  expect(stu, '演示数据里没有资料完整的学生').toBeTruthy()
  const me = await login(stu.student_id)
  const detail = await api(me, 'GET', `/api/activities/${id}`)
  const g = detail.shifts.find(s => s.positions.some(p => p.id === post.id))
  await api(me, 'POST', `/api/activities/${id}/shifts/${g.id}/enroll`, { position_id: post.id })

  // 管理者发通知：网址不对当场提示，改对了再发
  const mgr = await asUser(ADMIN_ID, 'admin')
  await mgr.goto(`/manage/${id}?tab=roster`)
  await mgr.getByRole('button', { name: '发送通知' }).click()
  const dlg = dialog(mgr, '发送通知')
  await dlg.getByPlaceholder('如：明日签到时间提醒').fill('活动须知')
  await dlg.getByPlaceholder('请输入通知正文').fill('安排详见 https://v.ruc.edu.cn/e2e/plan')
  await dlg.getByRole('button', { name: '添加链接' }).click()
  await dlg.getByPlaceholder('名称（选填）').fill('健康问卷')
  await dlg.getByPlaceholder('https://...').fill('javascript:alert(1)')
  await expect(dlg).toContainText('第 1 个链接的网址需以 http:// 或 https:// 开头')
  await dlg.getByPlaceholder('https://...').fill('wj.ruc.edu.cn/e2e')
  await expect(dlg).not.toContainText('需以 http:// 或 https:// 开头')
  await dlg.getByRole('button', { name: '发送' }).click()
  await toast(mgr, '已发送给 1 人')

  // 志愿者：正文网址可点，链接按钮新窗口打开，复制不跳页
  const page = await asUser(stu.student_id)
  await page.context().grantPermissions(['clipboard-read', 'clipboard-write'], { origin: BASE })
  await page.goto('/messages')
  const card = page.locator('.msg').filter({ hasText: '活动须知' }).first()
  await expect(card.locator('.content a')).toHaveAttribute('href', 'https://v.ruc.edu.cn/e2e/plan')
  const open = card.locator('.links a.open')
  await expect(open).toContainText('健康问卷')
  await expect(open).toHaveAttribute('href', 'https://wj.ruc.edu.cn/e2e')
  await expect(open).toHaveAttribute('target', '_blank')
  await card.getByRole('button', { name: '复制链接' }).click()
  await toast(page, '已复制')
  await expect(page).toHaveURL(/\/messages/)
})
