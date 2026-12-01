// 首页兜底与启动诊断（web/boot/boot.js）：正常打开不出失败提示；?debug=1 显示诊断层；
// 主程序加载不下来时显示「页面加载失败」并上报诊断，重新加载后再失败提示换浏览器。
import { test, expect, ADMIN_ID } from '../lib.js'

async function anonymous(browser) {
  const context = await browser.newContext()
  const page = await context.newPage()
  page.errors = []
  page.on('pageerror', e => page.errors.push(`未捕获异常：${e.message}`))
  // CSP 拦下内联脚本时 Chrome 在控制台打一行 Refused to execute ……；没登录时接口回
  // 401 打的「Failed to load resource」不算
  page.on('console', m => {
    if (m.type() !== 'error' || /Failed to load resource: the server responded with a status of 4\d\d/.test(m.text())) return
    page.errors.push(`console.error：${m.text().slice(0, 300)}`)
  })
  return page
}

test('正常打开时兜底脚本在跑，但不出现失败提示', async ({ browser }) => {
  const page = await anonymous(browser)
  await page.goto('/login')
  // 内联脚本被 CSP 放行了才会有这个对象
  await page.waitForFunction(() => !!window.__yvrucBoot && document.getElementById('app').children.length > 0)
  // 兜底在页面 load 之后 4 秒判失败，多等一会儿
  await page.waitForTimeout(5500)
  await expect(page.locator('#yvruc-boot-fail')).toHaveCount(0)
  await expect(page.locator('#yvruc-boot-debug')).toHaveCount(0)
  expect(page.errors).toEqual([])
  await page.context().close()
})

test('地址带 ?debug=1 时页面底部显示启动诊断', async ({ browser }) => {
  const page = await anonymous(browser)
  await page.goto('/login?debug=1')
  const text = page.locator('#yvruc-boot-debug textarea')
  await expect(text).toHaveValue(/结果：正常挂载/)
  await expect(text).toHaveValue(/ms load\n/)
  await expect(text).toHaveValue(/成功 script\[module\] \/assets\/index-/)
  await expect(text).toHaveValue(/报错（0）/)
  await expect(page.locator('#yvruc-boot-fail')).toHaveCount(0)
  await page.locator('#yvruc-boot-debug').getByRole('button', { name: '关闭' }).click()
  await expect(page.locator('#yvruc-boot-debug')).toHaveCount(0)
  expect(page.errors).toEqual([])
  await page.context().close()
})

test('主程序加载不下来时显示重新加载，报出诊断；重试仍失败就提示换浏览器', async ({ browser }) => {
  const page = await anonymous(browser)
  // 入口脚本请求直接失败，模拟主程序没跑起来
  await page.route(/\/assets\/index-[^/]*\.js$/, route => route.abort())
  const reports = []
  await page.route('**/api/client-errors', route => {
    reports.push(route.request().postDataJSON())
    return route.fulfill({ json: { enabled: true, accepted: true } })
  })

  await page.goto('/login')
  const box = page.locator('#yvruc-boot-fail')
  await expect(box).toContainText('页面加载失败', { timeout: 15_000 })
  await expect.poll(() => reports.length).toBe(1)
  expect(reports[0].kind).toBe('boot')
  expect(reports[0].route).toBe('/login')
  expect(reports[0].diag).toContain('加载失败 script /assets/index-')
  expect(reports[0].diag).toContain('结果：失败：页面加载完 4 秒后主程序仍未挂载')

  await box.getByRole('button', { name: '点此重新加载' }).click()
  await expect(box).toContainText('页面还是没有打开', { timeout: 15_000 })
  await expect(box).toContainText('在浏览器打开')
  // 绕缓存用的随机参数进来后就从地址栏去掉了
  expect(new URL(page.url()).search).toBe('')
  await expect.poll(() => reports.length).toBe(2)
  expect(reports[1].diag).toContain('（重新加载后）')
  await page.context().close()
})

// 微信打开内测网址白屏的真实原因：本地存的登录用户成了字符串 "undefined"，主程序
// 一加载就 JSON.parse 失败。坏掉的存储要当没登录处理，不能让页面起不来。
for (const bad of ['undefined', '{坏的', '"字符串"', '{}']) {
  test(`本地存的登录用户是 ${bad} 时照样打开登录页`, async ({ browser }) => {
    const page = await anonymous(browser)
    await page.addInitScript(v => {
      if (!sessionStorage.getItem('seeded')) {
        localStorage.setItem('yvruc_user', v)
        sessionStorage.setItem('seeded', '1')
      }
    }, bad)
    await page.goto('/')
    await expect(page).toHaveURL(/\/login/)
    await page.waitForFunction(() => document.getElementById('app').children.length > 0)
    expect(await page.evaluate(() => localStorage.getItem('yvruc_user'))).toBeNull()
    await expect(page.locator('#yvruc-boot-fail')).toHaveCount(0)
    expect(page.errors).toEqual([])
    await page.context().close()
  })
}

test('「我是谁」接口被换成网页时不写坏本地存的登录用户', async ({ asUser }) => {
  // 先装路由再登录打开：拦截页回的是 200 的 HTML
  const page = await asUser(ADMIN_ID, 'admin')
  await page.route('**/api/auth/me', route => route.fulfill({
    status: 200, contentType: 'text/html; charset=utf-8', body: '<!DOCTYPE html><html><body>拦截页</body></html>' }))
  const meDone = page.waitForResponse('**/api/auth/me')
  await page.goto('/manage')
  await meDone
  await page.waitForTimeout(500)
  const stored = await page.evaluate(() => localStorage.getItem('yvruc_user'))
  expect(JSON.parse(stored).id).toBeTruthy()
  await page.reload()
  await expect(page).toHaveURL(/\/manage/)
  await expect(page.locator('#yvruc-boot-fail')).toHaveCount(0)
})
