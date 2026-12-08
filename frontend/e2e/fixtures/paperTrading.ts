import type { Page } from '@playwright/test'
import type { ApprovalRequest } from '../../src/types/agent'
import type {
  OrderView,
  PaperCorporateActionRecord,
  PaperPositionView,
  PaperSummaryView,
} from '../../src/types/paper'

/**
 * Deterministic, stateful mock of the paper/agent-run HTTP contract.
 *
 * The amounts are *hand-computed with the backend formulas* — they are not
 * captured from a server response.  A 200-share buy @ 9.90 costs 1,980.00;
 * `paper-fees-v1` charges 5.00 commission + 0.0198 transfer; 40 pending bonus
 * shares are valued together with the 200 listed shares; equity is
 * cash + receivable + market value.  The mock never fabricates a live quote:
 * the quote evidence is a fixed Tencent-shaped fixture and the test only
 * asserts what the UI receives from the server payload.
 */

export const PAPER_CODE = 'sh.600000'
export const PAPER_RUN = 'run-paper'
export const MANUAL_ORDER_ID = 'mo-e2e-1'
export const AGENT_ORDER_ID = 'po-agent-e2e'
export const APPROVAL_ID = 21

const DEADLINE = '2026-11-17T07:00:00+00:00' // 15:00 Asia/Shanghai
const OBSERVED = '2026-11-17T02:00:00+00:00'

export interface PaperMockOptions {
  /** Summary carries unresolved corporate action + incomplete valuation. */
  companyBlocker?: boolean
  /** The next risk-settings save returns a version conflict. */
  riskConflict?: boolean
}

export interface PaperMockState {
  summary: PaperSummaryView
  positions: PaperPositionView[]
  orders: OrderView[]
  corporateActions: PaperCorporateActionRecord[]
  riskSettings: { version: number; stops: Record<string, string> }
  approvals: ApprovalRequest[]
  requests: {
    summary: number
    orders: number
    preview: number
    confirm: number
    cancel: number
    riskSave: number
    decisions: number
  }
}

export function paperPosition(): PaperPositionView {
  return {
    stock_code: PAPER_CODE,
    listed_quantity: 200,
    pending_quantity: 40,
    economic_quantity: 240,
    sellable_quantity: 200,
    reserved_quantity: 0,
    total_cost: '1980.0000',
    // avg_cost = total_cost / (listed + pending) = 1980 / 240.
    avg_cost: '8.2500',
    // 240 economic shares × 9.90.
    market_value: '2376.0000',
    valuation_price: '9.9000',
    valuation_at: OBSERVED,
    gross_unrealized_pnl: '396.0000',
    missing_price_reason: null,
    stop_loss_pct: '0.0500',
  }
}

export function paperSummary(options: PaperMockOptions = {}): PaperSummaryView {
  const base: PaperSummaryView = {
    account_id: 'default',
    execution_mode: 'intraday_snapshot',
    paused: false,
    blockers: [],
    settings_version: 4,
    matching_model: 'snapshot-limit-v1',
    tax_disclosure: '扣交易费用、未模拟红利差异税',
    engine: {
      leader: true,
      last_received_at: OBSERVED,
      last_success_at: OBSERVED,
      market_times: { [PAPER_CODE]: '2026-11-17T01:59:57+00:00' },
      anomalies: [],
      recovery_required: false,
      accounting_blockers: [],
      skipped: {},
      skip_reasons: [],
    },
    // 1,000,000 − 1,980.00 − (5.0000 + 0.0198).
    cash: '998014.9802',
    available_cash: '998014.9802',
    reserved_cash: '0.0000',
    initial_cash: '1000000.0000',
    receivable: '20.0000',
    market_value: '2376.0000',
    // cash + receivable + market value.
    total_equity: '1000410.9802',
    net_pnl: '410.9802',
    position_pnl: '396.0000',
    cumulative_fees: '5.0198',
    // Backend: dividends paid (0) + outstanding receivable.
    dividend_income: '20.0000',
    positions: [paperPosition()],
    complete: true,
    valuation_at: OBSERVED,
    missing_reason: null,
    last_complete_equity: '1000410.9802',
    last_complete_at: OBSERVED,
    benchmark_available: true,
    benchmark_equity: '999000.0000',
    benchmark_at: OBSERVED,
    // total_equity − previous verified complete close.
    daily_pnl: '1410.9802',
    daily_return: '0.00141239',
    daily_pnl_reason: null,
  }
  if (!options.companyBlocker) return base
  return {
    ...base,
    blockers: ['corporate_action_unresolved:sh.600000:listing_date_unverified'],
    market_value: null,
    total_equity: null,
    net_pnl: null,
    position_pnl: null,
    complete: false,
    valuation_at: null,
    missing_reason: 'missing_price:sh.600000',
    last_complete_equity: null,
    last_complete_at: null,
    benchmark_available: false,
    benchmark_equity: null,
    benchmark_at: null,
    daily_pnl: null,
    daily_return: null,
    daily_pnl_reason: 'valuation_incomplete',
    positions: [
      {
        ...paperPosition(),
        market_value: null,
        valuation_price: null,
        valuation_at: null,
        gross_unrealized_pnl: null,
        missing_price_reason: 'missing_price:sh.600000',
      },
    ],
  }
}

