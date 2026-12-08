import { expect, test } from '@playwright/test'
import {
  AGENT_ORDER_ID,
  MANUAL_ORDER_ID,
  PAPER_CODE,
  mockPaperTradingApi,
} from './fixtures/paperTrading'

/**
 * Browser acceptance for the intraday paper-trading closure.
 *
 * Values come from the stateful HTTP fixture, whose amounts are hand-computed
 * with the backend formulas (listed + pending valuation, cash + receivable +
 * market value) and are not captured server responses.  No test contacts a
 * market provider, a real trading session or a paid LLM.  These are
 * mock-browser checks, not live-market integration.
 */

test('manual confirmation and cancel update freeze and order status', async ({
  page,
}) => {
  const state = await mockPaperTradingApi(page)
  await page.goto(`/paper?stock_code=${PAPER_CODE}`)

  await expect(page.getByRole('heading', { level: 1, name: '模拟盘' })).toBeVisible()
  // The summary valuation is internally closed: 240 economic shares × 9.90 =
  // 2,376.00 market value and 998,014.9802 cash + 20.00 receivable + 2,376.00.
  expect(state.summary.market_value).toBe('2376.0000')
  expect(state.summary.total_equity).toBe('1000410.9802')
  const overview = page.getByRole('region', { name: '账户概览' })
  const positions = page.getByRole('region', { name: '持仓记录' })
  await expect(
    overview
      .locator('.paper-metric')
      .filter({ hasText: '总权益' })
      .getByText('1000410.98', { exact: true }),
  ).toBeVisible()
  await expect(
    positions
      .getByRole('row')
      .filter({ hasText: PAPER_CODE })
      .getByText('2376.00', { exact: true }),
  ).toBeVisible()
  const drawer = page.getByRole('dialog')
  await expect(drawer).toBeVisible()
  await expect(drawer.getByText(`浦发银行 · ${PAPER_CODE}`)).toBeVisible()
  await expect(drawer.getByLabel('限价（元）')).toHaveValue('10')
  expect(state.requests.preview).toBe(0)

  await drawer.getByLabel('数量（股）').fill('100')
  await expect(drawer.getByText('1000.00', { exact: true })).toBeVisible()
  await drawer.getByRole('button', { name: '预检' }).click()

  await expect(drawer.getByText('预计费用合计')).toBeVisible()
  await expect(drawer.getByText('5.01', { exact: true })).toBeVisible()
  await expect(drawer.getByText(/snapshot-limit-v1/)).toBeVisible()
  await expect(drawer.getByText(/未模拟红利差异税/)).toBeVisible()
  expect(state.requests.preview).toBe(1)
  expect(state.requests.confirm).toBe(0)

  await drawer.getByRole('button', { name: '确认模拟买入' }).click()
  await expect(drawer.getByText(`委托已报：${MANUAL_ORDER_ID}`)).toBeVisible()
  expect(state.requests.confirm).toBe(1)
  await expect(page).toHaveURL(new RegExp(`order_id=${MANUAL_ORDER_ID}`))
  await expect(page.getByText('冻结资金')).toBeVisible()
  await expect(page.getByText('1005.01', { exact: true })).toBeVisible()

  await drawer.locator('.ant-drawer-close').click()
  await expect(drawer).toBeHidden()
  const row = page.locator('tr', { hasText: MANUAL_ORDER_ID })
  await expect(row).toBeVisible()
  await row.getByRole('button', { name: /撤\s*单/ }).click()

  await expect(page.getByText(`已提交撤单：${MANUAL_ORDER_ID}`)).toBeVisible()
  await expect.poll(() => state.requests.cancel).toBe(1)
  await expect
    .poll(
      () => state.orders.find((order) => order.order_id === MANUAL_ORDER_ID)?.status,
    )
    .toBe('cancelled')
  await expect(row.getByRole('button', { name: /撤\s*单/ })).toHaveCount(0)
  await expect(
    overview
      .locator('.paper-metric')
      .filter({ hasText: '冻结资金' })
      .getByText('0.00', { exact: true }),
  ).toBeVisible()
})

