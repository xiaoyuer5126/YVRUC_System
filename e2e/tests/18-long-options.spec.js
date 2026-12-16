// 下拉选项文字很长时：手机宽度下弹层不超出屏幕，选项换行、整段看得全。
import { test, expect, login, ADMIN_ID, activityId } from '../lib.js'

const SPORT = '校运动会开幕式志愿服务'
const LONG = '考务志愿者（通州校区上午）（2026-12-12（周六）07:30–12:00）' +
  '·集合地点在通州校区东门北侧，请提前十分钟到达 ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789'

let actId
test.beforeAll(async () => {
  actId = await activityId(await login(ADMIN_ID), SPORT)
})

test('手机上长选项换行、不出屏幕', async ({ asUser }) => {
  const page = await asUser(ADMIN_ID, 'admin')
  await page.setViewportSize({ width: 390, height: 844 })
  await page.goto(`/manage/${actId}?tab=roster`)
  await page.locator('.el-select:visible').filter({ hasText: '全部岗位' }).first().click()
  const item = page.locator('.el-select-dropdown__item:visible').first()
  await expect(item).toBeVisible()
  // 演示数据的岗位名不够长：把第一项的文字换成一段很长的，看它怎么排
  const box = await item.evaluate((el, text) => {
    const span = el.querySelector('span') || el
    span.textContent = text
    const r = el.getBoundingClientRect()
    const pop = el.closest('.el-select__popper').getBoundingClientRect()
    return { left: pop.left, right: pop.right, h: r.height,
             overflow: el.scrollWidth - el.clientWidth, vw: window.innerWidth }
  }, LONG)
  expect(box.left, '弹层左边出了屏幕').toBeGreaterThanOrEqual(0)
  expect(box.right, '弹层右边出了屏幕').toBeLessThanOrEqual(box.vw)
  expect(box.overflow, '选项文字被截掉了').toBeLessThanOrEqual(0)
  expect(box.h, '长选项没有换行').toBeGreaterThan(40)
  await page.screenshot({ path: 'results/long-options-390.png' })
})

test('手机上右上角菜单每项一行，不换行', async ({ asUser }) => {
  const page = await asUser(ADMIN_ID, 'admin')
  await page.setViewportSize({ width: 390, height: 844 })
  await page.goto('/manage')
  await page.locator('.who').click()
  const items = page.locator('.el-dropdown-menu:visible .el-dropdown-menu__item')
  await expect(items.filter({ hasText: '退出登录' })).toBeVisible()
  const heights = await items.evaluateAll(els => els.map(el => [el.textContent.trim(), el.offsetHeight]))
  for (const [text, h] of heights) expect(h, `「${text}」折成了两行`).toBeLessThan(40)
})
