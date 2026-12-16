// 学分认定：管理员在管理端给批次加学号（手动、通配预览）、开放；名单里的学生在侧栏看到入口，
// 打开页面看到批次和扫码按钮。扫码会连志愿北京，不在这里点（接口那段由后端测试打桩覆盖）。
import { test, expect, login, api, ADMIN_ID, toast, dialog } from '../lib.js'

let admin, student, batch

test.beforeAll(async () => {
  admin = await login(ADMIN_ID)
  const users = (await api(admin, 'GET', '/api/staff/users?size=100', undefined, 'admin')).items
  const hit = users.find(u => u.profile_complete && /^20\d{7}$/.test(u.student_id)
    && (u.roles || ['student']).includes('student'))
  expect(hit, '演示数据里没有资料齐全的学生').toBeTruthy()
  student = hit
  batch = await api(admin, 'POST', '/api/credit/admin/batches', {
    name: `点击测试学分认定${Date.now()}`, range_start: '2023-09-01', range_end: '2027-07-01',
    deadline: '', rules: { count_on: true, count: 2, hours_on: true, hours: 10,
                           single_on: false, single_hours: 0, single_times: 0 },
  }, 'admin')
})

test('管理员加学号并开放，名单里的学生看得到学分认定页', async ({ asUser }) => {
  const page = await asUser(ADMIN_ID, 'admin')
  await page.goto('/credit-admin')
  await expect(page.getByRole('heading', { name: '学分认定' })).toBeVisible()
  await page.getByRole('cell', { name: batch.name }).click()

  // 通配预览：学号前 8 位加一个 *，至少命中这个学生
  await page.getByRole('button', { name: '批量添加' }).click()
  const pt = dialog(page, '批量添加')
  await pt.locator('input').last().fill(student.student_id.slice(0, -1) + '*')
  await pt.getByRole('button', { name: '预览' }).click()
  await expect(pt.getByText(/匹配到 \d+ 个学号/)).toBeVisible()
  await expect(pt.getByText(student.student_id)).toBeVisible()
  await pt.getByRole('button', { name: '取消' }).click()

  await page.getByRole('button', { name: '手动增删学号' }).click()
  const manual = dialog(page, '手动增删学号')
  await manual.locator('textarea').fill(student.student_id)
  await manual.getByRole('button', { name: '添加' }).click()
  await toast(page, '添加 1 人')
  await expect(page.getByRole('cell', { name: student.student_id })).toBeVisible()

  const row = page.locator('.el-table__row').filter({ hasText: batch.name })
  await row.getByRole('button', { name: '开放' }).click()
  await toast(page, '已开放')

  const me = await asUser(student.student_id)
  await me.goto('/credit')
  await expect(me.getByRole('heading', { name: '学分认定' })).toBeVisible()
  await expect(me.getByText(batch.name)).toBeVisible()
  await expect(me.getByText('活动数目不少于 2 个；总时长不少于 10 小时')).toBeVisible()
  await expect(me.getByRole('button', { name: '扫码登录志愿北京' })).toBeVisible()

  // 收尾：结束批次，免得这个学生在别的用例里也看到入口
  await api(admin, 'POST', `/api/credit/admin/batches/${batch.id}/close`, undefined, 'admin')
})
