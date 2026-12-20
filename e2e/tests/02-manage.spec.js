// 管理者：建活动 → 提审 → 设岗位冲突 → 审批（同一个新建的活动顺着走），确认名单、批量暂停与确认、调岗、批量补招、生成签到码
// （各用一个演示活动）。都用管理员 2025001。
import { test, expect, login, api, ADMIN_ID, activityId, roster, toast, confirmBox,
         field, pickTime, choose, localTime, PNG } from '../lib.js'

let admin
test.beforeAll(async () => { admin = await login(ADMIN_ID) })

test.describe.serial('新建活动到审批通过', () => {
  const title = `点击测试活动 ${Date.now()}`
  let actId

  test('建活动：填表、传联络群二维码、创建草稿', async ({ asUser }) => {
    const page = await asUser(ADMIN_ID, 'admin')
    await page.goto('/manage')
    await page.getByRole('button', { name: '新建活动' }).click()
    const dlg = page.locator('.el-dialog:visible').filter({ hasText: '新建活动（草稿）' })
    await expect(dlg).toBeVisible()
    await field(dlg, '活动名称').fill(title)
    await field(dlg, '组织单位').fill('校青协测试部')
    await field(dlg, '活动地点').fill('中关村校区世纪馆')
    await dlg.getByPlaceholder('姓名').first().fill('测试联系人')
    await dlg.getByPlaceholder('电话/微信').first().fill('wx-e2e')
    await pickTime(dlg, '报名开始时间', localTime(-60))
    await pickTime(dlg, '报名截止时间', localTime(2 * 24 * 60))
    await field(dlg, '活动简介').fill('点击测试自动建的活动。')
    await dlg.locator('input[type=file]').first()
      .setInputFiles({ name: 'qr.png', mimeType: 'image/png', buffer: PNG })
    await toast(page, '二维码已上传')
    await dlg.getByRole('button', { name: '创建草稿' }).click()
    await toast(page, '已创建草稿')
    await page.waitForURL(/\/manage\/[^/?]+/)
    actId = new URL(page.url()).pathname.split('/').pop()
    await expect(page.getByText('草稿').first()).toBeVisible()
  })

  test('提审：提交校青协审批', async ({ asUser }) => {
    expect(actId, '上一步没建出活动').toBeTruthy()
    // 草稿至少要有一个岗位才能提审；建岗位不是这条流程要测的，直接调接口
    await api(admin, 'POST', `/api/staff/activities/${actId}/posts`, {
      name: '现场引导', location: '世纪馆北门', quota: 5, service_task: '引导入场',
      periods: [{ start_time: localTime(3 * 24 * 60), end_time: localTime(3 * 24 * 60 + 180) }],
    }, 'admin')
    const page = await asUser(ADMIN_ID, 'admin')
    await page.goto(`/manage/${actId}`)
    await page.getByRole('button', { name: '提交审批' }).click()
    const dlg = page.locator('.el-dialog:visible').filter({ hasText: '提交校青协审批' })
    await expect(dlg).toBeVisible()
    await choose(page, dlg.locator('.el-form-item').filter({ hasText: '审批部门' }).locator('.el-select'), '会长团')
    await dlg.getByRole('button', { name: '提交', exact: true }).click()
    await toast(page, '已提交')
    await expect(page.getByText('待审批').first()).toBeVisible()
  })

  test('岗位冲突：弹窗里设「现场引导 ⇄ 签到咨询」，岗位名下出现「有冲突」', async ({ asUser }) => {
    expect(actId, '上一步没建出活动').toBeTruthy()
    // 待审批还没公开，不用进调整状态就能改；第二个岗位直接调接口建
    await api(admin, 'POST', `/api/staff/activities/${actId}/posts`, {
      name: '签到咨询', location: '世纪馆南门', quota: 3, service_task: '咨询答疑',
      periods: [{ start_time: localTime(4 * 24 * 60), end_time: localTime(4 * 24 * 60 + 180) }],
    }, 'admin')
    const page = await asUser(ADMIN_ID, 'admin')
    await page.goto(`/manage/${actId}?tab=tree`)
    await page.getByRole('button', { name: '岗位冲突' }).click()
    const dlg = page.locator('.el-dialog:visible').filter({ hasText: '设为冲突的两个岗位' }).last()
    await expect(dlg).toBeVisible()
    await expect(dlg.getByText('还没有设置岗位冲突')).toBeVisible()
    await choose(page, dlg.locator('[data-test=conflict-a]'), '现场引导')
    // 第一个下拉收起来之后再开第二个，不然会点到正在收起的那个下拉里的选项
    await expect(page.locator('.el-select-dropdown:visible')).toHaveCount(0)
    await choose(page, dlg.locator('[data-test=conflict-b]'), '签到咨询')
    await dlg.getByRole('button', { name: '添加' }).click()
    await expect(dlg.getByText('现场引导 ⇄ 签到咨询')).toBeVisible()
    await dlg.getByRole('button', { name: '保存' }).click()
    await toast(page, '岗位冲突已保存')
    await expect(page.getByText('有冲突').first()).toBeVisible()
    await expect(page.getByRole('button', { name: /岗位冲突（1）/ })).toBeVisible()
    const d = await api(admin, 'GET', `/api/staff/activities/${actId}/shift-conflicts`, undefined, 'admin')
    expect(d.pairs.length).toBe(1)
  })

  test('批量修改：勾一个「签到咨询」、选中同名，一次改两个时段的地点', async ({ asUser }) => {
    expect(actId, '上一步没建出活动').toBeTruthy()
    // 同名的另一个时段：同一份安排分两个时段招人
    await api(admin, 'POST', `/api/staff/activities/${actId}/posts`, {
      name: '签到咨询', location: '世纪馆南门', quota: 3, service_task: '咨询答疑',
      periods: [{ start_time: localTime(5 * 24 * 60), end_time: localTime(5 * 24 * 60 + 180) }],
    }, 'admin')
    const page = await asUser(ADMIN_ID, 'admin')
    await page.goto(`/manage/${actId}?tab=tree`)
    await page.locator('.el-table__row').filter({ hasText: '签到咨询' }).first()
      .locator('.el-checkbox').first().click()
    await expect(page.getByRole('button', { name: '批量修改（1）' })).toBeVisible()
    await page.getByRole('button', { name: '选中同名' }).click()
    await page.getByRole('button', { name: '批量修改（2）' }).click()
    const dlg = page.locator('.el-dialog:visible').filter({ hasText: '批量修改 2 个岗位' })
    await expect(dlg).toBeVisible()
    const item = dlg.locator('.batch-item').filter({ hasText: '服务地点' })
    await item.locator('.el-checkbox').click()
    await item.locator('.batch-input input').fill('明德楼')
    await dlg.getByRole('button', { name: /修改 2 个岗位的 1 项/ }).click()
    await toast(page, '已修改 2 个岗位')
    const d = await api(admin, 'GET', `/api/activities/${actId}`, undefined, 'admin')
    const same = d.shifts.flatMap(g => g.positions).filter(p => p.name === '签到咨询')
    expect(same.map(p => p.location)).toEqual(['明德楼', '明德楼'])
    // 别的岗位没动
    const other = d.shifts.flatMap(g => g.positions).find(p => p.name === '现场引导')
    expect(other.location).toBe('世纪馆北门')
  })

  test('让 AI 改：没勾岗位时批量按钮不出现，点「让 AI 改」打开抽屉', async ({ asUser }) => {
    expect(actId, '上一步没建出活动').toBeTruthy()
    const page = await asUser(ADMIN_ID, 'admin')
    // CI 里没配模型的 key：把常量接口改成「开着」，只验按钮能打开抽屉，不真调模型
    await page.route('**/api/auth/constants', async route => {
      const res = await route.fetch()
      await route.fulfill({ response: res, json: { ...(await res.json()), ai_enabled: true } })
    })
    await page.goto(`/manage/${actId}?tab=tree`)
    const bar = page.locator('.toolbar').filter({ has: page.locator('[data-test=conflict-btn]') })
    await expect(bar.getByRole('button', { name: '让 AI 改' })).toBeVisible()
    await expect(page.getByRole('button', { name: /批量修改/ })).toHaveCount(0)
    await expect(page.getByRole('button', { name: '选中同名' })).toHaveCount(0)
    await bar.getByRole('button', { name: '让 AI 改' }).click()
    const drawer = page.locator('.el-drawer').filter({ hasText: '让 AI 改岗位' })
    await expect(drawer).toBeVisible()
    await expect(drawer.getByText('让 AI 改全部')).toBeVisible()
  })

  test('审批：在「活动审批」页通过', async ({ asUser }) => {
    expect(actId, '上一步没建出活动').toBeTruthy()
    const page = await asUser(ADMIN_ID, 'admin')
    await page.goto('/approvals')
    const card = page.locator('.el-card').filter({ hasText: title }).last()
    await card.getByRole('button', { name: '通过', exact: true }).click()
    const dlg = page.locator('.el-dialog:visible').filter({ hasText: '通过审批' })
    await expect(dlg).toBeVisible()
    await dlg.getByRole('button', { name: '确认通过' }).click()
    await toast(page, '已通过')
    // 审过的卡片从待审列表里撤掉（提示条里也带着活动名，所以只看卡片）
    await expect(page.locator('.el-card').filter({ hasText: title })).toHaveCount(0)
    const d = await api(admin, 'GET', `/api/staff/activities?q=${encodeURIComponent(title)}&size=5`, undefined, 'admin')
    expect(d.items.find(a => a.id === actId)?.status).toBe('published')
  })
})

