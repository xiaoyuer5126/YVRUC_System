// 活动资料库勾岗位：同名岗位按岗位名收成一组，下面每班一行写时段；勾组名一次勾整组。
// 存好之后资料行上的可见范围写的是「岗位名（时段）」，分得清是哪几班。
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

test('资料库勾岗位：同名岗位按时段分开', async ({ asUser }) => {
  const stamp = Date.now()
  const start = 50 * 24 * 60 + (stamp % 7000)
  const { id } = await api(admin, 'POST', '/api/staff/activities', {
    title: `资料库岗位时段 ${stamp}`, organizer: '校青协测试部', intro: '点击测试自动建的活动。',
    location: '世纪馆', contact_group_qr: await uploadQr(admin),
    contacts: [{ name: '测试联系人', phone: 'wx-e2e' }],
    reg_start: localTime(-60), reg_end: localTime(5 * 24 * 60),
  }, 'admin')
  const mk = (name, from) => api(admin, 'POST', `/api/staff/activities/${id}/posts`, {
    name, location: '', quota: 5, service_task: '引导',
    periods: [{ start_time: localTime(from), end_time: localTime(from + 60) }],
  }, 'admin')
  await mk('物品组', start)
  await mk('物品组', start + 120)
  await mk('摄影宣传', start + 240)
  await api(admin, 'POST', `/api/staff/activities/${id}/submit`,
    { department_id: 'council', publish_mode: 'auto' }, 'admin')
  await api(admin, 'POST', `/api/staff/activities/${id}/decide`, { approve: true }, 'admin')

  const view = await api(admin, 'GET', `/api/staff/activities/${id}/library`, undefined, 'admin')
  const twins = view.posts.filter(p => p.name === '物品组')
  expect(twins).toHaveLength(2)
  expect(twins[0].time_text).not.toEqual(twins[1].time_text)

  const mgr = await asUser(ADMIN_ID, 'admin')
  await mgr.goto(`/manage/${id}?tab=library`)
  await mgr.getByRole('button', { name: '添加链接' }).click()
  const dlg = mgr.locator('.el-dialog:visible').filter({ hasText: '添加链接' }).last()
  await dlg.getByPlaceholder('如：岗前培训视频').fill('物品组须知')
  await dlg.getByPlaceholder('https://...').fill('https://v.ruc.edu.cn/e2e')
  await dlg.getByText('指定岗位', { exact: true }).click()
  // 同名的两班收在一组下，各写各的时段；单独的岗位一行写完
  await expect(dlg).toContainText('2 个时段')
  for (const p of twins) await expect(dlg).toContainText(p.time_text)
  await expect(dlg).toContainText(view.posts.find(p => p.name === '摄影宣传').time_text)
  await dlg.locator('.el-checkbox').filter({ hasText: '2 个时段' }).click()
  await dlg.getByRole('button', { name: '确定' }).click()
  await toast(mgr, '已保存')

  const row = mgr.locator('.el-table__row').filter({ hasText: '物品组须知' })
  await expect(row).toContainText(`物品组（${twins[0].time_text}）`)
  await expect(row).toContainText(`物品组（${twins[1].time_text}）`)
})
