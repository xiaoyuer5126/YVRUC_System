// 学号变更后的账号转接：学生在「完善个人信息」里找得到转接入口，资料对不上提示「信息不符」；
// 管理员在平台设置「账号转接」页签手动转接；旧学号再登录只看得到「请用新学号登录」，点退出回登录页。
// 自助转接的短信验证码要学校消息中心，演示环境发不了，那一段由后端测试覆盖。
import { test, expect, login, api, ADMIN_ID, toast, dialog, field, confirmBox } from '../lib.js'

let admin, pair

test.beforeAll(async () => {
  admin = await login(ADMIN_ID)
  const users = (await api(admin, 'GET', '/api/staff/users?size=100', undefined, 'admin')).items
  // 两个只有学生身份、资料齐全的人；从名单末尾取，跟前面几个文件挑的人错开。
  // 苏昀（2025006）留给协议同意的用例
  const plain = users.filter(u => u.profile_complete && /^20\d{7}$/.test(u.student_id)
    && u.student_id !== '2025006'
    && (u.roles || []).every(r => r === 'student'))
  expect(plain.length, '演示数据里资料齐全的学生不够两个').toBeGreaterThanOrEqual(3)
  pair = { old: plain.at(-1), new: plain.at(-2), other: plain.at(-3) }
})

test('完善个人信息里能打开转接，资料对不上提示信息不符', async ({ asUser }) => {
  const page = await asUser(pair.other.student_id)
  await page.goto('/')
  await page.locator('.who').click()
  await page.getByRole('menuitem', { name: '完善个人信息' }).click()
  const profile = dialog(page, '修改个人信息')
  await profile.getByRole('button', { name: '转接旧账号' }).click()

  const box = dialog(page, '转接旧账号')
  await field(box, '旧学号').fill('1999999999')
  await field(box, '旧账号微信号').fill('nobody')
  await box.getByRole('button', { name: '获取验证码' }).click()
  await toast(page, '信息不符')
  // 没发出验证码，还停在填资料这一步
  await expect(box.getByRole('button', { name: '获取验证码' })).toBeVisible()
})

test('管理员手动转接，旧学号再登录只能退出', async ({ asUser }) => {
  const page = await asUser(ADMIN_ID, 'admin')
  await page.goto('/settings')
  await page.getByRole('tab', { name: '账号转接' }).click()
  const form = page.locator('.tf-form')
  await field(form, '旧学号').fill(pair.old.student_id)
  await field(form, '新学号').fill(pair.new.student_id)
  await page.getByRole('button', { name: '查看' }).click()
  await expect(page.locator('.el-descriptions')).toContainText(pair.old.name)
  await page.getByRole('button', { name: '确认转接' }).click()
  await confirmBox(page, '转接')
  await toast(page, '已转接')

  const old = await asUser(pair.old.student_id, 'student', { consent: false })
  await old.goto('/')
  const box = dialog(old, '该学号已转接')
  await expect(box).toContainText(pair.new.student_id)
  await box.getByRole('button', { name: '退出登录' }).click()
  await expect(old).toHaveURL(/\/login/)
})
