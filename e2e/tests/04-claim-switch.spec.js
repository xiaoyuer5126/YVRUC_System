// 校外时长补登的受理开关：管理员在「平台设置」页关掉，学生「我的志愿时长」页看不到
// 登记按钮；再打开，按钮回来。结束时无论成败都把开关恢复开启，免得影响后面的用例。
import { test, expect, login, api, ADMIN_ID, toast } from '../lib.js'

let admin, student

test.beforeAll(async () => {
  admin = await login(ADMIN_ID)
  const users = (await api(admin, 'GET', '/api/staff/users?size=100', undefined, 'admin')).items
  // 资料不全的人一进页面就被「完善个人信息」挡住
  const hit = users.find(u => u.profile_complete && /^20\d{7}$/.test(u.student_id)
    && (u.roles || ['student']).includes('student'))
  expect(hit, '演示数据里没有资料齐全的学生').toBeTruthy()
  student = await login(hit.student_id)
})

test.afterAll(async () => {
  await api(admin, 'PUT', '/api/staff/settings', { values: { CLAIM_ENABLED: 1 } }, 'admin')
})

/** 在平台设置页把开关拨到 on，保存。 */
async function flip(page, on) {
  await page.goto('/settings')
  await page.getByRole('tab', { name: '其他' }).click()
  const item = page.locator('.el-form-item').filter({ hasText: '受理校外时长补登' })
  const sw = item.locator('.el-switch')
  await expect(sw).toBeVisible()
  // 拨之前应当是另一头
  if (on) await expect(sw).not.toHaveClass(/is-checked/)
  else await expect(sw).toHaveClass(/is-checked/)
  await sw.click()
  await page.getByRole('button', { name: /^保存/ }).click()
  await toast(page, '已保存')
  // 后端几个进程至多 1 秒换成新值：等接口也这么说了再去看学生页
  await expect.poll(async () => (await api(student, 'GET', '/api/me/hours-claims')).enabled)
    .toBe(on)
}

/** 打开学生的「我的志愿时长」页，等补登那一节的数据拿到。 */
async function openHours(page) {
  const loaded = page.waitForResponse(r => r.url().includes('/api/me/hours-claims') && r.ok())
  await page.goto('/hours')
  await loaded
  await expect(page.getByRole('heading', { name: '我的志愿时长' })).toBeVisible()
}

test('关闭受理后学生看不到登记按钮，再打开按钮回来', async ({ asUser }) => {
  const adminPage = await asUser(ADMIN_ID, 'admin')
  const me = await asUser(student.user.student_id)

  const button = me.getByRole('button', { name: '登记校外活动' })
  // 后端 4 个进程各自缓存设置、至多 1 秒才换成新值：flip 里等到的那个进程换了，
  // 学生页的请求可能落到还没换的另一个进程上。所以打不开预期的样子就重开一次页面
  await flip(adminPage, false)
  await expect(async () => {
    await openHours(me)
    await expect(button).toHaveCount(0, { timeout: 1000 })
  }).toPass({ timeout: 10_000 })

  await flip(adminPage, true)
  await expect(async () => {
    await openHours(me)
    await expect(button).toBeVisible({ timeout: 1000 })
  }).toPass({ timeout: 10_000 })
})
