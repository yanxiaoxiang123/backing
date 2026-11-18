// Agent 运行时前端类型（与 backend/app/agent_api + domain 契约对应）

import type { OrderIntent } from './paper'

export type RunStatus =
  'planned' | 'running' | 'completed' | 'failed' | 'cancelled' | 'superseded'

export interface RunRecord {
  run_id: string
  objective: string
  status: RunStatus
  budget_json?: Record<string, unknown> | null
  thread_id?: string | null
  snapshot_id?: string | null
  error?: string | null
  created_at?: string | null
  started_at?: string | null
  finished_at?: string | null
}

export interface StepOutput {
  id: number
  seq: number
  node: string
  status: 'pending' | 'running' | 'completed' | 'failed'
  output_schema?: string | null
  output_json?: Record<string, unknown> | null
  tokens_used?: number | null
  duration_s?: number | null
  error?: string | null
  started_at?: string | null
  finished_at?: string | null
}

export interface RunDetail extends RunRecord {
  steps?: StepOutput[]
}

export interface StepEvent {
  type: 'step'
  seq: number
  node: string
  status: 'pending' | 'running' | 'completed' | 'failed'
  output_schema?: string | null
  tokens_used?: number | null
  duration_s?: number | null
  error?: string | null
  started_at?: string | null
  finished_at?: string | null
}

export interface ToolCallEvent {
  type: 'tool_call'
  tool: string
  permission?: string | null
  status?: string | null
  params_hash?: string | null
  result_ref?: string | null
  duration_s?: number | null
  error?: string | null
  created_at?: string | null
}

export type AgentRunEvent = StepEvent | ToolCallEvent

export interface EvidenceItem {
  source_id: string
  as_of: string
  vendor: string
  data_version: string
  summary: string
  reference?: string | null
}

export interface Claim {
  claim: string
  category: string
  direction?: 'bullish' | 'bearish' | 'neutral' | null
  confidence: number
  evidence: EvidenceItem[]
  hypothesis: boolean
}

export interface BacktestPanelData {
  strategy_name?: string
  total_return?: number
  annual_return?: number
  max_drawdown_pct?: number
  sharpe_out_of_sample?: number
  passed?: boolean
  reasons?: string[]
  snapshot_id?: string
}

export interface RiskPanelData {
  positions?: Array<{
    code: string
    action: string
    weight: number
    confidence: number
    reason?: string
  }>
  constraints?: Array<{ rule: string; passed: boolean; detail: string }>
  rejected?: boolean
  rejection_reasons?: string[]
}

export interface PortfolioRiskIntent {
  targets: Array<{
    stock_code: string
    target_weight: number
    stop_loss_pct?: number | null
    reason: string
  }>
}

export interface PortfolioRiskAssessment {
  proposal: RiskPanelData
  account_id: string
  equity: number
  projected_cash: number
  estimated_fees: number
  evidence_sha256: string
  artifact_id: number
  as_of: string
  orders: Array<{
    stock_code: string
    side: 'buy' | 'sell'
    quantity: number
    reference_price: number
    estimated_fees: number
    sizing_reasons: string[]
  }>
}

export interface ApprovalRequest {
  id: number | string
  action: string
  summary: string
  direction?: string | null
  target_position_pct?: number | null
  risk_summary?: string | null
  expires_at?: string | null
  status: 'pending' | 'approved' | 'rejected' | 'expired'
  /** Linked paper order; `null` means the order was never created or was cleaned up. */
  order_id?: string | null
  execution_mode?: 'daily_open' | 'intraday_snapshot' | null
  source?: 'agent' | 'manual' | null
  /** Risk-settings version bound to the proposal (not the account's current one). */
  risk_settings_version?: number | null
  /** Server-authoritative intraday order deadline. */
  valid_until?: string | null
  order_status?: string | null
}

/**
 * 审批决策的真实服务端结果。`order_id` 是批准后联动创建的订单，可用于跳转
 * `/paper?order_id=...`；拒绝或失败时通常为空。
 */
export interface ApprovalDecisionResult {
  approval_id?: number | string
  status?: string
  order_id?: string | null
  target_trade_date?: string | null
  decided_by?: string | null
  decided_at?: string | null
}

/** 盘中 Agent 提议可附带的显式模式字段；日线调用不传，保持旧契约。 */
export interface ProposeRiskOrderOptions {
  execution_mode?: 'intraday_snapshot'
  limit_price?: string
  idempotency_key?: string
  trigger_note?: string
}

export interface ArtifactRecord {
  id: number
  run_id: string
  artifact_type: string
  uri: string
  checksum?: string | null
  source_id?: string | null
  as_of?: string | null
  schema_version?: string | null
}

export interface AttributionData {
  run_id?: string | null
  start_date: string
  end_date: string
  total_portfolio_return: number
  total_benchmark_return: number
  alpha: number
  beta: number
  exposure_effect: number
  selection_effect: number
  cost_drag: number
  benchmark_available: boolean
}

// ---------------------------------------------------------------------------
// 盘中 Run 风险（显式判别联合：日线字段保持不变）
// ---------------------------------------------------------------------------

export interface IntradayRiskTarget {
  stock_code: string
  target_weight: string
  stop_loss_pct?: string | null
  reason: string
}

export interface IntradayRiskLimits {
  max_single_weight?: string
  max_gross_weight?: string
  minimum_cash_weight?: string
  max_position_loss?: string
  max_portfolio_loss?: string
  max_participation?: string
  max_sector_weight?: string | null
}

/**
 * 显式盘中风险请求。`execution_mode` 是判别字段：日线请求
 * （`PortfolioRiskIntent`）没有该字段，服务端据此保持旧默认契约。
 */
export interface IntradayRunRiskRequest {
  execution_mode: 'intraday_snapshot'
  targets: IntradayRiskTarget[]
  limits?: IntradayRiskLimits
  /** 逐证券十进制字符串限价，必须与 targets 一一对应。 */
  limit_prices: Record<string, string>
  risk_settings_version: number
}

export interface IntradayRunRiskView {
  risk_artifact_id: number
  engine_version: string
  account_revision: number
  risk_settings_version: number
  rejected: boolean
  rejection_reasons: string[]
  orders: OrderIntent[]
  created_at: string | null
}

/** 日线（无 `execution_mode`）或显式盘中请求。 */
export type RunRiskRequest = PortfolioRiskIntent | IntradayRunRiskRequest

/** 日线 `portfolio-risk-v1` 或盘中风险产物。 */
export type RunRiskAssessment = PortfolioRiskAssessment | IntradayRunRiskView
