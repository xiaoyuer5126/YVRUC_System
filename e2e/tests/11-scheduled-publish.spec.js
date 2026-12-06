// 定时发布：提交审批时选「定时发布」→ 审批中提示几点发布 → 审批通过后取消定时、
// 重新定时、最后点「立即发布」。都用管理员 2025001。
import { request as pwRequest } from '@playwright/test'
import { test, expect, login, api, ADMIN_ID, BASE, toast, confirmBox, pickTime,
         choose, localTime, PNG } from '../lib.js'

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

test('定时发布：提审时定时、审批通过后取消与重新定时、立即发布', async ({ asUser }) => {
  const title = `定时发布测试 ${Date.now()}`
  // 草稿和岗位不是这条流程要测的，直接调接口建；报名两天后才开始，留出定时的余地
  const { id } = await api(admin, 'POST', '/api/staff/activities', {
    title, organizer: '校青协测试部', intro: '点击测试自动建的活动。', location: '世纪馆',
    contact_group_qr: await uploadQr(admin),
    contacts: [{ name: '测试联系人', phone: 'wx-e2e' }],
    reg_start: localTime(2 * 24 * 60), reg_end: localTime(4 * 24 * 60),
  }, 'admin')
  await api(admin, 'POST', `/api/staff/activities/${id}/posts`, {
    name: '现场引导', location: '', quota: 5, service_task: '引导入场',
    periods: [{ start_time: localTime(5 * 24 * 60), end_time: localTime(5 * 24 * 60 + 180) }],
  }, 'admin')

  const page = await asUser(ADMIN_ID, 'admin')
  await page.goto(`/manage/${id}`)
  await page.getByRole('button', { name: '提交审批' }).click()
  const dlg = page.locator('.el-dialog:visible').filter({ hasText: '提交校青协审批' })
  await expect(dlg).toBeVisible()
  await choose(page, dlg.locator('.el-form-item').filter({ hasText: '审批部门' }).locator('.el-select'), '会长团')
  const mode = dlg.locator('.el-form-item').filter({ hasText: '发布方式' })
  await expect(mode.getByText('通过后立即发布')).toBeVisible()
  await expect(mode.getByText('通过后手动发布')).toBeVisible()
  await mode.getByText('定时发布', { exact: true }).click()
  await pickTime(dlg, '选择发布时间', localTime(24 * 60))
  await dlg.getByRole('button', { name: '提交', exact: true }).click()
  await toast(page, '已提交')
  await expect(page.getByText(/审批通过后，活动将于 \d\d-\d\d（周.）\d\d:\d\d 公开发布。/)).toBeVisible()

  await api(admin, 'POST', `/api/staff/activities/${id}/decide`, { approve: true }, 'admin')
  await page.reload()
  await expect(page.getByText(/审批已通过，将于 .* 自动发布/)).toBeVisible()
  let d = await api(admin, 'GET', `/api/staff/activities?q=${encodeURIComponent(title)}&size=5`, undefined, 'admin')
  expect(d.items.find(a => a.id === id)?.publish_at).toBeTruthy()

  // 取消定时
  await page.getByRole('button', { name: '取消定时' }).click()
  await expect(page.locator('.el-message-box:visible')
    .getByText('取消后活动不会自动发布，需要手动点击「立即发布」。确定取消吗？')).toBeVisible()
  await confirmBox(page, '取消定时')
  await expect(page.getByText('审批已通过，可以发布了')).toBeVisible()

  // 重新定时
  await page.getByRole('button', { name: '定时发布' }).click()
  const sdlg = page.locator('.el-dialog:visible').filter({ hasText: '发布时间' })
  await expect(sdlg).toBeVisible()
  await pickTime(sdlg, '选择发布时间', localTime(36 * 60))
  await sdlg.getByRole('button', { name: '确定' }).click()
  await toast(page, '自动发布')
  await expect(page.getByRole('button', { name: '修改发布时间' })).toBeVisible()

  // 列表上的标签
  await page.goto('/manage')
  await expect(page.getByText(/待发布 · \d\d-\d\d \d\d:\d\d/).first()).toBeVisible()

  // 提前点「立即发布」
  await page.goto(`/manage/${id}`)
  await page.getByRole('button', { name: '立即发布' }).click()
  await page.locator('.el-popconfirm:visible .el-button--primary').click()
  await toast(page, '已发布')
  d = await api(admin, 'GET', `/api/staff/activities?q=${encodeURIComponent(title)}&size=5`, undefined, 'admin')
  expect(d.items.find(a => a.id === id)?.status).toBe('published')
})
