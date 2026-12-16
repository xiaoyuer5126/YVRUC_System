// 志愿者管理：按姓名、学号查找；手机上名单页各块默认收起，点标题展开。
import { test, expect, login, ADMIN_ID, activityId, roster } from '../lib.js'

const SPORT = '校运动会开幕式志愿服务'

let admin, actId, people
test.beforeAll(async () => {
  admin = await login(ADMIN_ID)
  actId = await activityId(admin, SPORT)
  people = (await roster(admin, actId)).enrolled
  expect(people.length, '演示数据里运动会报名的人不够两个').toBeGreaterThanOrEqual(2)
})

test('按姓名或学号查找志愿者', async ({ asUser }) => {
  const [one, other] = people
  const page = await asUser(ADMIN_ID, 'admin')
  await page.goto(`/manage/${actId}?tab=roster`)
  const search = page.getByPlaceholder('按姓名或学号查找')
  const rows = page.locator('.el-table__body tr:visible')
  await search.fill(one.user.student_id)
  await expect(rows.filter({ hasText: one.user.student_id }).first()).toBeVisible()
  await expect(rows.filter({ hasText: other.user.student_id })).toHaveCount(0)
  await search.fill(other.user.name)
  await expect(rows.filter({ hasText: other.user.name }).first()).toBeVisible()
})

test('手机上名单各块默认收起，点标题展开', async ({ asUser }) => {
  const [one] = people
  const page = await asUser(ADMIN_ID, 'admin')
  await page.setViewportSize({ width: 390, height: 844 })
  await page.goto(`/manage/${actId}?tab=roster`)
  const head = page.locator('.fold-title').filter({ hasText: '已报名名单' })
  await expect(head).toHaveAttribute('aria-expanded', 'false')
  const seen = page.locator(`text=${one.user.student_id} >> visible=true`)
  await expect(seen).toHaveCount(0)
  await head.click()
  await expect(head).toHaveAttribute('aria-expanded', 'true')
  await expect(seen.first()).toBeVisible()
  for (const name of ['人员变动', '候补队列', '退选记录']) {
    const h = page.locator('.fold-title').filter({ hasText: name })
    if (await h.count()) await expect(h).toHaveAttribute('aria-expanded', 'false')
  }
})