export function pendingAgentOrder(): OrderView {
  return {
    order_id: AGENT_ORDER_ID,
    source: 'agent',
    execution_mode: 'intraday_snapshot',
    status: 'pending_approval',
    stock_code: PAPER_CODE,
    side: 'buy',
    quantity: 100,
    limit_price: '10.0000',
    valid_until: DEADLINE,
    economic_fingerprint: 'fp-e2e-agent',
    authorization_id: null,
    risk_check_id: 31,
    quote_evidence_id: 32,
    run_id: PAPER_RUN,
    approval_id: APPROVAL_ID,
    risk_artifact_id: 7,
    target_trade_date: null,
    trigger_note: null,
    created_at: OBSERVED,
    activated_at: null,
    expires_at: DEADLINE,
  }
}

export function manualOrder(status: OrderView['status'] = 'open'): OrderView {
  return {
    order_id: MANUAL_ORDER_ID,
    source: 'manual',
    execution_mode: 'intraday_snapshot',
    status,
    stock_code: PAPER_CODE,
    side: 'buy',
    quantity: 100,
    limit_price: '10.0000',
    valid_until: DEADLINE,
    economic_fingerprint: 'fp-e2e-manual',
    authorization_id: 11,
    risk_check_id: 12,
    quote_evidence_id: 13,
    run_id: null,
    approval_id: null,
    risk_artifact_id: null,
    target_trade_date: null,
    trigger_note: status === 'cancelled' ? 'cancelled_by_user' : null,
    created_at: OBSERVED,
    activated_at: OBSERVED,
    expires_at: DEADLINE,
  }
}

export function corporateActions(): PaperCorporateActionRecord[] {
  return [
    {
      id: 1,
      business_key: 'sh.600000:cash_dividend:2026-11-10',
      stock_code: PAPER_CODE,
      action_type: 'cash_dividend',
      record_date: '2026-11-10',
      ex_date: '2026-11-11',
      pay_date: '2026-11-20',
      listing_date: null,
      cash_per_share: '0.1000',
      bonus_ratio: '0.0000',
      eligible_quantity: 200,
      receivable_cash: '20.0000',
      pending_shares: 0,
      tax_rate: '0.0000',
      implemented: true,
      status: 'ex_date_receivable',
      source_id: 'fixture:corporate-actions',
      vendor: 'fixture',
      observed_at: OBSERVED,
      unresolved_reason: null,
    },
    {
      id: 2,
      business_key: 'sh.600000:bonus:2026-11-10',
      stock_code: PAPER_CODE,
      action_type: 'bonus',
      record_date: '2026-11-10',
      ex_date: '2026-11-11',
      pay_date: null,
      listing_date: '2026-11-25',
      cash_per_share: '0.0000',
      bonus_ratio: '0.2000',
      eligible_quantity: 200,
      receivable_cash: '0.0000',
      pending_shares: 40,
      tax_rate: '0.0000',
      implemented: true,
      status: 'pending_listing',
      source_id: 'fixture:corporate-actions',
      vendor: 'fixture',
      observed_at: OBSERVED,
      unresolved_reason: 'listing_date_unverified',
    },
  ]
}

export function paperApproval(): ApprovalRequest {
  return {
    id: APPROVAL_ID,
    action: 'paper.order',
    summary: 'buy 100 股 sh.600000 限价 10.0000',
    direction: 'buy',
    target_position_pct: null,
    risk_summary: '盘中快照限价单：批准时重新校验行情与风险，通过后才授权、冻结并报单',
    expires_at: DEADLINE,
    status: 'pending',
    // Additive order-bound fields the backend sends with each approval.
    order_id: AGENT_ORDER_ID,
    execution_mode: 'intraday_snapshot',
    source: 'agent',
    risk_settings_version: 4,
    valid_until: DEADLINE,
    order_status: 'pending_approval',
  }
}

export function createPaperState(options: PaperMockOptions = {}): PaperMockState {
  return {
    summary: paperSummary(options),
    positions: [paperSummary(options).positions[0]],
    orders: [pendingAgentOrder()],
    corporateActions: corporateActions(),
    riskSettings: { version: 4, stops: { [PAPER_CODE]: '0.0500' } },
    approvals: [paperApproval()],
    requests: {
      summary: 0,
      orders: 0,
      preview: 0,
      confirm: 0,
      cancel: 0,
      riskSave: 0,
      decisions: 0,
    },
  }
}

