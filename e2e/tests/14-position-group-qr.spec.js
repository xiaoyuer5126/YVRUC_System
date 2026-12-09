// 岗位群二维码：管理者在岗位弹窗的「其他选项」里传码；岗位上报上名的人在「我的报名」点「岗位群」看码。
import { request as pwRequest } from '@playwright/test'
import { test, expect, login, api, ADMIN_ID, BASE, activityId, roster, toast,
         localTime, PNG } from '../lib.js'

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

test('管理者：岗位弹窗里传岗位群码，保存后存上', async ({ asUser }) => {
  const { id } = await api(admin, 'POST', '/api/staff/activities', {
    title: `岗位群测试 ${Date.now()}`, organizer: '校青协测试部',
    intro: '点击测试自动建的活动。', location: '世纪馆',
    contact_group_qr: await uploadQr(admin),
    contacts: [{ name: '测试联系人', phone: 'wx-e2e' }],
    reg_start: localTime(-60), reg_end: localTime(2 * 24 * 60),
  }, 'admin')
  const post = await api(admin, 'POST', `/api/staff/activities/${id}/posts`, {
    name: '东门引导', location: '', quota: 5, service_task: '引导入场',
    periods: [{ start_time: localTime(3 * 24 * 60), end_time: localTime(3 * 24 * 60 + 180) }],
  }, 'admin')

  const page = await asUser(ADMIN_ID, 'admin')
  await page.goto(`/manage/${id}?tab=tree`)
  await page.locator('.el-table__row:visible').filter({ hasText: '东门引导' }).first()
    .getByRole('button', { name: '编辑' }).click()
  const dlg = page.locator('.el-dialog:visible').filter({ hasText: '编辑岗位' }).last()
  await expect(dlg).toBeVisible()
  const head = dlg.locator('[data-test=more-head]:visible')
  await expect(head).toContainText('岗位群')
  await head.click()
  const item = dlg.locator('.fi-group-qr')
  await expect(item).toContainText('设置后，该岗位的志愿者除了活动联络群，还会看到岗位群二维码。')
  await item.locator('input[type=file]')
    .setInputFiles({ name: 'qr.png', mimeType: 'image/png', buffer: PNG })
  await toast(page, '二维码已上传')
  await expect(item.locator('.qr-preview img')).toBeVisible()
  await expect(head).toContainText('已修改：岗位群')
  await dlg.getByRole('button', { name: '保存', exact: true }).click()
  await toast(page, '已保存')
  await expect(dlg).toBeHidden()

  const d = await api(admin, 'GET', `/api/activities/${id}`, undefined, 'admin')
  const pos = d.shifts.flatMap(s => s.positions).find(p => p.id === post.id)
  expect(pos.group_qr).toBeTruthy()
})

test('志愿者：「我的报名」里点「岗位群」看到本岗位的群码', async ({ asUser }) => {
  const actId = await activityId(admin, '校运动会开幕式志愿服务')
  const list = await roster(admin, actId)
  const users = (await api(admin, 'GET', '/api/staff/users?size=100', undefined, 'admin')).items
  const complete = new Set(users.filter(u => u.profile_complete).map(u => u.student_id))
  // 别的用例会退选、签到的几个岗位不用，免得互相影响
  const busy = ['终点服务', '秩序维护', '器材协助', '颁奖礼仪']
  const who = list.enrolled.find(r => r.position_id && !busy.includes(r.position_name)
    && complete.has(r.user.student_id))
  expect(who, '演示数据里运动会没有合适的已报名志愿者').toBeTruthy()
  const qr = await uploadQr(admin)
  await api(admin, 'PUT', `/api/staff/positions/${who.position_id}/group-qr`,
    { group_qr: qr }, 'admin')
  try {
    const page = await asUser(who.user.student_id)
    await page.goto('/my')
    await page.locator('button:visible', { hasText: /^\s*岗位群\s*$/ }).first().click()
    const dlg = page.locator('.el-dialog:visible').filter({ hasText: '志愿者联络群' }).last()
    await expect(dlg).toBeVisible()
    const part = dlg.locator('[data-test=pos-group-qr]')
    await expect(part).toContainText('岗位群：')
    await expect(part).toContainText(who.position_name)
    await expect(part.locator('img')).toBeVisible()
    await dlg.getByRole('button', { name: '知道了' }).click()
  } finally {
    await api(admin, 'PUT', `/api/staff/positions/${who.position_id}/group-qr`,
      { group_qr: '' }, 'admin')
  }
})