test('确认名单：岗位设置里确认「校园讲解」的名单', async ({ asUser }) => {
  const id = await activityId(admin, '校园开放日·招生咨询志愿讲解')
  const page = await asUser(ADMIN_ID, 'admin')
  await page.goto(`/manage/${id}?tab=tree`)
  await page.getByRole('button', { name: '确认名单' }).first().click()
  await confirmBox(page, '确认')
  await toast(page, '已确认')
  await expect(page.getByRole('button', { name: '取消确认' }).first()).toBeVisible()
})

test('批量暂停与确认：全选岗位，暂停再恢复、确认再取消，只改那几行不重拉整页', async ({ asUser }) => {
  const id = await activityId(admin, '校园开放日·招生咨询志愿讲解')
  const page = await asUser(ADMIN_ID, 'admin')
  await page.goto(`/manage/${id}?tab=tree`)
  const bar = page.locator('.toolbar').filter({ has: page.locator('[data-test=conflict-btn]') })
  // 没勾岗位时不放批量按钮，也没有「全部暂停」「全部确认」
  await expect(bar.getByRole('button', { name: '批量暂停' })).toHaveCount(0)
  await expect(page.getByRole('button', { name: /全部暂停|全部确认/ })).toHaveCount(0)
  // 点批量按钮之后不该再拉活动详情（恢复时补上了候补才单独拉一次名单）。
  // 先等岗位表出来再开始数：页面打开时那一次加载可能晚于 goto 返回
  await expect(page.locator('.el-table__header .el-checkbox').first()).toBeVisible()
  let reloads = 0
  page.on('request', r => {
    if (r.method() === 'GET' && new URL(r.url()).pathname === `/api/activities/${id}`) reloads += 1
  })
  await page.locator('.el-table__header .el-checkbox').first().click()
  await bar.getByRole('button', { name: '批量暂停' }).click()
  await toast(page, '已暂停')
  await expect(page.getByRole('button', { name: '恢复报名', exact: true }).first()).toBeVisible()
  await bar.getByRole('button', { name: '批量恢复' }).click()
  await toast(page, '已恢复')
  await expect(page.getByRole('button', { name: '恢复报名', exact: true })).toHaveCount(0)
  await bar.getByRole('button', { name: '批量确认名单' }).click()
  await confirmBox(page, '确认')
  await toast(page, '个岗位的名单')
  await expect(page.getByRole('button', { name: '确认名单', exact: true })).toHaveCount(0)
  await bar.getByRole('button', { name: '批量取消确认' }).click()
  await toast(page, '名单确认')
  await expect(page.getByRole('button', { name: '取消确认', exact: true })).toHaveCount(0)
  expect(reloads).toBe(0)
  const d = await api(admin, 'GET', `/api/activities/${id}`, undefined, 'admin')
  expect(d.shifts.some(g => g.enroll_paused || g.list_locked)).toBe(false)
})

