import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const mockApi = vi.hoisted(() => ({
  getAuthState: vi.fn(() => 'authenticated'),
  bootstrapAuth: vi.fn().mockResolvedValue(undefined),
  onAuthChange: vi.fn(() => () => undefined),
  logout: vi.fn().mockResolvedValue(undefined),
  getStockOverview: vi.fn(),
  getStockKline: vi.fn().mockResolvedValue([]),
  getApiErrorMessage: vi.fn((error: unknown) =>
    error instanceof Error ? error.message : '请求失败',
  ),
}))

vi.mock('../../services/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../services/api')>()
  return { ...actual, ...mockApi }
})

vi.mock('../../services/paper', () => ({
  paperApi: {
    getSummary: vi.fn(),
    getPositions: vi.fn(),
    getBuyQuote: vi.fn(),
    getOrders: vi.fn(),
    getRecords: vi.fn(),
    getRiskSettings: vi.fn(),
    saveRiskSetting: vi.fn(),
    setMode: vi.fn(),
    setTradingState: vi.fn(),
    previewOrder: vi.fn(),
    confirmOrder: vi.fn(),
    cancelOrder: vi.fn(),
  },
  getHistoricalCompanyActions: vi.fn(),
  invalidatePaperState: vi.fn().mockResolvedValue(undefined),
}))

vi.mock('../../services/agentRuns', () => ({
  getAlerts: vi.fn().mockResolvedValue({ alerts: [] }),
}))

vi.mock('../../services/jobs', () => ({
  getJobMetrics: vi.fn().mockResolvedValue({ counters: [] }),
}))

vi.mock('../../hooks/useRealtimeKline', () => ({
  useRealtimeKline: () => ({
    data: [],
    loading: false,
    error: null,
    connected: false,
    fallback: false,
    freshness: { stale: false },
  }),
}))

vi.mock('../../components/charts/LazyECharts', () => ({
  LazyECharts: ({ option }: { option: Record<string, unknown> }) => (
    <div data-testid="lazy-chart-option">{JSON.stringify(option)}</div>
  ),
}))

vi.mock('../../components/ShellNavigation', () => ({
  ShellNavigation: ({
    groups,
  }: {
    groups: Array<{ items: Array<{ key: string; label: string }> }>
  }) => (
    <nav aria-label="主导航">
      {groups
        .flatMap((group) => group.items)
        .map((item) => (
          <a key={item.key} href={item.key}>
            {item.label}
          </a>
        ))}
    </nav>
  ),
}))

vi.mock('../../components/StockSearch', () => ({ default: () => null }))
vi.mock('../../components/settings/AiSettingsModal', () => ({ default: () => null }))
vi.mock('../../components/research/ResearchCopilot', () => ({
  ResearchCopilot: () => null,
}))

import App from '../../App'
import PaperTrading from '../PaperTrading'
import StockChart from '../StockChart'
import { getHistoricalCompanyActions, paperApi } from '../../services/paper'
import type {
  EquityPointView,
  OrderView,
  PaperCorporateActionRecord,
  PaperOrderPage,
  PaperPositionView,
  PaperRecordPage,
  PaperSummaryView,
} from '../../types/paper'

const position: PaperPositionView = {
  stock_code: 'sh.600000',
  listed_quantity: 1000,
  pending_quantity: 300,
  economic_quantity: 1300,
  sellable_quantity: 0,
  reserved_quantity: 0,
  total_cost: '10000.0000',
  avg_cost: '7.6923',
  market_value: '12500.0000',
  valuation_price: '9.6154',
  valuation_at: '2026-11-17T02:30:00+00:00',
  gross_unrealized_pnl: '2500.0000',
  missing_price_reason: null,
  stop_loss_pct: '0.0500',
}