// Exact four-decimal arithmetic: money never passes through JS floats.
const SCALE = 10_000n

function parseUnits(value: string): bigint {
  const raw = String(value).trim()
  const negative = raw.startsWith('-')
  const unsigned = raw.replace(/^[+-]/, '')
  const [whole, fraction = ''] = unsigned.split('.')
  const padded = fraction.padEnd(5, '0')
  let units = BigInt(whole || '0') * SCALE + BigInt(padded.slice(0, 4))
  if (Number(padded[4]) >= 5) units += 1n
  return negative ? -units : units
}

function formatUnits(units: bigint): string {
  const negative = units < 0n
  const absolute = negative ? -units : units
  const fraction = String(absolute % SCALE).padStart(4, '0')
  return `${negative ? '-' : ''}${absolute / SCALE}.${fraction}`
}

/** `paper-fees-v1` for a buy: commission 0.025 % (min 5.00) + transfer 0.001 %. */
function buyFeeUnits(notionalUnits: bigint): bigint {
  const commission = (notionalUnits + 2_000n) / 4_000n
  const transfer = (notionalUnits + 50_000n) / 100_000n
  return (commission > 50_000n ? commission : 50_000n) + transfer
}

function refreshCashProjection(state: PaperMockState): void {
  let reserved = 0n
  for (const order of state.orders) {
    if (order.status !== 'open' || order.side !== 'buy') continue
    if (order.limit_price == null) continue
    const notional = parseUnits(order.limit_price) * BigInt(order.quantity)
    reserved += notional + buyFeeUnits(notional)
  }
  const cash = parseUnits(state.summary.cash)
  state.summary = {
    ...state.summary,
    reserved_cash: formatUnits(reserved),
    available_cash: formatUnits(cash - reserved),
  }
}

