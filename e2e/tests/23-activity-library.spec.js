// 活动资料库：没报名时入口置灰；正式报名后打开弹窗能看到公开的资料、能上传自己的文件
// （默认只有管理者和自己看得到）；管理端「活动资料」页签看得到上传人，能把它公开。
import { request as pwRequest } from '@playwright/test'
import { test, expect, login, api, ADMIN_ID, BASE, toast, localTime, PNG } from '../lib.js'

let admin
test.beforeAll(async () => { admin = await login(ADMIN_ID) })

async function postFile(who, path, name, buffer, fields = {}) {
  const ctx = await pwRequest.newContext({ baseURL: BASE })
  const r = await ctx.post(path, {
    headers: { 'X-YVRUC': '1', Cookie: `yvruc_session=${who.token}`, 'X-Identity': 'admin' },
    multipart: { ...fields, files: { name, mimeType: 'application/octet-stream', buffer } },
  })
  const body = await r.json()
  await ctx.dispose()
  if (!r.ok()) throw new Error(`上传 ${name} 失败：${r.status()} ${JSON.stringify(body)}`)
  return body
}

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

test('活动资料：报名前置灰，报名后能看能传，管理端能公开', async ({ asUser }) => {
  const stamp = Date.now()
  const start = 45 * 24 * 60 + (stamp % 7000)
  const { id } = await api(admin, 'POST', '/api/staff/activities', {
    title: `资料库测试 ${stamp}`, organizer: '校青协测试部', intro: '点击测试自动建的活动。',
    location: '世纪馆', contact_group_qr: await uploadQr(admin),
    contacts: [{ name: '测试联系人', phone: 'wx-e2e' }],
    reg_start: localTime(-60), reg_end: localTime(5 * 24 * 60),
  }, 'admin')
  const post = await api(admin, 'POST', `/api/staff/activities/${id}/posts`, {
    name: '摄影宣传', location: '', quota: 5, service_task: '拍照',
    // 排在别的用例都不用的日子：同一个演示学生在别的用例里报过岗位，时段撞了报不上
    periods: [{ start_time: localTime(start), end_time: localTime(start + 60) }],
  }, 'admin')
  await api(admin, 'POST', `/api/staff/activities/${id}/submit`,
    { department_id: 'council', publish_mode: 'auto' }, 'admin')
  await api(admin, 'POST', `/api/staff/activities/${id}/decide`, { approve: true }, 'admin')

  // 管理者传一份全体可见的手册，打开志愿者上传
  await postFile(admin, `/api/staff/activities/${id}/library/files`, '志愿者手册.pdf',
                 Buffer.from('%PDF-1.4 e2e'), { visibility: 'all', notify: 'false' })
  await api(admin, 'PUT', `/api/staff/activities/${id}/library/settings`,
            { on: true, range: 'all', posts: [] }, 'admin')

  const users = (await api(admin, 'GET', '/api/staff/users?size=100', undefined, 'admin')).items
  const stu = users.filter(u => u.profile_complete && /^20\d{7}$/.test(u.student_id)
    && (u.roles || ['student']).includes('student')).at(-2)
  expect(stu, '演示数据里没有资料完整的学生').toBeTruthy()
  const me = await login(stu.student_id)

  // 没报名：入口置灰，点了不开
  const page = await asUser(stu.student_id)
  await page.goto(`/activity/${id}`)
  const entry = page.locator('[data-test=library-entry]')
  await expect(entry).toContainText('报名成功后可查看')
  await entry.click()
  await expect(page.locator('.el-dialog:visible').filter({ hasText: '活动资料' })).toHaveCount(0)

  // 正式报名后能打开，看得到手册
  const detail = await api(me, 'GET', `/api/activities/${id}`)
  const g = detail.shifts.find(s => s.positions.some(p => p.id === post.id))
  await api(me, 'POST', `/api/activities/${id}/shifts/${g.id}/enroll`, { position_id: post.id })
  await page.reload()
  await expect(entry).toContainText('培训材料、活动照片等')
  await entry.click()
  const dlg = page.locator('.el-dialog:visible').filter({ hasText: '活动资料' }).last()
  await expect(dlg).toBeVisible()
  await expect(dlg).toContainText('志愿者手册.pdf')
  await expect(dlg).toContainText('我上传的 0/10')

  // 传一张照片：默认只有管理者和自己看得到
  await dlg.getByRole('button', { name: '上传', exact: true }).click()
  const up = page.locator('.el-dialog:visible').filter({ hasText: '上传文件' }).last()
  await expect(up).toContainText('可一次选择多个文件')
  await up.locator('input[type=file]').setInputFiles({ name: '现场照片.png', mimeType: 'image/png', buffer: PNG })
  await up.getByRole('button', { name: '开始上传' }).click()
  await toast(page, '已上传 1 个文件')
  await expect(dlg).toContainText('我上传的 1/10')
  await dlg.getByText('志愿者上传', { exact: true }).first().click()
  const mine = dlg.locator('.el-table__row').filter({ hasText: '现场照片.png' })
  await expect(mine).toContainText('仅管理者和我')

  // 管理端「活动资料」页签：看得到上传人和学号，改成全体可见
  const mgr = await asUser(ADMIN_ID, 'admin')
  await mgr.goto(`/manage/${id}?tab=library`)
  await expect(mgr.getByText('志愿者上传已开启：全体正式志愿者。')).toBeVisible()
  await mgr.locator('.el-table__row').filter({ hasText: '志愿者上传' }).first()
    .getByText('志愿者上传', { exact: true }).click()
  const row = mgr.locator('.el-table__row').filter({ hasText: '现场照片.png' })
  await expect(row).toContainText('仅管理者和上传人')
  await expect(row).toContainText(stu.student_id)
  await row.getByRole('button', { name: '修改可见范围' }).click()
  const vis = mgr.locator('.el-dialog:visible').filter({ hasText: '修改可见范围' }).last()
  await vis.getByText('全体正式志愿者', { exact: true }).click()
  await vis.getByRole('button', { name: '确定' }).click()
  await toast(mgr, '已修改可见范围')
  await expect(row).toContainText('全体正式志愿者')
})