function summary(overrides: Partial<PaperSummaryView> = {}): PaperSummaryView {
  return {
    account_id: 'default',
    execution_mode: 'intraday_snapshot',
    paused: false,
    blockers: [],
    settings_version: 4,
    matching_model: 'snapshot-limit-v1',
    tax_disclosure: '红利差异税按首版税务假设展示；实际费用以服务端费用版本为准。',
    engine: {
      leader: true,
      last_received_at: '2026-11-17T02:30:01+00:00',
      last_success_at: '2026-11-17T02:30:02+00:00',
      market_times: {},
      anomalies: [],
      recovery_required: false,
      accounting_blockers: [],
      skipped: {},
      skip_reasons: [],
    },
    cash: '1000000.0000',
    available_cash: '990000.0000',
    reserved_cash: '10000.0000',
    initial_cash: '1000000.0000',
    receivable: '250.0000',
    market_value: '12500.0000',
    total_equity: '1012750.0000',
    net_pnl: '12750.0000',
    position_pnl: '2500.0000',
    cumulative_fees: '15.0000',
    dividend_income: '250.0000',
    positions: [position],
    complete: true,
    valuation_at: '2026-11-17T02:30:00+00:00',
    missing_reason: null,
    last_complete_equity: '1012750.0000',
    last_complete_at: '2026-11-17T02:30:00+00:00',
    benchmark_available: true,
    benchmark_equity: '1000000.0000',
    benchmark_at: '2026-11-17T02:30:00+00:00',
    daily_pnl: '12750.0000',
    daily_return: '0.0127',
    daily_pnl_reason: null,
    ...overrides,
  }
}

const order: OrderView = {
  order_id: 'order-9',
  source: 'agent',
  execution_mode: 'intraday_snapshot',
  status: 'open',
  stock_code: 'sh.600000',
  side: 'buy',
  quantity: 1000,
  limit_price: '10.5000',
  valid_until: '2026-11-17T07:00:00+00:00',
  economic_fingerprint: 'fp-1',
  authorization_id: 3,
  risk_check_id: 4,
  quote_evidence_id: 5,
  run_id: 'run-1',
  approval_id: 11,
  risk_artifact_id: 7,
  target_trade_date: null,
  trigger_note: null,
  created_at: '2026-11-17T02:00:00+00:00',
  activated_at: '2026-11-17T02:01:00+00:00',
  expires_at: '2026-11-17T07:00:00+00:00',
}

function equityPoint(overrides: Partial<EquityPointView> = {}): EquityPointView {
  return {
    observed_at: '2026-11-17T02:30:00+00:00',
    kind: 'intraday',
    total_equity: '1012750.0000',
    complete: true,
    valuation_source: 'quote',
    missing_reason: null,
    cash: '1000000.0000',
    receivable: '250.0000',
    market_value: '12500.0000',
    valuation_at: '2026-11-17T02:30:00+00:00',
    daily_pnl: '12750.0000',
    daily_return: '0.0127',
    daily_return_reason: null,
    ...overrides,
  }
}

const corporateAction: PaperCorporateActionRecord = {
  id: 1,
  business_key: 'sh.600000:dividend:2026',
  stock_code: 'sh.600000',
  action_type: 'cash_dividend',
  record_date: '2026-11-10',
  ex_date: '2026-11-11',
  pay_date: '2026-11-20',
  listing_date: '2026-11-25',
  cash_per_share: '0.2500',
  bonus_ratio: '0.3000',
  eligible_quantity: 1000,
  receivable_cash: '250.0000',
  pending_shares: 300,
  tax_rate: '0.2000',
  implemented: false,
  status: 'pending_listing',
  source_id: 'corporate-actions:v1',
  vendor: 'metadata',
  observed_at: '2026-11-10T00:00:00+00:00',
  unresolved_reason: 'listing_date_unverified',
}

function page<T extends keyof PaperRecordPage>(
  key: T,
  rows: NonNullable<PaperRecordPage[T]>,
): PaperRecordPage {
  return { [key]: rows, next_cursor: null } as PaperRecordPage
}

function newClient(): QueryClient {
  return new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity } },
  })
}