export async function mockPaperTradingApi(
  page: Page,
  options: PaperMockOptions = {},
): Promise<PaperMockState> {
  const state = createPaperState(options)

  await page.route('**/api/v1/**', async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    const path = url.pathname
    const method = request.method()
    const json = (body: unknown, status = 200) =>
      route.fulfill({ status, contentType: 'application/json', json: body })
    const apiError = (status: number, code: string, message: string) =>
      json({ error: { code, message } }, status)

    if (path.endsWith('/auth/me')) return json({ authenticated: true })
    if (path.endsWith('/paper/alerts')) return json({ alerts: [] })
    if (path.endsWith('/jobs/metrics'))
      return json({ started_at: OBSERVED, counters: [], durations: [] })

    if (path.endsWith('/agent-chats/status'))
      return json({ backend: 'native', available: true, reason: null })
    if (path.endsWith('/agent-chats')) return json({ threads: [], total: 0 })
    if (path.endsWith('/events'))
      return route.fulfill({
        contentType: 'text/event-stream',
        body: ': connected\n\n',
      })

    if (path.endsWith(`/agent-runs/${PAPER_RUN}`))
      return json({
        run_id: PAPER_RUN,
        objective: '盘中模拟盘提议 sh.600000',
        status: 'completed',
        created_at: OBSERVED,
        finished_at: OBSERVED,
        steps: [],
      })
    if (path.endsWith(`/agent-runs/${PAPER_RUN}/artifacts`))
      return json({ artifacts: [] })
    if (path.endsWith(`/agent-runs/${PAPER_RUN}/approvals`))
      return json({ approvals: state.approvals })

    const decide = path.match(
      new RegExp(`/agent-runs/${PAPER_RUN}/approvals/(\\d+)/decide$`),
    )
    if (decide && method === 'POST') {
      state.requests.decisions += 1
      const order = state.orders.find((row) => row.order_id === AGENT_ORDER_ID)
      if (order) {
        order.status = 'open'
        order.activated_at = OBSERVED
        order.authorization_id = 41
      }
      state.approvals = state.approvals.map((approval) =>
        String(approval.id) === decide[1]
          ? {
              ...approval,
              status: 'approved',
              // The backend mirrors the linked order's current status.
              order_status: order?.status ?? approval.order_status,
            }
          : approval,
      )
      refreshCashProjection(state)
      return json({
        approval_id: Number(decide[1]),
        status: 'approved',
        order_id: AGENT_ORDER_ID,
        target_trade_date: null,
        decided_by: 'e2e',
        decided_at: OBSERVED,
      })
    }

    if (path.endsWith('/paper/summary')) {
      state.requests.summary += 1
      return json(state.summary)
    }
    if (path.endsWith('/paper/positions')) return json({ positions: state.positions })
    if (path.endsWith('/stocks')) {
      const stocks = [
        { id: 1, code: PAPER_CODE, name: '浦发银行', market: 'sh' },
        { id: 2, code: 'sz.000002', name: '万科A', market: 'sz' },
      ]
      const filter = url.searchParams.get('search') ?? ''
      return json(
        stocks.filter(
          (stock) => stock.code.includes(filter) || stock.name.includes(filter),
        ),
      )
    }
    if (path.endsWith('/paper/quote')) {
      const code = url.searchParams.get('stock_code')
      const isSecond = code === 'sz.000002'
      return json({
        stock_code: code,
        stock_name: isSecond ? '万科A' : '浦发银行',
        last_price: isSecond ? '7.1000' : '10.0000',
        change_percent: isSecond ? '-1.5000' : '1.0000',
        market_at: new Date(Date.now() - 1000).toISOString(),
        usable_until: new Date(Date.now() + 9000).toISOString(),
        reason: null,
      })
    }
    if (path.endsWith('/paper/equity'))
      return json({
        points: [
          {
            observed_at: OBSERVED,
            kind: 'intraday',
            total_equity: state.summary.total_equity ?? '0.0000',
            complete: state.summary.complete,
            valuation_source: 'quote:fixture',
            missing_reason: state.summary.missing_reason,
            cash: state.summary.cash,
            receivable: state.summary.receivable,
            market_value: state.summary.market_value ?? '0.0000',
            valuation_at: state.summary.valuation_at,
            daily_pnl: state.summary.daily_pnl,
            daily_return: state.summary.daily_return,
            daily_return_reason: state.summary.daily_pnl_reason,
          },
        ],
        next_cursor: null,
      })
    if (path.endsWith('/paper/orders') && method === 'GET') {
      state.requests.orders += 1
      return json({ orders: state.orders, next_cursor: null })
    }
    if (path.endsWith('/paper/fills')) return json({ fills: [], next_cursor: null })
    if (path.endsWith('/paper/cash-events'))
      return json({ cash_events: [], next_cursor: null })
    if (path.endsWith('/paper/corporate-actions'))
      return json({
        corporate_actions: state.corporateActions,
        next_cursor: null,
      })

    if (path.endsWith('/paper/risk-settings') && method === 'GET')
      return json(state.riskSettings)
    if (path.endsWith('/paper/risk-settings') && method === 'POST') {
      state.requests.riskSave += 1
      if (options.riskConflict) {
        state.riskSettings = {
          ...state.riskSettings,
          version: state.riskSettings.version + 1,
        }
        return apiError(
          409,
          'risk_settings_version_conflict',
          'Paper risk settings changed since this version was read',
        )
      }
      const body = request.postDataJSON() as {
        stock_code: string
        stop_loss_pct: string
      }
      state.riskSettings = {
        version: state.riskSettings.version + 1,
        stops: {
          ...state.riskSettings.stops,
          [body.stock_code]: body.stop_loss_pct,
        },
      }
      return json(state.riskSettings, 201)
    }

    if (path.endsWith('/paper/orders/preview') && method === 'POST') {
      state.requests.preview += 1
      return json({
        preview_id: 'pv-e2e-1',
        expires_at: new Date(Date.now() + 30_000).toISOString(),
        economic_fingerprint: 'fp-e2e-manual',
        account_revision: 8,
        risk_settings_version: state.riskSettings.version,
        risk: {
          allowed: true,
          reason_code: null,
          required_cash: '1005.0100',
          available_cash: state.summary.available_cash,
          estimated_fees: {
            commission: '5.0000',
            stamp_tax: '0.0000',
            transfer_fee: '0.0100',
            total: '5.0100',
          },
          stop_risk: '49.5000',
          sellable_shares: 200,
          position: { listed: 200, pending: 40, economic: 240 },
          quote: {
            source_id: 'tencent:sh.600000:fixture',
            vendor: 'tencent',
            last_price: '9.9000',
            market_at: '2026-11-17T01:59:57+00:00',
            received_at: '2026-11-17T01:59:59+00:00',
            stale: false,
          },
        },
      })
    }
    if (path.endsWith('/paper/orders') && method === 'POST') {
      state.requests.confirm += 1
      const order = manualOrder('open')
      state.orders = [
        order,
        ...state.orders.filter((row) => row.order_id !== MANUAL_ORDER_ID),
      ]
      refreshCashProjection(state)
      return json(order, 201)
    }
    const cancel = path.match(/\/paper\/orders\/([^/]+)\/cancel$/)
    if (cancel && method === 'POST') {
      state.requests.cancel += 1
      const order = state.orders.find((row) => row.order_id === cancel[1])
      if (order) order.status = 'cancelled'
      refreshCashProjection(state)
      return json(order ?? manualOrder('cancelled'))
    }

    return json({})
  })

  return state
}