test('调岗：把检录服务的一位志愿者调到医疗辅助', async ({ asUser }) => {
  const id = await activityId(admin, '校运动会开幕式志愿服务')
  const who = (await roster(admin, id)).enrolled.find(r => r.position_name === '检录服务')
  expect(who, '演示数据里检录服务没人').toBeTruthy()
  const page = await asUser(ADMIN_ID, 'admin')
  await page.goto(`/manage/${id}?tab=roster`)
  const row = page.locator('.el-table__body tr').filter({ hasText: who.user.student_id })
    .or(page.locator('.el-table__body tr').filter({ hasText: who.user.name })).first()
  await row.getByRole('button', { name: '调岗' }).click()
  const dlg = page.locator('.el-dialog:visible').filter({ hasText: '调至岗位' })
  await expect(dlg).toBeVisible()
  await choose(page, dlg.locator('.el-select').first(), '医疗辅助')
  await dlg.getByRole('button', { name: '确认调岗' }).click()
  await toast(page, '调到「医疗辅助」')
  const after = (await roster(admin, id)).enrolled.find(r => r.enrollment_id === who.enrollment_id)
  expect(after.position_name).toBe('医疗辅助')
})

test('批量补招：粘贴一列学号，预览后加入能加的人', async ({ asUser }) => {
  const id = await activityId(admin, '校运动会开幕式志愿服务')
  const list = await roster(admin, id)
  const taken = new Set([...list.enrolled, ...list.waitlist, ...list.cancelled]
    .map(r => r.user.student_id))
  const users = (await api(admin, 'GET', '/api/staff/users?size=100', undefined, 'admin')).items
  const free = users.filter(u => /^20\d{7}$/.test(u.student_id) && !taken.has(u.student_id)
    && (u.roles || ['student']).includes('student')).map(u => u.student_id).slice(0, 2)
  expect(free.length, '演示数据里没报运动会的学生不够两个').toBe(2)
  const page = await asUser(ADMIN_ID, 'admin')
  await page.goto(`/manage/${id}?tab=roster`)
  await page.getByRole('button', { name: '补招志愿者' }).first().click()
  const dlg = page.locator('.el-dialog:visible').filter({ hasText: '补招志愿者' })
  await expect(dlg).toBeVisible()
  await dlg.locator('textarea').first().fill(`${free[0]}\n${free[1]}，0000000`)
  await choose(page, dlg.locator('.el-select').first(), '医疗辅助')
  await dlg.getByText('名额已满时强制加入').click()
  await dlg.getByRole('button', { name: '下一步' }).click()
  // 预览：找不到的学号单列出来，其余的能加
  await expect(dlg.locator('.el-table__body tr').filter({ hasText: '0000000' }))
    .toContainText('不存在')
  const clash = dlg.getByText('时段冲突的也加入')
  if (await clash.isVisible()) await clash.click()
  await dlg.getByRole('button', { name: '确认加入 2 人' }).click()
  await expect(dlg.getByText('已加入 2 人')).toBeVisible()
  await dlg.getByRole('button', { name: '完成' }).click()
  const after = new Set((await roster(admin, id)).enrolled.map(r => r.user.student_id))
  expect(after.has(free[0]) && after.has(free[1])).toBe(true)
})

