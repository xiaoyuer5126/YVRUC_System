// 点下拉框、标签框右边的小叉清空：Element 清空后给的值是 undefined，
// 页面拿它当字符串或数组用就会报错，表现为点了叉没反应。
import { test, expect, api, ADMIN_ID, login, dialog, choose } from '../lib.js'

test('通知记录页清空「类型」后照常重新查询', async ({ asUser }) => {
  const page = await asUser(ADMIN_ID, 'admin')
  await page.goto('/notifications-log')
  // 「类型」是工具栏里第一个下拉框；不按文字找，选上之后框里就不再是「类型」了
  const kind = page.locator('.toolbar .el-select:visible').first()
  await expect(kind).toContainText('类型')

  await choose(page, kind, '')
  await expect(kind).not.toContainText('类型')

  const reloaded = page.waitForRequest(r => r.url().includes('/api/staff/notifications?')
    && !new URL(r.url()).searchParams.has('template'))
  await kind.hover()
  await kind.locator('.el-select__clear').click()
  await reloaded
  await expect(kind).toContainText('类型')
})

// 资料齐全的普通学生：资料不全会被「完善个人信息」挡住
async function aStudent(admin) {
  const users = (await api(admin, 'GET', '/api/staff/users?size=100', undefined, 'admin')).items
  const u = users.find(x => x.profile_complete && /^20\d{7}$/.test(x.student_id)
    && (x.roles || ['student']).includes('student'))
  expect(u, '演示数据里没有资料齐全的学生').toBeTruthy()
  return u.student_id
}

test('上新提醒清空关键词不报错', async ({ asUser }) => {
  const page = await asUser(await aStudent(await login(ADMIN_ID)))
  await page.goto('/square')
  await page.getByRole('button', { name: '上新提醒' }).click()
  const box = dialog(page, '活动上新提醒')
  await expect(box).toBeVisible()

  const tags = box.locator('.el-input-tag')
  const before = await tags.locator('.el-tag').count()
  await tags.locator('input').fill('清空测试')
  await tags.locator('input').press('Enter')
  await expect(tags.locator('.el-tag')).toHaveCount(before + 1)

  await tags.hover()
  await tags.locator('.el-input-tag__clear').click()
  await expect(tags.locator('.el-tag')).toHaveCount(0)
  await expect(box).toBeVisible()
})
