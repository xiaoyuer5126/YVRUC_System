// 签到管理的到场名单：按状态、姓名学号手机号筛选（在后端筛）；补签输入框输名字弹出候选，选中后填上这个人。
import { test, expect, login, ADMIN_ID, activityId } from '../lib.js'

const SPORT = '校运动会开幕式志愿服务'

let admin, actId
test.beforeAll(async () => {
  admin = await login(ADMIN_ID)
  actId = await activityId(admin, SPORT)
})

test('到场名单可筛选，补签输入姓名弹出候选', async ({ asUser }) => {
  const page = await asUser(ADMIN_ID, 'admin')
  const errors = []
  page.on('pageerror', e => errors.push(e.message))
  await page.goto(`/manage/${actId}?tab=checkin`)
  // 到场名单那张卡片：页面上面还有一张签到码的表，不能混进来
  const list = page.locator('.el-card').filter({ has: page.getByPlaceholder('输入姓名、学号或手机号') })
  const search = list.getByPlaceholder('查找姓名、学号、手机号')
  await expect(search).toBeVisible()
  // 名单第一行的姓名：演示数据里第一个岗位（东门引导）有人报名
  const nameCell = list.locator('.el-table__body tr:visible td:nth-child(4) .cell')
  await expect(nameCell.first()).toBeVisible()
  const name = (await nameCell.first().innerText()).replace('组长', '').trim()
  expect(name, '到场名单为空').toBeTruthy()

  await search.fill(name)
  await expect(nameCell.filter({ hasText: name }).first()).toBeVisible()
  await search.fill('查无此人xyz')
  await expect(list.getByText('没有符合条件的人')).toBeVisible()
  await search.fill('')

  // 状态筛选：选「已请假」后名单里只剩已请假的人（演示数据里可能一个都没有）
  await list.locator('.el-select').filter({ hasText: '全部状态' }).click()
  await page.locator('.el-select-dropdown__item:visible').filter({ hasText: '已请假' }).click()
  // 筛选在后端做，选完要等名单重拉：断言会一直重试到只剩已请假的人
  const left = list.locator('.el-table__body tr:visible')
  await expect(left.filter({ hasNotText: '已请假' })).toHaveCount(0)

  // 补签：输入姓名弹出候选，候选里有学号和岗位；选中后输入框里是「姓名（学号）」
  const pick = list.getByPlaceholder('输入姓名、学号或手机号')
  await pick.fill(name)
  const item = page.locator('.manual-pick li:visible').filter({ hasText: name }).first()
  await expect(item).toBeVisible()
  await expect(item).toContainText(/\d{6,}/)
  await item.click()
  await expect(pick).toHaveValue(new RegExp(`^${name}（\\d+）$`))
  expect(errors).toEqual([])
})
