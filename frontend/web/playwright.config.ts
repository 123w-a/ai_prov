import { defineConfig } from '@playwright/test'

/**
 * 五类基线流程的浏览器回归（P0-3）。
 *
 * 不调用真实模型：/api/** 全部由 page.route 静态 mock（见 e2e/baseline-flows.spec.ts）。
 * CI 跑 Playwright 自带的 Chromium；本地继续使用系统 Edge。
 * dev server 由 webServer 拉起（vite, 5178），与本地开发同一入口。
 */
export default defineConfig({
  testDir: './e2e',
  timeout: 60_000,
  retries: 0,
  reporter: [['list']],
  use: {
    baseURL: 'http://127.0.0.1:5178',
    channel: process.env.CI ? undefined : 'msedge',
    // 沙箱环境会拒绝 Edge crashpad 的文件创建（注册协议管道 0x5），必须关掉。
    launchOptions: { args: ['--disable-crashpad', '--disable-crash-reporter'] },
    viewport: { width: 1280, height: 900 },
  },
  webServer: {
    command: 'npm run dev -- --configLoader runner --host 127.0.0.1 --strictPort',
    url: 'http://127.0.0.1:5178/next.html',
    reuseExistingServer: !process.env.CI,
    timeout: 120_000,
  },
})
