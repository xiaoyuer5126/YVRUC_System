// 平台设置「存储与备份」：管理员能看到服务器磁盘和备份两块，没有报错。
import { test, expect, ADMIN_ID } from '../lib.js'

test('存储与备份页签显示磁盘和备份', async ({ asUser }) => {
  const page = await asUser(ADMIN_ID, 'admin')
  const errors = []
  page.on('pageerror', e => errors.push(e.message))
  await page.goto('/settings')
  await page.getByRole('tab', { name: '存储与备份' }).click()
  await expect(page.getByText('服务器磁盘')).toBeVisible()
  await expect(page.getByText('总容量')).toBeVisible()
  for (const label of ['上传文件', '活动资料库', '操作日志']) {
    await expect(page.locator('.part').filter({ hasText: label })).toBeVisible()
  }
  // 测试环境里备份程序可能没写过状态：要么有备份表，要么写着还没收到记录
  await expect(page.getByText(/最近一次每日备份|还没有收到备份程序的记录|暂无备份/).first())
    .toBeVisible()
  expect(errors).toEqual([])
})
