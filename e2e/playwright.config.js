// 主要流程的点击测试。栈已起好（http://127.0.0.1:8080）、演示数据已导入时：
//   cd e2e && npm ci && CHROME=/usr/bin/google-chrome npx playwright test
// 写法与约定见 e2e/README.md。
import { defineConfig } from '@playwright/test'

export default defineConfig({
  testDir: './tests',
  // 按文件名顺序一个个跑：流程会改演示数据，虽然各用各的活动，串行最不容易互相踩到，
  // 出了错也好复现
  workers: 1,
  fullyParallel: false,
  // 不重试：重试能把偶发的竞态遮过去，而这类问题正是要抓的
  retries: 0,
  timeout: 60_000,
  expect: { timeout: 10_000 },
  forbidOnly: !!process.env.CI,
  reporter: [['list'], ['html', { open: 'never', outputFolder: 'report' }]],
  outputDir: 'results',
  use: {
    baseURL: process.env.BASE_URL || 'http://127.0.0.1:8080',
    // 用机器上已装的 Chrome，不另下载浏览器（CI 的 runner 自带）
    launchOptions: { executablePath: process.env.CHROME || undefined },
    channel: process.env.CHROME ? undefined : 'chrome',
    viewport: { width: 1440, height: 900 },
    locale: 'zh-CN',
    timezoneId: 'Asia/Shanghai',
    actionTimeout: 10_000,
    screenshot: 'only-on-failure',
    trace: 'retain-on-failure',
  },
})