test('生成签到码：签到管理里给统一分配的那一批生成', async ({ asUser }) => {
  const id = await activityId(admin, '图书馆图书整理周·周六专场')
  const page = await asUser(ADMIN_ID, 'admin')
  await page.goto(`/manage/${id}?tab=checkin`)
  await page.getByRole('button', { name: '生成签到码' }).first().click()
  const dlg = page.locator('.el-dialog:visible').filter({ hasText: '签到对象' })
  await expect(dlg).toBeVisible()
  await dlg.getByRole('button', { name: '生成', exact: true }).click()
  // 截止早于服务时段结束时先问一句
  const box = page.locator('.el-message-box:visible')
  if (await box.waitFor({ state: 'visible', timeout: 1500 }).then(() => true, () => false)) {
    await confirmBox(page, '确定')
  }
  await toast(page, '已生成签到码')
  await expect(page.getByRole('button', { name: /二维码/ }).first()).toBeVisible()
})

test('补发签退提醒：确认后发送，按结果提示', async ({ asUser }) => {
  const id = await activityId(admin, '图书馆图书整理周·周六专场')
  const page = await asUser(ADMIN_ID, 'admin')
  await page.goto(`/manage/${id}?tab=checkin`)
  await page.getByRole('button', { name: '补发签退提醒' }).click()
  await expect(page.locator('.el-message-box:visible')
    .filter({ hasText: '全部签到码上已签到、尚未签退' })).toBeVisible()
  await confirmBox(page, '发送')
  // 演示数据里有没有人签着到不一定：发出去或说暂无，都要有结果提示
  await toast(page, '尚未签退的志愿者')
})
