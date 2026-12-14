// 平台公告附件：管理员在平台设置里上传附件；学生从右上角头像菜单「平台公告」随时打开，
// 弹窗里列着附件，点了能下载。结束时删附件、关公告。
import { test, expect, api, ADMIN_ID, login, dialog, PNG } from '../lib.js'

async function aStudent(admin) {
  const users = (await api(admin, 'GET', '/api/staff/users?size=100', undefined, 'admin')).items
  const u = users.find(x => x.profile_complete && /^20\d{7}$/.test(x.student_id)
    && (x.roles || ['student']).includes('student'))
  expect(u, '演示数据里没有资料齐全的学生').toBeTruthy()
  return u.student_id
}

test('公告带附件，头像菜单里随时打开并下载', async ({ asUser }) => {
  const admin = await login(ADMIN_ID)
  await api(admin, 'PUT', '/api/staff/announcement',
    { title: '操作指南上线', body: '使用说明见附件。', enabled: true }, 'admin')
  try {
    const page = await asUser(ADMIN_ID, 'admin')
    await page.goto('/settings?tab=announcement')
    await page.locator('input[type=file]').setInputFiles(
      { name: '平台操作指南.png', mimeType: 'image/png', buffer: PNG })
    await expect(page.getByText('平台操作指南.png')).toBeVisible()

    const stu = await asUser(await aStudent(admin))
    await stu.goto('/square')
    await expect(stu.getByRole('heading', { name: '活动广场' })).toBeVisible()
    // 刚登录可能自动弹一次公告：先关掉，再从菜单打开
    const auto = dialog(stu, '操作指南上线')
    if (await auto.isVisible()) {
      await auto.getByRole('button', { name: '知道了' }).click()
      await expect(auto).toBeHidden()
    }
    await stu.locator('.who').click()
    await stu.getByRole('menuitem', { name: '平台公告' }).click()
    const box = dialog(stu, '操作指南上线')
    await expect(box).toContainText('使用说明见附件')
    const [file] = await Promise.all([
      stu.waitForEvent('download'),
      box.getByText('平台操作指南.png').click(),
    ])
    expect(file.suggestedFilename()).toContain('平台操作指南')
  } finally {
    const d = await api(admin, 'GET', '/api/staff/announcement', undefined, 'admin')
    for (const f of d.files) {
      await api(admin, 'DELETE', `/api/staff/announcement/files/${f.id}`, undefined, 'admin')
    }
    await api(admin, 'PUT', '/api/staff/announcement',
      { title: '', body: '', enabled: false }, 'admin')
  }
})