test('buy drawer searches by stock name and code and replaces the previous limit', async ({
  page,
}, testInfo) => {
  const state = await mockPaperTradingApi(page)
  await page.goto('/paper')
  await page.getByRole('button', { name: '模拟买入' }).click()
  const drawer = page.getByRole('dialog')
  const search = drawer.getByRole('combobox', { name: '证券代码' })
  await search.fill('浦发')
  await page.getByText('sh.600000 - 浦发银行', { exact: true }).click()
  await expect(drawer.getByLabel('限价（元）')).toHaveValue('10')
  await drawer.getByLabel('限价（元）').fill('9.8')
  await drawer.getByLabel('数量（股）').fill('100')
  await search.fill('000002')
  await page.getByText('sz.000002 - 万科A', { exact: true }).click()
  await expect(drawer.getByText('万科A · sz.000002')).toBeVisible()
  await expect(drawer.getByText('-1.50%', { exact: true })).toBeVisible()
  await expect(drawer.getByLabel('限价（元）')).toHaveValue('7.1')
  await expect(drawer.getByLabel('数量（股）')).toHaveValue('')
  expect(state.requests.preview).toBe(0)
  expect(state.requests.confirm).toBe(0)
  for (const width of [1440, 768, 390]) {
    await page.setViewportSize({ width, height: 900 })
    await expect(drawer.getByRole('button', { name: '预检' })).toBeVisible()
    await drawer.screenshot({ path: testInfo.outputPath(`buy-drawer-${width}.png`) })
  }
})

test('agent approval updates the linked account and order record', async ({ page }) => {
  const state = await mockPaperTradingApi(page)
  await page.goto('/workspace?run_id=run-paper&panel=risk')

  await expect(
    page.getByRole('heading', { level: 1, name: 'Agent 工作台' }),
  ).toBeVisible()
  await expect(page.getByText('buy 100 股 sh.600000 限价 10.0000')).toBeVisible()
  await expect(page.getByText('Agent 提议')).toBeVisible()
  const approvalCard = page.locator('.agent-approval-card')
  await expect(approvalCard.getByText('盘中快照限价单', { exact: true })).toBeVisible()
  await expect(page.getByText(/北京时间/)).toHaveCount(1)
  await expect(page.getByText(/北京时间/)).toContainText('15:00')
  await expect(page.getByText('2026-11-17T07:00:00+00:00')).toHaveCount(0)

  await page.getByRole('button', { name: /批准（仅模拟盘）/ }).click()
  await expect(page.getByText('审批结果已由服务端确认并刷新模拟盘。')).toBeVisible()
  expect(state.requests.decisions).toBe(1)

  await page.getByRole('link', { name: `查看订单 ${AGENT_ORDER_ID}` }).click()
  await expect(page).toHaveURL(new RegExp(`/paper\\?order_id=${AGENT_ORDER_ID}`))
  await expect(page.getByText(`已定位订单 ${AGENT_ORDER_ID}`)).toBeVisible()
  await expect(page.getByText('1005.01', { exact: true })).toBeVisible()
  const row = page.locator('tr', { hasText: AGENT_ORDER_ID })
  await expect(row).toContainText('open')
  await expect.poll(() => state.summary.reserved_cash).toBe('1005.0100')
})

test('paper records can review an Agent order from the paper page', async ({
  page,
}) => {
  const state = await mockPaperTradingApi(page)
  await page.goto(`/paper?order_id=${AGENT_ORDER_ID}`)
  await page.getByRole('button', { name: '查看审批' }).click()
  const dialog = page.getByRole('dialog', { name: '审批模拟委托' })
  await expect(dialog.getByText('buy 100 股 sh.600000 限价 10.0000')).toBeVisible()
  expect(state.requests.decisions).toBe(0)
  await dialog.getByRole('button', { name: '批准（仅模拟盘）' }).click()
  await expect(dialog.getByText('审批结果已由服务端确认并刷新模拟盘。')).toBeVisible()
  expect(state.requests.decisions).toBe(1)
  await expect(page.locator(`tr[data-row-key="${AGENT_ORDER_ID}"]`)).toContainText(
    'open',
  )
})

