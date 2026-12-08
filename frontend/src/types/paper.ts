// 盘中模拟盘前端类型（与 backend/app/domain/paper.py 及 Task 8/10 JSON 契约对应）。
//
// 所有金额、比率字段保持服务端返回的十进制字符串，绝不在浏览器里转成
// number 参与可用资金、费用或执行规则计算；只在最终展示/图表边界格式化。

export type DecimalString = string

export type ExecutionMode = 'daily_open' | 'intraday_snapshot'
export type OrderSource = 'agent' | 'manual'
export type PaperOrderSide = 'buy' | 'sell'

/** 记录页资源；与后端 `PaperRecordKind` 一一对应。 */
export type PaperRecordKind = 'fills' | 'cash-events' | 'corporate-actions' | 'equity'

/** 手动预检/确认的经济参数；actor 永远来自服务端身份。 */
export interface OrderIntent {
  stock_code: string
  side: PaperOrderSide
  quantity: number
  limit_price: DecimalString
  execution_mode: 'intraday_snapshot'
}

export interface PaperBuyQuote {
  stock_code: string
  stock_name: string | null
  last_price: DecimalString | null
  change_percent: DecimalString | null
  market_at: string | null
  usable_until: string | null
  reason: string | null
}

export interface PreviewView {
  preview_id: string
  expires_at: string
  economic_fingerprint: string
  account_revision: number
  risk_settings_version: number
  risk: Record<string, unknown>
}

export interface OrderView {
  order_id: string
  source: OrderSource
  execution_mode: ExecutionMode
  status: string
  stock_code: string
  side: PaperOrderSide
  quantity: number
  limit_price: DecimalString | null
  valid_until: string | null
  economic_fingerprint: string | null
  authorization_id: number | null
  risk_check_id: number | null
  quote_evidence_id: number | null
  run_id: string | null
  approval_id: number | null
  risk_artifact_id: number | null
  target_trade_date: string | null
  trigger_note: string | null
  created_at: string | null
  activated_at: string | null
  expires_at: string | null
}

export interface RiskSettingsSnapshot {
  version: number
  stops: Record<string, DecimalString>
}

export interface PaperControlView {
  execution_mode: ExecutionMode
  paused: boolean
  revision: number
  blockers: string[]
}

/**
 * A pre-ledger_start company action returned by the server when the first
 * intraday enablement needs an explicit acknowledgment.
 */
export interface HistoricalCompanyAction {
  stock_code: string
  record_date: string
  ex_date: string
  action_type: string
  business_key?: string
}

export interface CycleSummary {
  processed: number
  filled: number
  expired: number
  skipped: number
  reasons: Record<string, number>
}

export interface EngineHealth {
  leader: boolean
  last_received_at: string | null
  last_success_at: string | null
  market_times: Record<string, string>
  anomalies: string[]
  recovery_required: boolean
  accounting_blockers: string[]
  skipped: Record<string, number>
  skip_reasons: string[]
}

export interface PaperPositionView {
  stock_code: string
  listed_quantity: number
  pending_quantity: number
  economic_quantity: number
  sellable_quantity: number
  reserved_quantity: number
  total_cost: DecimalString
  avg_cost: DecimalString
  market_value: DecimalString | null
  valuation_price: DecimalString | null
  valuation_at: string | null
  gross_unrealized_pnl: DecimalString | null
  missing_price_reason: string | null
  stop_loss_pct: DecimalString | null
  stock_name?: string | null
  unrealized_return?: DecimalString | null
  equity_weight?: DecimalString | null
}

export interface EquityPointView {
  observed_at: string
  kind: 'intraday' | 'daily_close'
  total_equity: DecimalString
  complete: boolean
  valuation_source: string
  missing_reason: string | null
  cash: DecimalString
  receivable: DecimalString
  market_value: DecimalString
  valuation_at: string | null
  daily_pnl: DecimalString | null
  daily_return: DecimalString | null
  daily_return_reason: string | null
}

