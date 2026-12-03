import { expect, type Page, test } from '@playwright/test'

/**
 * 五类基线流程（P0-3）：候选轮 / 选定轮 / 健康拒绝轮 / 普通追问轮 / 图片触发轮。
 *
 * 判据来自规划第 9 节回归清单：
 *   候选轮     → 出编号候选卡，不出单菜结构化卡片，不误触发成品图
 *   选定轮     → 出单菜卡片；保留完整 opening，不得用短确认语替换
 *   健康拒绝轮 → 保留清楚解释与安全替代，不出候选、不出卡片
 *   普通追问轮 → 纯散文正文，不误触发候选 / 卡片 / 成品图
 *   图片触发轮 → 卡片 + 成品图渲染（img 元素挂上 mock 的 url）
 *
 * SSE 帧契约与 chatStream.ts / 后端 event_generator 一致：
 *   data: {json}\n\n 逐帧；answer_kind=candidates 的候选轮不推 answer。
 */

type Frame = Record<string, unknown>

/** 挂全局 mock：除 chat / sessions 外的后端 API 一律 404（家庭读不到 ⇒ 首屏不设成员关卡）。
 *  必须按路径前缀判定，不能用「两段星号 + /api/ + 两段星号」那种通配——
 *  它会把 vite 的源码模块 /src/api/client.ts 也拦下，模块链断掉整页白屏（实测踩过）。 */
async function mountApi(page: Page, frames: Frame[]): Promise<void> {
  await page.route('**/*', async (route) => {
    const req = route.request()
    const url = new URL(req.url())
    const path = url.pathname
    if (url.host === 'e2e.example') {
      // mock 成品图：返回 1x1 透明 PNG，保证 img 元素可见。
      await route.fulfill({
        status: 200,
        headers: { 'content-type': 'image/png' },
        body: Buffer.from(
          'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==',
          'base64',
        ),
      })
      return
    }
    if (!path.startsWith('/api/')) return route.fallback()
    if (path === '/api/chat' && req.method() === 'POST') {
      await route.fulfill({
        status: 200,
        headers: { 'content-type': 'text/event-stream' },
        body: frames.map((f) => `data: ${JSON.stringify(f)}\n\n`).join(''),
      })
      return
    }
    if (path === '/api/sessions') {
      const body =
        req.method() === 'POST'
          ? { session: { session_id: 'e2e-session', messages: [] } }
          : { sessions: [] }
      await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) })
      return
    }
    await route.fulfill({
      status: 404,
      contentType: 'application/json',
      body: JSON.stringify({ detail: 'e2e mock: not available' }),
    })
  })
}

async function ask(page: Page, message: string): Promise<void> {
  await page.goto('/next.html')
  await expect(page.locator('.ask-input')).toBeVisible({ timeout: 15_000 })
  await page.locator('.ask-input').fill(message)
  await page.locator('.ask-go').click()
}

test('候选轮：出编号候选卡，不出单菜卡片与成品图', async ({ page }) => {
  await mountApi(page, [
    { status: 'working' },
    { token: '今晚给你三个候选：\n\n' },
    { token: '1. 清蒸鲈鱼 —— 低脂高蛋白，清蒸不占手\n' },
    { token: '2. 番茄炒蛋 —— 快手家常，配饭稳\n' },
    { token: '3. 蒜蓉西兰花 —— 清爽少油\n' },
    { token: '\n回复序号就行，我再把这一道的完整做法给你。' },
    { finish: true, session_id: 'e2e-session', record_id: 1 },
  ])
  await ask(page, '推荐几道清淡的家常菜')

  await expect(page.locator('.cand-card')).toHaveCount(3)
  await expect(page.locator('.cand-name').first()).toContainText('清蒸鲈鱼')
  await expect(page.locator('.cand-pick').first()).toBeVisible()
  await expect(page.locator('.dish-hero')).toHaveCount(0)
  await expect(page.locator('.steps')).toHaveCount(0)
})

