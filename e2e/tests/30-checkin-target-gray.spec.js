// 生成签到码：已经有开着的码的签到对象排到下拉最后、灰着，标「已有开启的签到码」；
// 多时段的岗位按天灰，所有天都开着才整个挪到最后。用自己现建的活动，不碰演示数据。
import { request as pwRequest } from '@playwright/test'
import { test, expect, login, api, ADMIN_ID, BASE, toast, confirmBox, localTime,
         PNG } from '../lib.js'

let admin, actId, posts, names, days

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
  // 甲最早；乙一段；丙两天各一段
  names = { a: `开码甲岗${n}`, b: `开码乙岗${n}`, c: `开码丙岗${n}` }
  const { id } = await api(admin, 'POST', '/api/staff/activities', {
    title: `签到对象置灰测试 ${n}`, organizer: '校青协测试部', intro: '点击测试自动建的活动。',
    location: '世纪馆', contact_group_qr: await uploadQr(admin),
    contacts: [{ name: '测试联系人', phone: 'wx-e2e' }],
    reg_start: localTime(-60), reg_end: localTime(5 * 24 * 60),
  }, 'admin')
  actId = id
  const day = 6 * 24 * 60
  const post = (name, periods) => api(admin, 'POST', `/api/staff/activities/${id}/posts`, {
    name, location: '东门', quota: 5, service_task: '引导入场',
    periods: periods.map(([s, e]) => ({ start_time: localTime(s), end_time: localTime(e) })),
  }, 'admin')
  posts = {
    a: await post(names.a, [[day, day + 120]]),
    b: await post(names.b, [[day + 180, day + 300]]),
    c: await post(names.c, [[day + 360, day + 480], [day + 24 * 60 + 360, day + 24 * 60 + 480]]),
  }
  days = [localTime(day + 360).slice(0, 10), localTime(day + 24 * 60 + 360).slice(0, 10)]
  await api(admin, 'POST', `/api/staff/activities/${id}/submit`,
    { department_id: 'council', publish_mode: 'auto' }, 'admin')
  await api(admin, 'POST', `/api/staff/activities/${id}/decide`, { approve: true }, 'admin')
  // 甲整个开着码，丙只开第一天
  const gen = body => api(admin, 'POST', `/api/staff/activities/${id}/checkin-tasks`, body, 'admin')
  await gen({ position_ids: [posts.a.id] })
  await gen({ position_ids: [posts.c.id], date: days[0] })
})

/** 签到对象下拉里一项（按岗位名找） */
const item = (page, name) => page.locator('.el-select-dropdown:visible .el-select-dropdown__item')
  .filter({ hasText: name }).first()

test('已开码的对象排到最后灰着；多时段的按天灰，生成后整个挪到最后', async ({ asUser }) => {
  const page = await asUser(ADMIN_ID, 'admin')
  await page.goto(`/manage/${actId}?tab=checkin`)
  await page.getByRole('button', { name: '生成签到码' }).first().click()
  const dlg = page.locator('.el-dialog:visible').filter({ hasText: '签到对象' })
  await expect(dlg).toBeVisible()

  // 大屏默认看最早的甲，可甲已开着码：不预选
  const target = dlg.locator('.el-form-item').filter({ hasText: '签到对象' }).locator('.el-select')
  await expect(target).not.toContainText(names.a)
  await target.click()
  const groups = page.locator('.el-select-dropdown:visible .el-select-group__title')
  await expect(groups.last()).toContainText('已有开启的签到码')
  await expect(item(page, names.a)).toHaveClass(/is-disabled/)
  await expect(item(page, names.a)).toContainText('已有开启的签到码')
  await expect(item(page, names.b)).not.toHaveClass(/is-disabled/)
  await expect(item(page, names.c)).not.toHaveClass(/is-disabled/)
  // 没开码的在前，仍按时间：乙在丙前，甲在最后
  const texts = await page.locator('.el-select-dropdown:visible .el-select-dropdown__item')
    .allTextContents()
  const at = s => texts.findIndex(t => t.includes(s))
  expect(at(names.b)).toBeLessThan(at(names.c))
  expect(at(names.c)).toBeLessThan(at(names.a))

  // 选丙：第一天开着码，日期默认跳到第二天，第一天灰着
  await item(page, names.c).click()
  // 签到对象是多选，点完下拉不收起：点一下弹窗标题收起它，再去点日期
  await dlg.locator('.el-dialog__title').click()
  const date = dlg.locator('.el-form-item').filter({ hasText: '签到日期' }).locator('.el-select')
  await expect(date).toContainText(days[1])
  await date.click()
  await expect(item(page, days[0])).toHaveClass(/is-disabled/)
  await expect(item(page, days[1])).not.toHaveClass(/is-disabled/)
  await item(page, days[1]).click()

  await dlg.getByRole('button', { name: '生成', exact: true }).click()
  const box = page.locator('.el-message-box:visible')
  if (await box.waitFor({ state: 'visible', timeout: 1500 }).then(() => true, () => false)) {
    await confirmBox(page, '确定')
  }
  await toast(page, '已生成签到码')

  // 丙两天都开着了：再打开，丙也挪到最后灰着
  await page.getByRole('button', { name: '生成签到码' }).first().click()
  await expect(dlg).toBeVisible()
  await target.click()
  await expect(item(page, names.c)).toHaveClass(/is-disabled/)
  await expect(item(page, names.b)).not.toHaveClass(/is-disabled/)
})
