// 用户协议与隐私政策：没登录也能打开两页；登录页底部、右上角菜单的入口点得到；
// 没同意过当前版本的人一进平台就弹同意框，勾选同意后关掉并记下版本。
import { test, expect, api, ADMIN_ID, LEGAL_VERSION, dialog } from '../lib.js'

// 没登录的页面：自己开一个干净的浏览器上下文，同样收 JS 报错
async function anonymous(browser) {
  const context = await browser.newContext()
  const page = await context.newPage()
  page.errors = []
  page.on('pageerror', e => page.errors.push(`未捕获异常：${e.message}`))
  return page
}

test('没登录也能打开用户协议和隐私政策，两页之间能切换', async ({ browser }) => {
  const page = await anonymous(browser)
  await page.goto('/terms')
  await expect(page).toHaveURL(/\/terms$/)
  await expect(page.getByRole('heading', { level: 1 })).toHaveText('中国人民大学志愿服务管理平台用户协议')
  await expect(page.getByRole('heading', { name: '一、账号' })).toBeVisible()

  await page.getByRole('link', { name: '隐私政策' }).click()
  await expect(page).toHaveURL(/\/privacy$/)
  await expect(page.getByRole('heading', { level: 1 })).toHaveText('中国人民大学志愿服务管理平台隐私政策')
  // 「> [!IMPORTANT]」显示成提示框，不是原样的方括号
  await expect(page.locator('.md-callout-important')).toContainText('请务必了解')
  await expect(page.getByText('[!IMPORTANT]')).toHaveCount(0)

  expect(page.errors).toEqual([])
  await page.context().close()
})

test('登录页底部的两个链接点得到', async ({ browser }) => {
  const page = await anonymous(browser)
  await page.goto('/login')
  await page.locator('.foot').getByRole('link', { name: '用户协议' }).click()
  await expect(page).toHaveURL(/\/terms$/)
  await page.goBack()
  await page.locator('.foot').getByRole('link', { name: '隐私政策' }).click()
  await expect(page).toHaveURL(/\/privacy$/)
  expect(page.errors).toEqual([])
  await page.context().close()
})

test('右上角菜单里的用户协议、隐私政策在新标签页打开', async ({ asUser }) => {
  const page = await asUser(ADMIN_ID, 'admin')
  await page.goto('/manage')
  for (const [name, path] of [['用户协议', /\/terms$/], ['隐私政策', /\/privacy$/]]) {
    await page.locator('.who').click()
    const [popup] = await Promise.all([
      page.waitForEvent('popup'),
      page.getByRole('menuitem', { name }).click(),
    ])
    await expect(popup).toHaveURL(path)
    await expect(popup.locator('.md-doc h1')).toBeVisible()
    await popup.close()
  }
  // 原来的页面还在
  await expect(page).toHaveURL(/\/manage$/)
})

test('没同意过的人进平台先弹同意框，勾选同意后关掉并记下版本', async ({ asUser }) => {
  // 苏昀（部门成员，学习权限）：别的用例不用这个账号，这里不替他预先同意
  const page = await asUser('2025006', 'student', { consent: false })
  await page.goto('/square')
  const box = dialog(page, '用户协议与隐私政策')
  await expect(box).toBeVisible()
  const agree = box.getByRole('button', { name: '同意并继续' })
  await expect(agree).toBeDisabled()
  await box.getByText('我已阅读并同意用户协议与隐私政策').click()
  await agree.click()
  await expect(box).toBeHidden()

  const me = await api(page.who, 'GET', '/api/auth/me')
  expect(me.user.legal_version).toBe(LEGAL_VERSION)
  // 刷新也不再弹
  await page.reload()
  await expect(page.locator('.el-dialog:visible').filter({ hasText: '用户协议与隐私政策' })).toHaveCount(0)
})