test('选定轮：出单菜卡片，完整 opening 不被短确认语替换', async ({ page }) => {
  const opening =
    '好，就做清蒸鲈鱼。这道菜低脂高蛋白，蒸制不上火，做法照下面一步步来就行，全程不超过二十分钟。'
  await mountApi(page, [
    { status: 'working' },
    { token: '好，就做清蒸鲈鱼。' },
    { structuring: true },
    {
      answer: {
        opening,
        recipes: [
          {
            name: '清蒸鲈鱼',
            intro: '低脂高蛋白的家常清蒸做法',
            difficulty: 1,
            nutrition: 2,
            seasonings: [{ name: '蒸鱼豉油', amount: '2勺' }],
            steps: ['鲈鱼洗净打花刀，抹少许盐', '水开后上锅蒸8分钟', '出锅淋热油与蒸鱼豉油'],
            image_url: null,
            image_ai_generated: false,
          },
        ],
        chef_tip: '蒸的时候在鱼身下垫两根筷子，受热更均匀。',
        image_requested: true,
      },
    },
    { finish: true, session_id: 'e2e-session', record_id: 2 },
  ])
  await ask(page, '第1个')

  await expect(page.locator('.dish-name').first()).toHaveText('清蒸鲈鱼')
  await expect(page.locator('.fold')).toHaveCount(1)
  await page.locator('.fold summary').click()
  await expect(page.locator('.fold')).toContainText('全程不超过二十分钟')
  await expect(page.getByText('出锅淋热油与蒸鱼豉油')).toBeVisible()
})

test('健康拒绝轮：保留解释与安全替代，不出候选与卡片', async ({ page }) => {
  await mountApi(page, [
    { status: 'working' },
    {
      token:
        '这个先拦一下：小美在孕期，这道醉虾含酒精，孕期不能碰，我不能推荐。\n\n' +
        '换成安全的替代：清蒸鲈鱼或番茄炒蛋都合适，回复序号就给你完整做法。',
    },
    { finish: true, session_id: 'e2e-session', record_id: 3 },
  ])
  await ask(page, '做个醉虾')

  await expect(page.locator('.prose').first()).toContainText('孕期不能碰')
  await expect(page.locator('.prose').first()).toContainText('清蒸鲈鱼')
  await expect(page.locator('.cand-card')).toHaveCount(0)
  await expect(page.locator('.dish-hero')).toHaveCount(0)
})

test('普通追问轮：纯散文，不误触发候选/卡片/成品图', async ({ page }) => {
  await mountApi(page, [
    { status: 'working' },
    { token: '盖盘子是为了防止水汽滴回盘中冲淡味道，出锅前再淋热油即可。' },
    { finish: true, session_id: 'e2e-session', record_id: 4 },
  ])
  await ask(page, '清蒸鲈鱼为什么要盖盘子')

  await expect(page.locator('.prose').first()).toContainText('防止水汽')
  await expect(page.locator('.cand-card')).toHaveCount(0)
  await expect(page.locator('.dish-hero')).toHaveCount(0)
  await expect(page.locator('.steps')).toHaveCount(0)
})

test('图片触发轮：卡片与成品图一起出现', async ({ page }) => {
  await mountApi(page, [
    { status: 'working' },
    { token: '好，就按上一轮的方案来。' },
    { structuring: true },
    {
      answer: {
        opening: '已为「清蒸鲈鱼」补上配图，做法与上一轮一致。',
        recipes: [
          {
            name: '清蒸鲈鱼',
            intro: '低脂高蛋白的家常清蒸做法',
            difficulty: 1,
            nutrition: 2,
            seasonings: [],
            steps: ['鲈鱼洗净打花刀，抹少许盐', '水开后上锅蒸8分钟'],
            // 真实后端 _fill_images 会把图写进 recipes[index]（DishFigure 只读这里），
            // image 事件只是把同一张图推给前端做实时贴图，两处指向同一张。
            image_url: 'https://e2e.example/dish.png',
            image_ai_generated: false,
          },
        ],
        image_requested: true,
        image_url: 'https://e2e.example/dish.png',
      },
    },
    { finish: true, session_id: 'e2e-session', record_id: 5 },
    { image: { index: 0, url: 'https://e2e.example/dish.png', ai_generated: false, note: '' } },
  ])
  await ask(page, '看看清蒸鲈鱼的成品图')

  await expect(page.locator('.dish-name').first()).toHaveText('清蒸鲈鱼')
  await expect(page.locator('img[src="https://e2e.example/dish.png"]').first()).toBeVisible()
})