export interface PaperSummaryView {
  account_id: string
  execution_mode: ExecutionMode
  paused: boolean
  blockers: string[]
  settings_version: number
  matching_model: string
  tax_disclosure: string
  engine: EngineHealth
  cash: DecimalString
  available_cash: DecimalString
  reserved_cash: DecimalString
  initial_cash: DecimalString
  receivable: DecimalString
  market_value: DecimalString | null
  total_equity: DecimalString | null
  net_pnl: DecimalString | null
  position_pnl: DecimalString | null
  cumulative_fees: DecimalString
  dividend_income: DecimalString
  positions: PaperPositionView[]
  complete: boolean
  valuation_at: string | null
  missing_reason: string | null
  last_complete_equity: DecimalString | null
  last_complete_at: string | null
  benchmark_available: boolean
  benchmark_equity: DecimalString | null
  benchmark_at: string | null
  daily_pnl: DecimalString | null
  daily_return: DecimalString | null
  daily_pnl_reason: string | null
}

export interface PaperRecordFilters {
  source?: OrderSource
  mode?: ExecutionMode
  status?: string
  date_from?: string
  date_to?: string
  stock_code?: string
  order_id?: string
  cursor?: string | null
  limit?: number
}

/** 委托页在共享筛选之外显式携带游标与页大小。 */
export interface PaperOrderFilters extends PaperRecordFilters {
  cursor?: string | null
  limit?: number
}

export interface PaperFillRecord {
  id: number
  order_id: string
  stock_code: string
  side: PaperOrderSide
  source: OrderSource
  execution_mode: ExecutionMode
  trade_date: string
  price: DecimalString
  quantity: number
  commission: DecimalString
  stamp_tax: DecimalString
  transfer_fee: DecimalString
  total_fees: DecimalString
  ledger_seq: number
  authorization_id: number | null
  risk_check_id: number | null
  quote_evidence_id: number | null
  created_at: string | null
}

export interface PaperCashEventRecord {
  id: number
  seq: number
  event_type: string
  amount: DecimalString
  order_id: string | null
  source: OrderSource | null
  execution_mode: ExecutionMode | null
  created_at: string | null
  detail: Record<string, unknown> | null
}

export interface PaperCorporateActionRecord {
  id: number
  business_key: string
  stock_code: string
  action_type: string
  record_date: string | null
  ex_date: string | null
  pay_date: string | null
  listing_date: string | null
  cash_per_share: DecimalString
  bonus_ratio: DecimalString
  eligible_quantity: number
  receivable_cash: DecimalString
  pending_shares: number
  tax_rate: DecimalString
  implemented: boolean
  status: string
  source_id: string
  vendor: string
  observed_at: string | null
  unresolved_reason: string | null
}

/** 记录页只返回当前资源键与游标，账户/风险等数据走 summary。 */
export interface PaperRecordPage {
  orders?: OrderView[]
  fills?: PaperFillRecord[]
  cash_events?: PaperCashEventRecord[]
  corporate_actions?: PaperCorporateActionRecord[]
  points?: EquityPointView[]
  next_cursor: string | null
}

/** `PaperRecordPage` 的 orders 分支（保留 `{ orders }` 包装）。 */
export interface PaperOrderPage {
  orders: OrderView[]
  next_cursor: string | null
}

export interface PaperPositionsResponse {
  positions: PaperPositionView[]
}

export interface PaperPerformancePoint {
  date: string
  portfolio_return: number | null
  benchmark_return: number | null
}

export interface PaperPerformance {
  start_date: string | null
  end_date: string | null
  benchmark_code: string
  portfolio_return: number | null
  benchmark_return: number | null
  excess_return: number | null
  max_drawdown: number | null
  beta: number | null
  exposure_effect: number | null
  residual_effect: number | null
  fees: DecimalString | null
  close_count: number
  missing_close_count: number
  points: PaperPerformancePoint[]
}
