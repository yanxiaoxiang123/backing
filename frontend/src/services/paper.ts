import type { QueryClient } from '@tanstack/react-query'
import api from './api'
import { agentKeys, paperKeys } from './queryKeys'
import type {
  DecimalString,
  ExecutionMode,
  HistoricalCompanyAction,
  OrderIntent,
  OrderView,
  PaperBuyQuote,
  PaperControlView,
  PaperOrderFilters,
  PaperOrderPage,
  PaperPerformance,
  PaperPositionsResponse,
  PaperRecordFilters,
  PaperRecordKind,
  PaperRecordPage,
  PaperSummaryView,
  PreviewView,
  RiskSettingsSnapshot,
} from '../types/paper'

function pageParams(
  filters: PaperRecordFilters | PaperOrderFilters,
): Record<string, string | number> {
  const params: Record<string, string | number> = {}
  const values: Record<string, unknown> = { ...filters }
  for (const key of [
    'source',
    'mode',
    'status',
    'date_from',
    'date_to',
    'stock_code',
    'order_id',
    'cursor',
  ]) {
    const value = values[key]
    if (typeof value === 'string' && value !== '') params[key] = value
  }
  if (typeof values.limit === 'number') params.limit = values.limit
  return params
}

/**
 * 模拟盘 REST 客户端。
 *
 * 金额/比率参数与响应保持十进制字符串（例如 `'10.0100'`），服务层不解包成
 * number，避免二进制浮点进入可用资金、费用或执行规则。
 */
export const paperApi = {
  async getBuyQuote(stockCode: string, signal?: AbortSignal): Promise<PaperBuyQuote> {
    const response = await api.get<PaperBuyQuote>('/paper/quote', {
      params: { stock_code: stockCode },
      signal,
      timeout: 10_000,
    })
    return response.data
  },

  async previewOrder(intent: OrderIntent): Promise<PreviewView> {
    const response = await api.post<PreviewView>('/paper/orders/preview', intent)
    return response.data
  },

  /**
   * 用户显式确认预检。`idempotencyKey` 必须在同一经济意图的重试间复用；
   * 方向/数量/限价/证券改变时必须先重新预检并换新 key。
   */
  async confirmOrder(
    input: { intent: OrderIntent; preview_id: string },
    idempotencyKey: string,
  ): Promise<OrderView> {
    const response = await api.post<OrderView>('/paper/orders', input, {
      headers: { 'Idempotency-Key': idempotencyKey },
    })
    return response.data
  },

  async cancelOrder(orderId: string): Promise<OrderView> {
    const response = await api.post<OrderView>(
      `/paper/orders/${encodeURIComponent(orderId)}/cancel`,
    )
    return response.data
  },

  async saveRiskSetting(input: {
    stock_code: string
    stop_loss_pct: DecimalString
    expected_version: number
  }): Promise<RiskSettingsSnapshot> {
    const response = await api.post<RiskSettingsSnapshot>('/paper/risk-settings', input)
    return response.data
  },

  async setMode(
    mode: ExecutionMode,
    options: { acknowledgeHistoricalCompanyActions?: boolean } = {},
  ): Promise<PaperControlView> {
    const response = await api.post<PaperControlView>('/paper/account/mode', {
      execution_mode: mode,
      ...(options.acknowledgeHistoricalCompanyActions
        ? { acknowledge_historical_company_actions: true }
        : {}),
    })
    return response.data
  },

  async setTradingState(paused: boolean): Promise<PaperControlView> {
    const response = await api.post<PaperControlView>('/paper/account/trading-state', {
      paused,
    })
    return response.data
  },

  async getSummary(): Promise<PaperSummaryView> {
    const response = await api.get<PaperSummaryView>('/paper/summary')
    return response.data
  },

  async getPositions(): Promise<PaperPositionsResponse> {
    const response = await api.get<PaperPositionsResponse>('/paper/positions')
    return response.data
  },

  async getOrders(filters: PaperOrderFilters = {}): Promise<PaperOrderPage> {
    const params = pageParams(filters)
    // 显式分页参数让后端走新版 `{orders, next_cursor}` 视图，而不是旧账户
    // 兼容分支的数值订单数组。
    if (params.limit === undefined) params.limit = 50
    const response = await api.get<PaperOrderPage>('/paper/orders', { params })
    return response.data
  },

  async getRecords(
    kind: PaperRecordKind,
    filters: PaperRecordFilters = {},
  ): Promise<PaperRecordPage> {
    const response = await api.get<PaperRecordPage>(`/paper/${kind}`, {
      params: pageParams(filters),
    })
    return response.data
  },

  async getPerformance(dateFrom: string, dateTo: string): Promise<PaperPerformance> {
    const response = await api.get<PaperPerformance>('/paper/performance', {
      params: { date_from: dateFrom, date_to: dateTo },
    })
    return response.data
  },

  async getRiskSettings(): Promise<RiskSettingsSnapshot> {
    const response = await api.get<RiskSettingsSnapshot>('/paper/risk-settings')
    return response.data
  },
}

/**
 * 首次启用盘中时，后端要求显式确认不会补记的历史公司行为。
 *
 * 返回 `null` 表示这不是该冲突；返回数组（可能为空）表示需要展示列表并
 * 由用户点击确认后带 `acknowledge_historical_company_actions: true` 重试。
 */
export function getHistoricalCompanyActions(
  error: unknown,
): HistoricalCompanyAction[] | null {
  const response = (error as { response?: { data?: unknown } } | null)?.response
  const body = response?.data as
    | {
        error?: {
          code?: string
          historical_company_actions?: unknown
        }
      }
    | undefined
  if (body?.error?.code !== 'historical_company_actions_required') return null
  const items = body.error.historical_company_actions
  if (!Array.isArray(items)) return []
  return items.filter(
    (item): item is HistoricalCompanyAction =>
      typeof item === 'object' &&
      item !== null &&
      typeof (item as HistoricalCompanyAction).stock_code === 'string',
  )
}

/**
 * 任何经济操作成功后统一失效模拟盘读模型，并让关联 Run 的审批卡重新读取。
 *
 * summary/positions/orders/fills/cash-events/equity/corporate-actions/
 * risk-settings 都挂在 `paperKeys.all` 下；审批卡挂在 agent approvals 前缀下。
 */
export async function invalidatePaperState(queryClient: QueryClient): Promise<void> {
  await Promise.all([
    queryClient.invalidateQueries({ queryKey: paperKeys.summary() }),
    queryClient.invalidateQueries({ queryKey: paperKeys.positions() }),
    queryClient.invalidateQueries({ queryKey: paperKeys.ordersAll() }),
    queryClient.invalidateQueries({ queryKey: paperKeys.recordsAll('fills') }),
    queryClient.invalidateQueries({
      queryKey: paperKeys.recordsAll('cash-events'),
    }),
    queryClient.invalidateQueries({ queryKey: paperKeys.recordsAll('equity') }),
    queryClient.invalidateQueries({
      queryKey: paperKeys.recordsAll('corporate-actions'),
    }),
    queryClient.invalidateQueries({ queryKey: paperKeys.riskSettings() }),
    queryClient.invalidateQueries({ queryKey: agentKeys.approvalsAll() }),
  ])
}