test('shows comparable returns and allows reading risk alerts', async ({
  page,
}, testInfo) => {
  await mockPaperTradingApi(page)
  await page.route('**/api/v1/paper/performance?*', (route) =>
    route.fulfill({
      json: {
        start_date: '2026-11-16',
        end_date: '2026-11-18',
        benchmark_code: 'sh.000300',
        portfolio_return: 0.03,
        benchmark_return: 0.05,
        excess_return: -0.02,
        max_drawdown: 0,
        beta: null,
        exposure_effect: null,
        residual_effect: null,
        fees: '10.1234',
        close_count: 2,
        missing_close_count: 1,
        points: [
          { date: '2026-11-16', portfolio_return: 0, benchmark_return: 0 },
          { date: '2026-11-17', portfolio_return: null, benchmark_return: 0.02 },
          { date: '2026-11-18', portfolio_return: 0.03, benchmark_return: 0.05 },
        ],
      },
    }),
  )
  let read = false
  await page.route('**/api/v1/paper/alerts', (route) =>
    route.fulfill({
      json: {
        alerts: [
          {
            id: 42,
            severity: 'warning',
            alert_type: 'cost_anomaly',
            message: '模拟交易费用超出阈值',
            is_read: read,
          },
        ],
      },
    }),
  )
  await page.route('**/api/v1/paper/alerts/42/read', (route) => {
    read = true
    return route.fulfill({ json: { ok: true } })
  })
  await page.goto('/paper')
  await page.getByRole('tab', { name: '收益与归因' }).click()
  await expect(page.getByText('-2.00 个百分点', { exact: true })).toBeVisible()
  await expect(page.getByText(/1 个已知收盘估值缺口/)).toBeVisible()
  await page.getByText('查看逐日数据').click()
  await expect(page.getByRole('row', { name: /2026-11-17/ })).toContainText('—')
  await page.getByText('查看逐日数据').click()
  const performance = page.getByRole('region', { name: '模拟盘收益与归因' })
  for (const width of [1440, 768, 390]) {
    await page.setViewportSize({ width, height: 900 })
    await performance.evaluate((element) => element.scrollIntoView({ block: 'center' }))
    await performance.screenshot({
      path: testInfo.outputPath(`performance-${width}.png`),
    })
  }
  await page.getByRole('button', { name: '更多', exact: true }).click()
  await page.getByRole('option', { name: '风险告警' }).click()
  await page.getByRole('checkbox', { name: /仅看未读/ }).check()
  await expect(page.getByText('模拟交易费用超出阈值')).toBeVisible()
  await page.getByRole('button', { name: '标记已读' }).click()
  await expect(page.getByText('最近告警中没有未读记录')).toBeVisible()
})

test('risk setting save surfaces a version conflict without overwriting', async ({
  page,
}) => {
  const state = await mockPaperTradingApi(page, { riskConflict: true })
  await page.goto('/paper')

  const positions = page.getByRole('region', { name: '持仓记录' })
  await expect(positions.getByRole('row').filter({ hasText: PAPER_CODE })).toBeVisible()
  await page.getByRole('button', { name: '查看风险设置' }).click()
  const drawer = page.getByRole('dialog')
  await expect(drawer).toBeVisible()
  await expect(drawer.getByLabel('止损距离（%）')).toHaveValue('5')

  await drawer.getByLabel('止损距离（%）').fill('6')
  await drawer.getByRole('button', { name: '保存风险设置' }).click()

  await expect(
    drawer.getByText('风险设置已被其他操作更新，已读取最新版本，请核对后再保存。'),
  ).toBeVisible()
  await expect(drawer.getByText('当前全账户设置版本：v5')).toBeVisible()
  expect(state.requests.riskSave).toBe(1)
  expect(state.riskSettings.stops[PAPER_CODE]).toBe('0.0500')
})

test('company-action blocker and incomplete valuation are disclosed', async ({
  page,
}) => {
  await mockPaperTradingApi(page, { companyBlocker: true })
  await page.goto('/paper')

  await expect(page.getByText('估值不完整')).toBeVisible()
  await expect(page.getByText('账户存在阻碍')).toBeVisible()
  await expect(
    page
      .getByRole('alert')
      .filter({ hasText: '账户存在阻碍' })
      .locator('.paper-blockers')
      .getByText('corporate_action_unresolved:sh.600000:listing_date_unverified', {
        exact: true,
      }),
  ).toBeVisible()
  await expect(
    page
      .getByRole('alert')
      .filter({ hasText: '估值不完整' })
      .getByText('missing_price:sh.600000'),
  ).toBeVisible()
  await expect(page.getByText('当日收益：valuation_incomplete')).toBeVisible()
  // A missing valuation is never rendered as a zero return.
  await expect(page.getByText('0.00%')).toHaveCount(0)

  await page.getByRole('tab', { name: '公司行为' }).click()
  const corporateActions = page.getByRole('region', { name: '公司行为记录' })
  await expect(
    corporateActions.getByText('扣交易费用、未模拟红利差异税', { exact: true }),
  ).toBeVisible()
  await expect(
    page.getByRole('cell', { name: 'listing_date_unverified' }),
  ).toBeVisible()
  await expect(page.getByText('2026-11-20')).toBeVisible()
  await expect(page.getByText('2026-11-25')).toBeVisible()
  await expect(
    page
      .getByRole('row', { name: /cash_dividend/ })
      .getByRole('cell', { name: '20.00', exact: true }),
  ).toBeVisible()
  await expect(
    page
      .getByRole('row', { name: /bonus/ })
      .getByRole('cell', { name: '40', exact: true }),
  ).toBeVisible()
})

