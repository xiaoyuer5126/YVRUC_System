// 手机上的签到悬浮球：能签时出现在右侧中间，点一下定位签到；可收起、弹窗开着时隐藏；
// 签到后隐藏，「我的报名」写几点起可签退；定位离太远弹窗说明原因；电脑上不放。
// 用「校运动会开幕式志愿服务」的东门引导：现开一张从现在起能签的码，量好坐标改成定位签到。
import { test, expect, login, api, ADMIN_ID, activityId, roster, dialog, toast, localTime } from '../lib.js'

const SPORT = '校运动会开幕式志愿服务'
const LAT = 39.9603
const LNG = 116.3130
const PHONE = { width: 390, height: 844 }
let people

test.beforeAll(async () => {
  const admin = await login(ADMIN_ID)
  const actId = await activityId(admin, SPORT)
  const list = await roster(admin, actId)
  const users = (await api(admin, 'GET', '/api/staff/users?size=100', undefined, 'admin')).items
  const complete = new Set(users.filter(u => u.profile_complete).map(u => u.student_id))
  const gate = list.enrolled.filter(r => r.position_name === '东门引导' && complete.has(r.user.student_id))
  expect(gate.length, '演示数据里东门引导资料齐全的人不够两个').toBeGreaterThanOrEqual(2)
  people = gate.map(r => r.user.student_id)
  const task = await api(admin, 'POST', `/api/staff/activities/${actId}/checkin-tasks`,
    { position_ids: [gate[0].position_id], valid_from: localTime(-10), valid_to: localTime(120) }, 'admin')
  await api(admin, 'PUT', `/api/staff/checkin-tasks/${task.id}/geo`,
    { lat: LAT, lng: LNG, accuracy: 8, radius_m: 200 }, 'admin')
})

/** 手机宽度、给定位置打开 */
async function onPhone(asUser, sid, lat = LAT, lng = LNG) {
  const page = await asUser(sid)
  await page.setViewportSize(PHONE)
  await page.context().grantPermissions(['geolocation'])
  await page.context().setGeolocation({ latitude: lat, longitude: lng, accuracy: 10 })
  return page
}

test('悬浮球：点一下定位签到，签到后隐藏，「我的报名」写几点起可签退', async ({ asUser }) => {
  const page = await onPhone(asUser, people[0])
  await page.goto('/square')
  const ball = page.locator('.checkin-ball')
  await expect(ball).toBeVisible()
  await expect(ball).toContainText('签到 · 东门引导')
  await expect(ball).toContainText('点一下定位签到')

  // 收起只留小把手，点把手展开
  await ball.getByRole('button', { name: '收起' }).click()
  await expect(ball).toHaveCount(0)
  await page.getByRole('button', { name: '展开签到入口' }).click()
  await expect(ball).toBeVisible()

  // 菜单抽屉打开时球隐藏，关上回来
  await page.getByRole('button', { name: '打开菜单' }).click()
  await expect(ball).toHaveCount(0)
  await page.keyboard.press('Escape')
  await expect(ball).toBeVisible()

  await ball.locator('.main').click()
  await toast(page, '签到成功')
  await expect(ball).toHaveCount(0)

  await page.goto('/my')
  await expect(page.locator('.mob-card').first()).toContainText(/签到 \d\d:\d\d[\s\S]*\d\d:\d\d 起可签退/)
  await expect(page.locator('.checkin-ball')).toHaveCount(0)
})

test('悬浮球：离签到点太远弹窗说明原因，可签的那一行排在最上面', async ({ asUser }) => {
  const page = await onPhone(asUser, people[1], LAT + 0.02, LNG)
  await page.goto('/my')
  const first = page.locator('.mob-card').first()
  await expect(first).toContainText('现在可以签到')
  await expect(first.getByRole('button', { name: '定位签到' })).toBeVisible()

  await page.locator('.checkin-ball .main').click()
  const dlg = dialog(page, '签到没有成功')
  await expect(dlg).toBeVisible()
  await expect(dlg).toContainText('超出签到范围')
  await expect(dlg).toContainText('仍签不上，请联系活动管理者补签。')
  await dlg.getByRole('button', { name: '知道了' }).click()
  await expect(dlg).toBeHidden()
  await expect(page.locator('.checkin-ball')).toBeVisible()
})

test('电脑上不放悬浮球', async ({ asUser }) => {
  const page = await asUser(people[1])
  await page.goto('/my')
  await expect(page.getByRole('button', { name: '签到', exact: true }).first()).toBeVisible()
  await expect(page.locator('.checkin-ball')).toHaveCount(0)
})
