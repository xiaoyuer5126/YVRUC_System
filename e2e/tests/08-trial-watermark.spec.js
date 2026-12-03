// 试运行水印：每个页面内容区右上角都有；点圆里的空白处弹平台公告，没开公告时提示一句；
// 水印不拦点击，压在它下面的按钮照常能点。
import { test, expect, api, ADMIN_ID, login, dialog } from '../lib.js'

// 资料齐全的普通学生：资料不全会被「完善个人信息」挡住，老师进不了活动广场
async function aStudent(admin) {
  const users = (await api(admin, 'GET', '/api/staff/users?size=100', undefined, 'admin')).items
  const u = users.find(x => x.profile_complete && /^20\d{7}$/.test(x.student_id)
    && (x.roles || ['student']).includes('student'))
  expect(u, '演示数据里没有资料齐全的学生').toBeTruthy()
  return u.student_id
}

// 内容区右上角往里一点：落在水印的圆里，又在页面留白上（活动广场页最宽 1200，
// 1440 宽的窗口里右边有留白；再往右是内容区的滚动条，避开）
async function cornerPoint(page) {
  const box = await page.locator('.app-body').boundingBox()
  return { x: box.x + box.width - 20, y: box.y + 24 }
}

test('点水印空白处弹平台公告，没开公告时提示暂无', async ({ asUser }) => {
  const admin = await login(ADMIN_ID)
  const page = await asUser(await aStudent(admin))
  await page.goto('/square')
  await expect(page.getByRole('heading', { name: '活动广场' })).toBeVisible()
  await expect(page.locator('.app-body .trial-wm')).toBeVisible()

  // 演示数据里没开公告
  const p = await cornerPoint(page)
  await page.mouse.click(p.x, p.y)
  await expect(page.locator('.el-message').filter({ hasText: '暂无平台公告' })).toBeVisible()

  await api(admin, 'PUT', '/api/staff/announcement',
    { title: '试运行说明', body: '平台试运行中，问题请点右上角反馈。', enabled: true })
  try {
    await page.mouse.click(p.x, p.y)
    const box = dialog(page, '试运行说明')
    await expect(box).toBeVisible()
    await expect(box).toContainText('平台试运行中')
    await box.getByRole('button', { name: '知道了' }).click()
    await expect(box).toBeHidden()

    // 点页面里的按钮不弹公告：按钮自己的事照常发生
    await page.getByRole('button', { name: '上新提醒' }).click()
    await expect(page.locator('.el-dialog:visible').filter({ hasText: '试运行说明' })).toHaveCount(0)
  } finally {
    await api(admin, 'PUT', '/api/staff/announcement', { title: '', body: '', enabled: false })
  }
})

test('手机宽度下水印缩小，仍在内容区右上角', async ({ asUser }) => {
  const page = await asUser(await aStudent(await login(ADMIN_ID)))
  await page.setViewportSize({ width: 390, height: 844 })
  await page.goto('/square')
  const wm = await page.locator('.app-body .trial-wm').boundingBox()
  const body = await page.locator('.app-body').boundingBox()
  expect(Math.round(wm.width)).toBe(72)
  expect(Math.round(wm.x + wm.width)).toBe(Math.round(body.x + body.width))
  expect(Math.round(wm.y)).toBe(Math.round(body.y))
})