test('hidden tab stops polling and refreshes immediately when visible', async ({
  page,
}) => {
  const state = await mockPaperTradingApi(page)
  await page.goto('/paper')
  await expect(page.getByRole('heading', { level: 1, name: '模拟盘' })).toBeVisible()
  // Focus the orders tab so both the summary and the orders queries poll.
  await page.getByRole('tab', { name: '委托' }).click()
  await expect.poll(() => state.requests.summary).toBeGreaterThan(0)
  await expect.poll(() => state.requests.orders).toBeGreaterThan(0)

  await page.evaluate(() => {
    Object.defineProperty(document, 'visibilityState', {
      configurable: true,
      get: () => 'hidden',
    })
    Object.defineProperty(document, 'hidden', {
      configurable: true,
      get: () => true,
    })
    document.dispatchEvent(new Event('visibilitychange'))
  })
  // Hide first, then give any already-dispatched poll time to land, and only
  // then snapshot: a tick that was in flight when the tab was hidden must not
  // be mistaken for counts taken before hiding.
  await page.waitForTimeout(3500)
  const summaryAfterHide = state.requests.summary
  const ordersAfterHide = state.requests.orders

  await page.waitForTimeout(3500)
  expect(state.requests.summary).toBe(summaryAfterHide)
  expect(state.requests.orders).toBe(ordersAfterHide)

  await page.evaluate(() => {
    Object.defineProperty(document, 'visibilityState', {
      configurable: true,
      get: () => 'visible',
    })
    Object.defineProperty(document, 'hidden', {
      configurable: true,
      get: () => false,
    })
    document.dispatchEvent(new Event('visibilitychange'))
  })
  await expect
    .poll(() => state.requests.summary, { timeout: 2500 })
    .toBeGreaterThan(summaryAfterHide)
  await expect
    .poll(() => state.requests.orders, { timeout: 2500 })
    .toBeGreaterThan(ordersAfterHide)
})

test('narrow screen drawer keeps inputs and confirmation reachable', async ({
  page,
}) => {
  await page.setViewportSize({ width: 390, height: 844 })
  await mockPaperTradingApi(page)
  await page.goto(`/paper?stock_code=${PAPER_CODE}`)

  const drawer = page.getByRole('dialog')
  await expect(drawer).toBeVisible()
  await expect(drawer.getByLabel('数量（股）')).toBeVisible()
  await expect(drawer.getByLabel('限价（元）')).toBeVisible()

  await drawer.getByLabel('数量（股）').fill('100')
  await drawer.getByLabel('限价（元）').fill('10.0000')
  await drawer.getByRole('button', { name: '预检' }).click()

  const confirm = drawer.getByRole('button', { name: '确认模拟买入' })
  await expect(confirm).toBeVisible()
  await confirm.scrollIntoViewIfNeeded()
  const box = await confirm.boundingBox()
  expect(box).not.toBeNull()
  expect(box!.x).toBeGreaterThanOrEqual(0)
  expect(box!.x + box!.width).toBeLessThanOrEqual(390)

  const geometry = await page.evaluate(() => ({
    width: innerWidth,
    scrollWidth: document.documentElement.scrollWidth,
  }))
  expect(geometry.scrollWidth).toBeLessThanOrEqual(geometry.width + 1)

  await drawer.locator('.ant-drawer-close').click()
  await expect(drawer).toBeHidden()

  // Tablet keeps the drawer usable and Escape closes it from inside the form.
  await page.setViewportSize({ width: 768, height: 1024 })
  await page.goto(`/paper?stock_code=${PAPER_CODE}`)
  const tabletDrawer = page.getByRole('dialog')
  await expect(tabletDrawer).toBeVisible()
  await tabletDrawer.getByLabel('数量（股）').fill('100')
  await page.keyboard.press('Escape')
  await expect(tabletDrawer).toBeHidden()
  const tabletGeometry = await page.evaluate(() => ({
    width: innerWidth,
    scrollWidth: document.documentElement.scrollWidth,
  }))
  expect(tabletGeometry.scrollWidth).toBeLessThanOrEqual(tabletGeometry.width + 1)

  await page.setViewportSize({ width: 1440, height: 900 })
  await expect(page.locator('body')).toBeVisible()
})
