import type {
  PaperOrderFilters,
  PaperRecordFilters,
  PaperRecordKind,
} from '../types/paper'

export const stockKeys = {
  all: ['stocks'] as const,
  list: (filters: {
    market?: string
    cursor: number
    limit: number
    search?: string
  }) => [...stockKeys.all, 'list', filters] as const,
  detail: (code: string) => [...stockKeys.all, 'detail', code] as const,
  overview: (code: string) => [...stockKeys.all, 'overview', code] as const,
  kline: (code: string, startDate?: string, endDate?: string) =>
    [...stockKeys.all, 'kline', code, startDate ?? null, endDate ?? null] as const,
}

export const stockSearchKeys = {
  all: [...stockKeys.all, 'search'] as const,
  query: (query: string) =>
    [...stockSearchKeys.all, query.trim().toLowerCase()] as const,
}

export const watchlistKeys = {
  all: ['watchlist'] as const,
  list: () => [...watchlistKeys.all, 'list'] as const,
  quotes: (codes: string[]) =>
    [...watchlistKeys.all, 'quotes', [...codes].sort()] as const,
}

export const dashboardKeys = {
  all: ['dashboard'] as const,
  watchlist: () => [...dashboardKeys.all, 'watchlist'] as const,
  indices: () => [...dashboardKeys.all, 'indices'] as const,
  quotes: (codes: string[]) =>
    [...dashboardKeys.all, 'quotes', [...codes].sort()] as const,
  trend: (code: string) => [...dashboardKeys.all, 'trend', code] as const,
}

export const strategyKeys = {
  all: ['strategies'] as const,
  catalog: () => [...strategyKeys.all, 'catalog'] as const,
}

export const backtestKeys = {
  all: ['backtests'] as const,
  list: (filters: {
    cursor: number
    limit: number
    strategy?: string
    stock?: string
    sort?: string
  }) => [...backtestKeys.all, 'list', filters] as const,
  detail: (id: number) => [...backtestKeys.all, 'detail', id] as const,
}

export const screenerKeys = {
  all: ['screener'] as const,
  history: (limit: number) => [...screenerKeys.all, 'history', limit] as const,
  job: (id: string) => [...screenerKeys.all, 'job', id] as const,
}

export const agentKeys = {
  all: ['agent'] as const,
  history: (cursor: number, limit: number) =>
    [...agentKeys.all, 'history', cursor, limit] as const,
  detail: (id: number) => [...agentKeys.all, 'detail', id] as const,
  approvals: (runId: string) => [...agentKeys.all, 'approvals', runId] as const,
  approvalsAll: () => [...agentKeys.all, 'approvals'] as const,
}

/**
 * 模拟盘缓存键。`all` 是统一前缀；`ordersAll`/`recordsAll` 用作按资源失效的
 * 前缀，具体查询在后续追加筛选与分页参数。
 */
export const paperKeys = {
  all: ['paper'] as const,
  summary: () => [...paperKeys.all, 'summary'] as const,
  positions: () => [...paperKeys.all, 'positions'] as const,
  buyQuote: (code: string) => [...paperKeys.all, 'buy-quote', code] as const,
  performance: (start: string, end: string) =>
    [...paperKeys.all, 'performance', start, end] as const,
  orders: (filters: PaperOrderFilters) =>
    [...paperKeys.all, 'orders', filters] as const,
  ordersAll: () => [...paperKeys.all, 'orders'] as const,
  records: (kind: PaperRecordKind, filters: PaperRecordFilters) =>
    [...paperKeys.all, kind, filters] as const,
  recordsAll: (kind: PaperRecordKind) => [...paperKeys.all, kind] as const,
  riskSettings: () => [...paperKeys.all, 'risk-settings'] as const,
}
