// 岗位弹窗的「其他选项」：新建时收起、改了确认名单标题上写出来、编辑有非默认值的岗位时自动展开；
// 岗位组跟着「需要组长」出现。都用管理员 2025001，在一个新建的草稿活动上做。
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

/** 点「新建」打开新建岗位弹窗；配了智能起草时「新建」是下拉，选「手动创建」。 */
async function openNewPost(page) {
  await page.getByRole('button', { name: /^\s*新建/ }).last().click()
  const manual = page.locator('.el-dropdown-menu__item:visible').filter({ hasText: '手动创建' })
  if (await manual.count()) await manual.click()
  const dlg = page.locator('.el-dialog:visible').filter({ hasText: '新建岗位' }).last()
  await expect(dlg).toBeVisible()
  return dlg
}

test('岗位弹窗：其他选项默认收起、标题写出改动、编辑时自动展开', async ({ asUser }) => {
  const { id } = await api(admin, 'POST', '/api/staff/activities', {
    title: `其他选项测试 ${Date.now()}`, organizer: '校青协测试部',
    intro: '点击测试自动建的活动。', location: '世纪馆',
    contact_group_qr: await uploadQr(admin),
    contacts: [{ name: '测试联系人', phone: 'wx-e2e' }],
    reg_start: localTime(-60), reg_end: localTime(2 * 24 * 60),
  }, 'admin')
  // 已有岗位：确认名单 24 小时、填了培训内容，编辑时应自动展开
  await api(admin, 'POST', `/api/staff/activities/${id}/posts`, {
    name: '现场引导', location: '', quota: 5, service_task: '引导入场',
    lock_hours: 24, training_note: '提前半小时到场培训',
    periods: [{ start_time: localTime(3 * 24 * 60), end_time: localTime(3 * 24 * 60 + 180) }],
  }, 'admin')

  const page = await asUser(ADMIN_ID, 'admin')
  await page.goto(`/manage/${id}?tab=tree`)

  // 新建：收起，标题是默认那一句
  let dlg = await openNewPost(page)
  let head = dlg.locator('[data-test=more-head]:visible')
  await expect(head).toContainText('其他选项（确认名单、岗位群、报酬方式、培训内容等）')
  await expect(head).toContainText('展开')
  await expect(dlg.locator('.fi-lock')).toBeHidden()

  // 岗位组跟着「需要组长」出现
  const groupLabel = dlg.locator('.el-form-item__label').filter({ hasText: /^岗位组$/ })
  await expect(groupLabel).toHaveCount(0)
  await dlg.getByText('本组需要', { exact: true }).click()
  await expect(groupLabel).toBeVisible()

  // 展开、改确认名单，标题出现「已修改」
  await head.click()
  await expect(head).toContainText('收起')
  const lock = dlg.locator('.fi-lock input')
  await expect(lock).toBeVisible()
  await lock.fill('24')
  await lock.press('Tab')
  await expect(head).toContainText('其他选项 · 已修改：确认名单（开场前 24 小时）')
  // 收起后「已修改」照样留在标题上
  await head.click()
  await expect(head).toContainText('展开')
  await expect(head).toContainText('已修改：确认名单（开场前 24 小时）')

  // 编辑已有岗位：里面有非默认值，自动展开
  await page.reload()
  await page.locator('.el-table__row:visible').filter({ hasText: '现场引导' }).first()
    .getByRole('button', { name: '编辑' }).click()
  dlg = page.locator('.el-dialog:visible').filter({ hasText: '编辑岗位' }).last()
  await expect(dlg).toBeVisible()
  head = dlg.locator('[data-test=more-head]:visible')
  await expect(head).toContainText('已修改：确认名单（开场前 24 小时）、有培训内容')
  await expect(head).toContainText('收起')
  await expect(dlg.locator('.fi-lock input')).toBeVisible()
  await expect(dlg.locator('.fi-lock input')).toHaveValue('24')
})
