// 志愿者：报名、候补、退选、确认转正、签到。
// 都在「校运动会开幕式志愿服务」（报名中）上做，各用各的岗位和人，互不影响：
// 用到的人都从名单里现找，种子改了人名学号也不用跟着改。
import { test, expect, login, api, ADMIN_ID, activityId, roster, positionRow,
         closeGroupQr, confirmBox, toast, localTime } from '../lib.js'

const SPORT = '校运动会开幕式志愿服务'
let admin, actId, list, free, complete

test.beforeAll(async () => {
  admin = await login(ADMIN_ID)
  actId = await activityId(admin, SPORT)
  list = await roster(admin, actId)
  // 还没报这个活动的学生（资料齐全的才能报名），报名和候补各用一个
  const taken = new Set([...list.enrolled, ...list.waitlist, ...list.cancelled]
    .map(r => r.user.student_id))
  const users = (await api(admin, 'GET', '/api/staff/users?size=100', undefined, 'admin')).items
  // 资料不全的人一进页面就被「完善个人信息」挡住，这几条流程只用资料齐全的
  complete = new Set(users.filter(u => u.profile_complete).map(u => u.student_id))
  free = users.filter(u => u.profile_complete && /^20\d{7}$/.test(u.student_id)
    && !taken.has(u.student_id) && (u.roles || ['student']).includes('student'))
    .map(u => u.student_id)
  expect(free.length, '演示数据里没报运动会的学生不够两个').toBeGreaterThanOrEqual(2)
})

test('报名：点「选中」弹出报名窗，确认后名额锁定', async ({ asUser }) => {
  const page = await asUser(free[0])
  await page.goto(`/activity/${actId}`)
  const row = positionRow(page, '终点服务')
  await row.getByRole('button', { name: '选中' }).click()
  // 报名窗必须弹出来：点「选中」时复制问卷答案出错，弹窗就出不来，也不发请求
  const dlg = page.locator('.el-dialog:visible').filter({ hasText: '名额充足' })
  await expect(dlg).toBeVisible()
  await dlg.getByRole('button', { name: '确认报名', exact: true }).click()
  await toast(page, '报名成功')
  await closeGroupQr(page)
  await expect(row.getByText('已报名')).toBeVisible()
  await expect(row.getByRole('button', { name: '退选' })).toBeVisible()
})

test('候补：满员岗位点「候补」进入候补队列', async ({ asUser }) => {
  const page = await asUser(free[1])
  await page.goto(`/activity/${actId}`)
  const row = positionRow(page, '秩序维护')
  await row.getByRole('button', { name: '候补' }).click()
  const dlg = page.locator('.el-dialog:visible').filter({ hasText: '候补队列' })
  await expect(dlg).toBeVisible()
  await dlg.getByRole('button', { name: '加入候补' }).click()
  await toast(page, '已为您加入候补队列')
  await expect(row.getByText(/候补第 \d+ 位/)).toBeVisible()
  await expect(row.getByRole('button', { name: '退出候补' })).toBeVisible()
})

test('退选：已报名的人退选后按钮回到「选中」', async ({ asUser }) => {
  const who = list.enrolled.find(r => r.position_name === '器材协助' && complete.has(r.user.student_id))
  expect(who, '演示数据里器材协助没人报名').toBeTruthy()
  const page = await asUser(who.user.student_id)
  await page.goto(`/activity/${actId}`)
  const row = positionRow(page, '器材协助')
  await row.getByRole('button', { name: '退选' }).click()
  await confirmBox(page, '确定')
  await toast(page, '退选成功')
  await expect(row.getByRole('button', { name: '选中' })).toBeVisible()
})

test('确认转正：候补转正待确认的人点「确认」恢复正式报名', async ({ asUser }) => {
  const who = list.waitlist.find(r => r.status === 'pending_confirm' && complete.has(r.user.student_id))
  expect(who, '演示数据里没有待确认的候补').toBeTruthy()
  const page = await asUser(who.user.student_id)
  await page.goto(`/activity/${actId}`)
  const row = positionRow(page, who.position_name)
  await row.getByRole('button', { name: '确认', exact: true }).click()
  await toast(page, '确认成功')
  await closeGroupQr(page)
  await expect(row.getByText('已报名')).toBeVisible()
})

test('签到：打开签到码落地页点「签到到岗」', async ({ asUser }) => {
  // 现开一张签到码，可签时段从现在起：种子里晚会那张只在上海时间白天能签
  const who = list.enrolled.find(r => r.position_name === '颁奖礼仪' && complete.has(r.user.student_id))
  expect(who, '演示数据里颁奖礼仪没人报名').toBeTruthy()
  const task = await api(admin, 'POST', `/api/staff/activities/${actId}/checkin-tasks`,
    { position_ids: [who.position_id], valid_from: localTime(-10), valid_to: localTime(120) }, 'admin')
  const page = await asUser(who.user.student_id)
  await page.goto(`/checkin/${task.token}`)
  await page.getByRole('button', { name: '签到到岗' }).click()
  await expect(page.getByText('签到成功')).toBeVisible()
  await expect(page.getByRole('button', { name: '签退离岗' }).or(page.getByText('已到岗')).first()).toBeVisible()
})
