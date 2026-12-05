// 两处改动的点击测试：「活动详情」页「按岗位看」的排序；「活动管理」页管理者按姓名搜。
// 都用演示数据，各用各的活动，不动别的文件用的那几条。
import { test, expect, login, api, ADMIN_ID, activityId, toast } from '../lib.js'

const SPORT = '校运动会开幕式志愿服务'   // 七个不同名的岗位，分上午、下午两批
const GALA = '校庆文艺晚会·当日保障'     // 共管名单里只有张远航，加一个人不碰别的用例
const MGR_PLACEHOLDER = '选择、输入学工号/教工号，或输入姓名搜索'

let admin

// Element Plus 2.9 的下拉框把提示文字画在输入框外的一层，按 placeholder 找不到
// 输入框：按提示文字找到整个下拉框，点开后用键盘打字
async function typeInMgrSelect(page, text) {
  const select = page.locator('.el-select').filter({ hasText: MGR_PLACEHOLDER })
  await select.click()
  await page.keyboard.type(text)
}
test.beforeAll(async () => { admin = await login(ADMIN_ID) })

test('按岗位看：组之间按岗位名排，组内按时间', async ({ asUser }) => {
  const id = await activityId(admin, SPORT)
  const page = await asUser(ADMIN_ID, 'admin')
  await page.goto(`/activity/${id}`)
  // 岗位列里的链接文字就是岗位名；按时间看是平表，按岗位看每组只有第一行有名字
  const shown = async () => (await page.locator('.el-table__body tr td:nth-child(1) .el-link')
    .allInnerTexts()).map(s => s.trim()).filter(Boolean)
  await page.locator('.el-radio-button').filter({ hasText: '按时间看' }).click()
  const byTime = await shown()
  expect(byTime.length, '运动会应该是七个岗位').toBe(7)
  await page.locator('.el-radio-button').filter({ hasText: '按岗位看' }).click()
  const names = await shown()

  // 组名按拼音排（和页面同一个排序器）
  const byName = await page.evaluate(
    ns => [...ns].sort((a, b) => a.localeCompare(b, 'zh')), names)
  expect(names).toEqual(byName)
  // 而且真的换了顺序：按各组最早的时段排的话，下午的「器材协助」会落在
  // 上午「医疗辅助」后面，正好是这里的不同点
  expect(names, '按岗位看应该按岗位名排，不是还按时间').not.toEqual(byTime)
})

test('管理者按姓名搜：列出匹配的人，选中后按学号加进名单', async ({ asUser }) => {
  const id = await activityId(admin, GALA)
  const hits = (await api(admin, 'GET',
    `/api/staff/activities/${id}/manager-candidates?q=${encodeURIComponent('周砚')}`,
    undefined, 'admin')).groups
  expect(hits.length, '搜不到「周砚」这个有资格的人').toBe(1)
  const pick = hits[0].users[0]
  expect(pick.name).toBe('周砚')

  const page = await asUser(ADMIN_ID, 'admin')
  await page.goto(`/manage/${id}?tab=managers`)
  // 远程搜索的框：点开后往里面打字，remote-method 才被叫到
  await typeInMgrSelect(page, pick.name)
  // 候选里带学号，重名也分得清；选中这一条就是选这个人
  const item = page.locator('.el-select-dropdown:visible .el-select-dropdown__item')
    .filter({ hasText: pick.student_id })
  await expect(item).toBeVisible()
  await item.click()
  await page.getByRole('button', { name: '添加管理者' }).click()
  await toast(page, '已添加')

  const now = (await api(admin, 'GET', `/api/staff/activities/${id}/managers`,
    undefined, 'admin')).items
  expect(now.map(u => u.student_id)).toContain(pick.student_id)
})

test('管理者搜索：输了姓名没选人，提示去候选里选，不报「不存在」', async ({ asUser }) => {
  const id = await activityId(admin, GALA)
  const page = await asUser(ADMIN_ID, 'admin')
  await page.goto(`/manage/${id}?tab=managers`)
  await typeInMgrSelect(page, '林骁')
  await page.getByRole('button', { name: '添加管理者' }).click()
  // 没选人就点添加：提示去候选里选一个人（或输入学工号），
  // 不是把名字当学号去查之后回一句「学号 林骁 不存在」
  const msg = page.locator('.el-message').first()
  await expect(msg).toBeVisible()
  await expect(msg).toContainText(/候选|学工号/)
  await expect(msg).not.toContainText('不存在')
})
