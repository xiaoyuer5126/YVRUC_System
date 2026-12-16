// 志愿服装：扫领取码后「替同学登记」，管理端台账里看到「由某某代登」，并能按姓名、状态找人。
import { test, expect, login, api, ADMIN_ID, activityId, roster, toast } from '../lib.js'

const SPORT = '校运动会开幕式志愿服务'   // 「颁奖礼仪」统一发放服装，种子里报了三人

let admin, actId, proxy, target, takeToken
test.beforeAll(async () => {
  admin = await login(ADMIN_ID)
  actId = await activityId(admin, SPORT)
  const users = (await api(admin, 'GET', '/api/staff/users?size=100', undefined, 'admin')).items
  const complete = new Set(users.filter(u => u.profile_complete).map(u => u.student_id))
  const etiq = (await roster(admin, actId)).enrolled
    .filter(r => r.position_name === '颁奖礼仪' && complete.has(r.user.student_id))
  expect(etiq.length, '演示数据里颁奖礼仪资料齐全的人不够两个').toBeGreaterThanOrEqual(2)
  // 倒着取：签到用例取的是第一个，各用各的人
  ;[proxy, target] = [etiq[etiq.length - 1], etiq[etiq.length - 2]]
  takeToken = (await api(admin, 'POST', `/api/staff/activities/${actId}/attire-tasks`,
    {}, 'admin')).take.token
  // 重跑时先把上一次登记的撤掉，target 才会出现在领取码的候选里
  await api(admin, 'POST', `/api/staff/activities/${actId}/attire/batch`,
    { action: 'cancel_take', student_ids: [target.user.student_id] }, 'admin').catch(() => {})
})

test('志愿者：扫领取码后替同学登记领取', async ({ asUser }) => {
  const page = await asUser(proxy.user.student_id)
  await page.goto(`/attire/${takeToken}`)
  const box = page.locator('[data-test=attire-proxy]')
  await expect(box).toContainText('替同学登记')
  // 默认收起：只有标题一行，点开才有选人框
  await expect(box.locator('.el-select')).toBeHidden()
  await box.locator('.proxy-title').click()
  await box.locator('.el-select').click()
  await page.locator('.el-select-dropdown:visible .el-select-dropdown__item')
    .filter({ hasText: `${target.user.name} · ` }).first().click()
  await page.locator('.scan-card h2').click()     // 收起下拉（点标题会把整块收起）
  await box.getByRole('button', { name: '确认登记' }).click()
  await toast(page, '已为 1 人登记领取')
  // 登记过的人不再出现在候选里
  await box.locator('.el-select').click().catch(() => {})
  await expect(page.locator('.el-select-dropdown:visible .el-select-dropdown__item')
    .filter({ hasText: `${target.user.name} · ` })).toHaveCount(0)
})

test('管理者：台账按姓名和状态筛出代登的人，显示「由某某代登」', async ({ asUser }) => {
  const page = await asUser(ADMIN_ID, 'admin')
  await page.goto(`/manage/${actId}?tab=attire`)
  await page.getByPlaceholder('搜索姓名或学号').fill(target.user.name)
  const row = page.locator('.el-table__body tr:visible').filter({ hasText: target.user.student_id }).first()
  await expect(row).toContainText(`由${proxy.user.name}代登`)
  await expect(row).toContainText('未归还')

  // 状态选「未归还」：领了还没还的就是他
  await page.locator('.el-select').filter({ hasText: '全部状态' }).click()
  await page.locator('.el-select-dropdown:visible .el-select-dropdown__item')
    .filter({ hasText: /^未归还$/ }).click()
  await expect(page.locator('.el-table__body tr:visible')
    .filter({ hasText: target.user.student_id })).toHaveCount(1)

  // 状态选「已归还」：他还没还，筛不出来
  await page.locator('.el-select').filter({ hasText: '未归还' }).click()
  await page.locator('.el-select-dropdown:visible .el-select-dropdown__item')
    .filter({ hasText: /^已归还$/ }).click()
  await expect(page.locator('.el-table__body tr:visible')
    .filter({ hasText: target.user.student_id })).toHaveCount(0)
})

test('没参加活动的同学扫领取码：不显示本人领取，直接替同学登记', async ({ asUser }) => {
  // 同一活动里不领统一服装的人：对这张码来说就是来帮忙的
  const helper = (await roster(admin, actId)).enrolled
    .find(r => r.position_name !== '颁奖礼仪')
  expect(helper, '演示数据里运动会没有别的岗位的人').toBeTruthy()
  const page = await asUser(helper.user.student_id)
  await page.goto(`/attire/${takeToken}`)
  await expect(page.getByText('您无需领取本活动的服装，可在下方替同学登记。')).toBeVisible()
  await expect(page.getByRole('button', { name: '领取服装' })).toHaveCount(0)
  // 替同学登记直接展开
  await expect(page.locator('[data-test=attire-proxy] .el-select')).toBeVisible()
})
