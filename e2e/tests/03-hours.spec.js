// 时长：管理者核准、改确认截止时间、提醒未确认的人，再提交时长审核 → 青协同意 → 对外联络部值班人做外联确认。
// 一个活动顺着走完：「学院读书会志愿服务」（补记录活动，时长已导入、未核准）。
// 管理者李慕清 2025002；对外联络部部长周砚 2025004 安排骨干林骁 2025005 值班。
import { test, expect, login, api, ADMIN_ID, activityId, toast } from '../lib.js'

const CLUB = '学院读书会志愿服务'
const MANAGER = '2025002', HEAD = '2025004', ON_DUTY = '2025005'
let admin, actId

test.beforeAll(async () => {
  admin = await login(ADMIN_ID)
  actId = await activityId(admin, CLUB)
})

test.describe.serial('时长审核到外联确认', () => {
  test('提交审核：核准时长，再填志愿北京活动名称提交', async ({ asUser }) => {
    const page = await asUser(MANAGER, 'initiator')
    await page.goto(`/manage/${actId}?tab=hours`)
    await page.getByRole('button', { name: '② 核准并通知志愿者' }).click()
    let dlg = page.locator('.el-dialog:visible').filter({ hasText: '申诉截止' })
    await expect(dlg).toBeVisible()
    await dlg.getByRole('button', { name: '核准并通知' }).click()
    await toast(page, '已核准')

    // 核准之后不再有「重新核准」：延期走「修改确认截止时间」，催人走「提醒未确认的人」
    await expect(page.getByRole('button', { name: /核准并通知志愿者|重新核准/ })).toHaveCount(0)
    await page.getByRole('button', { name: '修改确认截止时间' }).click()
    dlg = page.locator('.el-dialog:visible').filter({ hasText: '确认截止时间' })
    await expect(dlg).toBeVisible()
    await dlg.getByRole('button', { name: '保存并通知' }).click()
    await toast(page, '已修改')

    await page.getByRole('button', { name: /^提醒未确认的人（[1-9]\d*）$/ }).click()
    await page.locator('.el-message-box').getByRole('button', { name: '发送提醒' }).click()
    await toast(page, '已提醒')
    // 30 分钟内不能再点
    await expect(page.getByRole('button', { name: /^提醒未确认的人/ })).toBeDisabled()

    await page.getByRole('button', { name: '③ 提交时长审核' }).click()
    dlg = page.locator('.el-dialog:visible').filter({ hasText: '志愿北京' })
    await expect(dlg).toBeVisible()
    await dlg.getByPlaceholder('志愿北京上的活动名称（全称）').first().fill('中国人民大学学院读书会志愿服务（点击测试）')
    // 申诉期还没过时按钮叫「仍然提交」
    await dlg.getByRole('button', { name: /^(仍然提交|提交)$/ }).click()
    await toast(page, '已提交')
    await expect(page.getByText('审核期间本页只读')).toBeVisible()
  })

  test('审核：管理员在「活动审批」页同意', async ({ asUser }) => {
    const page = await asUser(ADMIN_ID, 'admin')
    await page.goto('/approvals')
    const card = page.locator('.el-card').filter({ hasText: CLUB }).filter({ hasText: '时长' }).last()
    await card.getByRole('button', { name: '同意', exact: true }).click()
    const dlg = page.locator('.el-dialog:visible').filter({ hasText: '同意时长审核' })
    await expect(dlg).toBeVisible()
    await dlg.getByRole('button', { name: '确认同意' }).click()
    await toast(page, '已通过')
  })

  test('外联确认：值班人确认志愿北京已录入，活动完成', async ({ asUser }) => {
    // 安排值班不是这条流程要测的，部长直接调接口指定
    const head = await login(HEAD)
    const duty = await login(ON_DUTY)
    const dept = (await api(head, 'GET', '/api/staff/departments', undefined, 'qingxie'))
      .find(d => d.vb_liaison)
    expect(dept, '演示数据里没有志愿北京对接部门').toBeTruthy()
    await api(head, 'POST', `/api/staff/duty/${dept.id}`, { user_id: duty.user.id, note: '' }, 'qingxie')

    const page = await asUser(ON_DUTY, 'qingxie')
    await page.goto('/approvals')
    const card = page.locator('.el-card').filter({ hasText: CLUB }).filter({ hasText: '志愿北京' }).last()
    await card.getByRole('button', { name: '确认', exact: true }).click()
    const dlg = page.locator('.el-dialog:visible').filter({ hasText: '确认志愿北京' })
    await expect(dlg).toBeVisible()
    await dlg.getByRole('button', { name: '确认确认' }).click()
    await toast(page, '已确认')
    const d = await api(admin, 'GET', `/api/staff/activities?q=${encodeURIComponent(CLUB)}&size=5`, undefined, 'admin')
    expect(d.items.find(a => a.id === actId)?.status).toBe('completed')
  })
})