function renderPage(path = '/paper') {
  const client = newClient()
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/paper" element={<PaperTrading />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

function renderApp(path = '/paper') {
  const client = newClient()
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <App />
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

function renderStockChart(code = 'sh.600000') {
  const client = newClient()
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[`/stocks/${code}`]}>
        <Routes>
          <Route path="/stocks/:code" element={<StockChart />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

beforeEach(() => {
  vi.mocked(paperApi.getSummary).mockReset().mockResolvedValue(summary())
  vi.mocked(paperApi.getBuyQuote)
    .mockReset()
    .mockImplementation(async (code) => ({
      stock_code: code,
      stock_name: '浦发银行',
      last_price: null,
      change_percent: null,
      market_at: null,
      usable_until: null,
      reason: 'quote_missing',
    }))
  vi.mocked(paperApi.getPositions)
    .mockReset()
    .mockResolvedValue({ positions: [position] })
  vi.mocked(paperApi.getOrders)
    .mockReset()
    .mockResolvedValue({
      orders: [order],
      next_cursor: null,
    } satisfies PaperOrderPage)
  vi.mocked(paperApi.getRecords)
    .mockReset()
    .mockImplementation((kind) => {
      if (kind === 'equity') return Promise.resolve(page('points', [equityPoint()]))
      if (kind === 'corporate-actions') {
        return Promise.resolve(page('corporate_actions', [corporateAction]))
      }
      if (kind === 'fills') return Promise.resolve(page('fills', []))
      if (kind === 'cash-events') return Promise.resolve(page('cash_events', []))
      return Promise.resolve({ next_cursor: null })
    })
  vi.mocked(paperApi.getRiskSettings)
    .mockReset()
    .mockResolvedValue({ version: 4, stops: { 'sh.600000': '0.0500' } })
  vi.mocked(paperApi.setMode).mockReset().mockResolvedValue({
    execution_mode: 'daily_open',
    paused: false,
    revision: 9,
    blockers: [],
  })
  vi.mocked(paperApi.setTradingState).mockReset().mockResolvedValue({
    execution_mode: 'intraday_snapshot',
    paused: true,
    revision: 10,
    blockers: [],
  })
  vi.mocked(getHistoricalCompanyActions).mockReset().mockReturnValue(null)
  vi.mocked(paperApi.saveRiskSetting).mockReset()
  vi.mocked(paperApi.previewOrder).mockReset()
  vi.mocked(paperApi.confirmOrder).mockReset()
  vi.mocked(paperApi.cancelOrder).mockReset()
  mockApi.getStockOverview.mockReset().mockResolvedValue({
    stock: { code: 'sh.600000', name: '浦发银行' },
    quote: null,
    watchlisted: false,
  })
})

afterEach(() => {
  vi.clearAllMocks()
})

describe('PaperTrading route and overview', () => {
  it('test_paper_route_shows_account_and_record_tabs', async () => {
    renderApp('/paper')

    expect(
      await screen.findByRole('heading', { level: 1, name: '模拟盘' }),
    ).toBeInTheDocument()
    expect(
      screen.getAllByRole('link', { name: /模拟盘/ }).length,
    ).toBeGreaterThanOrEqual(1)

    expect(await screen.findByText('总权益')).toBeInTheDocument()
    expect(screen.getByText('可用资金')).toBeInTheDocument()
    expect(screen.getByText('冻结资金')).toBeInTheDocument()
    expect(screen.getByText('累计费用')).toBeInTheDocument()
    expect(screen.getByRole('region', { name: '权益曲线' })).toBeInTheDocument()

    for (const name of ['持仓', '委托', '成交', '资金', '公司行为']) {
      expect(screen.getByRole('tab', { name })).toBeInTheDocument()
    }
  })

  it('test_unknown_valuation_and_baseline_are_not_zero_return', async () => {
    vi.mocked(paperApi.getSummary).mockResolvedValue(
      summary({
        complete: false,
        total_equity: null,
        market_value: null,
        net_pnl: null,
        valuation_at: null,
        missing_reason: 'quote_missing:sh.600000',
        benchmark_available: false,
        benchmark_equity: null,
        benchmark_at: null,
        daily_pnl: null,
        daily_return: null,
        daily_pnl_reason: 'benchmark_missing',
      }),
    )
    vi.mocked(paperApi.getRecords).mockImplementation((kind) =>
      kind === 'equity'
        ? Promise.resolve(
            page('points', [
              equityPoint({
                total_equity: '1012750.0000',
                complete: false,
                missing_reason: 'quote_missing:sh.600000',
                valuation_at: null,
                daily_pnl: null,
                daily_return: null,
                daily_return_reason: 'valuation_incomplete',
              }),
            ]),
          )
        : Promise.resolve({ next_cursor: null }),
    )

    renderPage()

    expect(await screen.findByText(/估值不完整/)).toBeInTheDocument()
    expect(screen.getByText(/quote_missing:sh\.600000/)).toBeInTheDocument()
    expect(screen.getByText(/benchmark_missing/)).toBeInTheDocument()
    expect(screen.queryByText('0.00%')).not.toBeInTheDocument()
    expect(screen.queryByText('+0.00%')).not.toBeInTheDocument()
    // Only an incomplete valuation needs the last verified complete pair.
    expect(screen.getByText('上次完整权益')).toBeInTheDocument()
    expect(screen.getByText('上次完整时间')).toBeInTheDocument()
  })

  it('test_complete_valuation_does_not_repeat_last_complete_metrics', async () => {
    renderPage()

    expect(await screen.findByText('撮合模型：snapshot-limit-v1')).toBeInTheDocument()
    expect(screen.queryByText('上次完整权益')).not.toBeInTheDocument()
    expect(screen.queryByText('上次完整时间')).not.toBeInTheDocument()
  })

  it('test_stock_entry_reuses_order_drawer_without_auto_submission', async () => {
    const user = userEvent.setup()
    renderStockChart('sh.600000')

    await user.click(await screen.findByRole('button', { name: /模拟交易/ }))

    expect(await screen.findByText('模拟买入委托 · sh.600000')).toBeInTheDocument()
    expect(paperApi.previewOrder).not.toHaveBeenCalled()
    expect(paperApi.confirmOrder).not.toHaveBeenCalled()
  })

  it('test_company_and_tax_disclosures_visible', async () => {
    const user = userEvent.setup()
    renderPage()
    await user.click(await screen.findByRole('tab', { name: '公司行为' }))

    expect((await screen.findAllByText('应收红利')).length).toBeGreaterThanOrEqual(1)
    expect(screen.getAllByText('250.00').length).toBeGreaterThanOrEqual(1)
    expect(screen.getByText('300')).toBeInTheDocument()
    expect(screen.getByText('2026-11-20')).toBeInTheDocument()
    expect(screen.getByText('2026-11-25')).toBeInTheDocument()
    expect(screen.getByText('0.2000')).toBeInTheDocument()
    expect(screen.getByText('listing_date_unverified')).toBeInTheDocument()
    expect(
      screen.getByText('红利差异税按首版税务假设展示；实际费用以服务端费用版本为准。'),
    ).toBeInTheDocument()
  })

  it('test_pending_shares_are_not_sellable', async () => {
    renderPage()

    const row = (await screen.findByText('sh.600000')).closest('tr')
    expect(row).not.toBeNull()
    expect(within(row as HTMLElement).getByText('300（不可卖出）')).toBeInTheDocument()
    expect(screen.getByText('待上市股份不可卖出')).toBeInTheDocument()
  })

  it('test_external_url_only_focuses_order', async () => {
    renderPage('/paper?order_id=order-9')

    expect(await screen.findByText('已定位订单 order-9')).toBeInTheDocument()
    expect(screen.getByRole('tab', { name: '委托' })).toHaveAttribute(
      'aria-selected',
      'true',
    )
    expect(paperApi.getOrders).toHaveBeenCalledWith(
      expect.objectContaining({ order_id: 'order-9', limit: 50 }),
    )
    expect(paperApi.previewOrder).not.toHaveBeenCalled()
    expect(paperApi.confirmOrder).not.toHaveBeenCalled()
    expect(paperApi.setMode).not.toHaveBeenCalled()
    expect(paperApi.setTradingState).not.toHaveBeenCalled()
  })

  it('test_stock_code_url_prefills_without_submission', async () => {
    renderPage('/paper?stock_code=sh.600000')

    expect(await screen.findByText('模拟买入委托 · sh.600000')).toBeInTheDocument()
    expect(paperApi.previewOrder).not.toHaveBeenCalled()
    expect(paperApi.confirmOrder).not.toHaveBeenCalled()
  })

  it('test_sell_entry_opens_sell_drawer_and_submits_sell_intent', async () => {
    const user = userEvent.setup()
    vi.mocked(paperApi.previewOrder).mockResolvedValue({
      preview_id: 'preview-sell',
      expires_at: new Date(Date.now() + 60_000).toISOString(),
      economic_fingerprint: 'fp-sell',
      account_revision: 1,
      risk_settings_version: 4,
      risk: {
        allowed: true,
        estimated_fees: { total: '10.0000' },
        sellable_shares: 1000,
      },
    })
    vi.mocked(paperApi.confirmOrder).mockResolvedValue({
      ...order,
      order_id: 'sell-1',
      side: 'sell',
      status: 'open',
    })
    renderPage()

    await user.click(screen.getByRole('button', { name: '模拟卖出' }))

    expect(await screen.findByText('模拟卖出委托')).toBeInTheDocument()
    expect(screen.getByRole('radio', { name: '卖出' })).toBeChecked()

    await user.type(screen.getByRole('textbox', { name: '证券代码' }), 'sh.600000')
    await user.type(screen.getByRole('spinbutton', { name: '数量（股）' }), '1000')
    await user.type(screen.getByRole('spinbutton', { name: '限价（元）' }), '10.5')
    await user.click(screen.getByRole('button', { name: '预检' }))

    const confirm = await screen.findByRole('button', { name: '确认模拟卖出' })
    await waitFor(() => expect(confirm).toBeEnabled())
    await user.click(confirm)

    await waitFor(() => expect(paperApi.confirmOrder).toHaveBeenCalled())
    const [payload] = vi.mocked(paperApi.confirmOrder).mock.calls[0]
    expect(payload.intent.side).toBe('sell')
    expect(payload.preview_id).toBe('preview-sell')
  })

  it('test_equity_failure_shows_error_not_empty_state', async () => {
    vi.mocked(paperApi.getRecords).mockImplementation((kind) =>
      kind === 'equity'
        ? Promise.reject(new Error('权益接口 503'))
        : Promise.resolve({ next_cursor: null }),
    )
    renderPage()

    expect(await screen.findByText('权益读取失败')).toBeInTheDocument()
    expect(screen.getByText('权益接口 503')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /重\s*试/ })).toBeInTheDocument()
    expect(screen.queryByText('暂无权益观测')).not.toBeInTheDocument()
  })

  it('test_mode_switch_uses_real_api_and_reports_blockers', async () => {
    const user = userEvent.setup()
    const blocker = 'mode_switch_blocked:in_flight_orders:po-1:open'
    vi.mocked(paperApi.setMode).mockRejectedValueOnce(
      Object.assign(new Error(blocker), {
        response: {
          status: 409,
          data: { error: { code: 'paper_mode_conflict', message: blocker } },
        },
      }),
    )
    renderPage()

    await user.click(await screen.findByText('日线开盘'))
    await user.click(screen.getByRole('button', { name: '切换执行模式' }))

    await waitFor(() => expect(paperApi.setMode).toHaveBeenCalledWith('daily_open'))
    // The server's concrete blocker (order id) must survive localization.
    const blockerText = await screen.findByText(/po-1/)
    expect(blockerText.textContent).toContain('在途')
    expect(blockerText.textContent).not.toContain('刷新后重试')
    expect(paperApi.cancelOrder).not.toHaveBeenCalled()
  })
})

describe('PaperTrading historical company-action acknowledgment', () => {
  it('test_first_intraday_enable_requires_explicit_acknowledgment', async () => {
    const user = userEvent.setup()
    vi.mocked(paperApi.getSummary).mockResolvedValue(
      summary({ execution_mode: 'daily_open' }),
    )
    const pendingHistorical = [
      {
        stock_code: 'sh.600000',
        record_date: '2026-10-01',
        ex_date: '2026-10-02',
        action_type: 'cash_dividend',
        business_key: 'hist-1',
      },
    ]
    vi.mocked(getHistoricalCompanyActions)
      .mockReturnValueOnce(pendingHistorical)
      .mockReturnValue(null)
    vi.mocked(paperApi.setMode)
      .mockRejectedValueOnce(new Error('409 historical_company_actions_required'))
      .mockResolvedValueOnce({
        execution_mode: 'intraday_snapshot',
        paused: false,
        revision: 11,
        blockers: [],
      })

    renderPage()
    await user.click(await screen.findByText('盘中快照'))
    await user.click(screen.getByRole('button', { name: '切换执行模式' }))

    expect(
      await screen.findByText('首次启用盘中需要确认历史公司行为'),
    ).toBeInTheDocument()
    expect(
      screen.getByText(/sh\.600000 · cash_dividend · 登记日 2026-10-01/),
    ).toBeInTheDocument()

    await user.click(
      screen.getByRole('button', { name: '确认并启用（历史公司行为不补记）' }),
    )
    await waitFor(() =>
      expect(paperApi.setMode).toHaveBeenLastCalledWith('intraday_snapshot', {
        acknowledgeHistoricalCompanyActions: true,
      }),
    )
    expect(
      screen.queryByText('首次启用盘中需要确认历史公司行为'),
    ).not.toBeInTheDocument()
  })
})
