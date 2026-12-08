import { useEffect, useMemo, useState } from 'react'
import { Alert, Button, Drawer, Space, Table, Tag, Typography, message } from 'antd'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { getApiErrorMessage } from '../../services/api'
import { describePaperError } from '../../services/paperErrors'
import { invalidatePaperState, paperApi } from '../../services/paper'
import { paperKeys } from '../../services/queryKeys'
import type {
  OrderView,
  PaperCashEventRecord,
  PaperCorporateActionRecord,
  PaperFillRecord,
  PaperRecordFilters,
  PaperRecordKind,
} from '../../types/paper'
import { usePaperOrders } from '../../hooks/usePaperOrders'
import { formatPaperMoney } from './formatMoney'
import { formatEquityRatioPercent } from './PaperEquityChart'
import { PaperApprovalDrawer } from './PaperApprovalDrawer'
import { PaperRecordTools } from './PaperRecordTools'
import { PAPER_MODE_LABELS, PAPER_SOURCE_LABELS } from './labels'
import { RiskSettingsEditor, ratioToPercentText } from './RiskSettingsEditor'

export type PaperRecordTab =
  'positions' | 'orders' | 'fills' | 'cash-events' | 'corporate-actions'

type PaperRecordRow =
  PaperFillRecord | PaperCashEventRecord | PaperCorporateActionRecord

export interface PaperRecordsProps {
  kind: PaperRecordTab
  /** Focus one order (from `/paper?order_id=...`); never submits anything. */
  orderId?: string | null
  onClearOrder?: () => void
  onSell?: (stockCode: string) => void
  /** Account-level tax disclosure, shown with corporate actions. */
  taxDisclosure?: string | null
  /** Only the visible pane may fetch/poll; hidden tabs stay quiet. */
  active?: boolean
}

function formatTimestamp(value: string | null | undefined): string {
  if (!value) return '—'
  const parsed = Date.parse(value)
  if (!Number.isFinite(parsed)) return value
  return new Date(parsed).toLocaleString('zh-CN', { hour12: false })
}

function emptyText(text: string, loading = false) {
  // A pending query is not an empty ledger.
  return { emptyText: loading ? '加载中…' : text }
}

/**
 * Cursor pagination for one record tab.
 *
 * The base page comes from the normal (polled) query; "加载更多" appends the
 * pages the user explicitly requested.  Rows are de-duplicated by key and the
 * chain resets whenever the scope (tab + filters) changes, so a late response
 * can never leak rows from another filter.  The chain is also discarded when
 * the base cursor moves: appended pages are anchored to the old boundary row.
 * `patch` lets an explicit mutation (cancel) update an appended row, which is
 * never refreshed by polling.
 */
function useCursorPages<T>({
  scope,
  baseRows,
  baseCursor,
  fetchPage,
  keyOf,
}: {
  scope: string
  baseRows: T[]
  baseCursor: string | null
  fetchPage: (cursor: string) => Promise<{ rows: T[]; nextCursor: string | null }>
  keyOf: (row: T) => string | number
}) {
  const [chain, setChain] = useState<{
    scope: string
    rows: T[]
    cursor: string | null
  }>(() => ({ scope, rows: [], cursor: baseCursor }))
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => {
    setChain({ scope, rows: [], cursor: baseCursor })
    setError('')
    // A scope change starts a fresh chain for the new tab/filter.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [scope])

  useEffect(() => {
    // A shifted base window invalidates the cursor chain: the appended pages
    // start after a boundary row that may no longer exist on page 1.
    setChain((current) =>
      current.scope === scope && current.rows.length > 0
        ? { scope, rows: [], cursor: baseCursor }
        : current,
    )
  }, [baseCursor, scope])

  const inScope = chain.scope === scope
  const cursor = inScope && chain.rows.length ? chain.cursor : baseCursor
  const rows = useMemo(() => {
    const seen = new Set<string | number>()
    const merged: T[] = []
    for (const row of [...baseRows, ...(inScope ? chain.rows : [])]) {
      const key = keyOf(row)
      if (seen.has(key)) continue
      seen.add(key)
      merged.push(row)
    }
    return merged
  }, [baseRows, inScope, chain.rows, keyOf])

  /** Patch a row loaded via "加载更多"; the base page refetches via invalidation. */
  const patch = (key: string | number, updater: (row: T) => T) => {
    setChain((current) => {
      if (current.scope !== scope || current.rows.length === 0) return current
      return {
        ...current,
        rows: current.rows.map((row) => (keyOf(row) === key ? updater(row) : row)),
      }
    })
  }

  const loadMore = async () => {
    if (!cursor || loading) return
    setLoading(true)
    setError('')
    const requestedScope = scope
    try {
      const page = await fetchPage(cursor)
      setChain((current) =>
        current.scope === requestedScope
          ? {
              scope: requestedScope,
              rows: [...current.rows, ...page.rows],
              cursor: page.nextCursor,
            }
          : current,
      )
    } catch (caught) {
      setError(getApiErrorMessage(caught))
    } finally {
      setLoading(false)
    }
  }

  const reset = () => setChain({ scope, rows: [], cursor: baseCursor })
  return { rows, cursor, loading, error, loadMore, patch, reset }
}

function LoadMoreButton({
  cursor,
  loading,
  onClick,
}: {
  cursor: string | null
  loading: boolean
  onClick: () => void
}) {
  if (!cursor) return null
  return (
    <Button size="small" loading={loading} onClick={onClick} style={{ marginTop: 8 }}>
      加载更多
    </Button>
  )
}

/**
 * A failed query is not an empty ledger.  Every record tab renders the server
 * reason plus an explicit retry instead of a "暂无…" placeholder.
 */
function RecordQueryError({
  label,
  error,
  onRetry,
}: {
  label: string
  error: unknown
  onRetry: () => void
}) {
  return (
    <Alert
      type="error"
      showIcon
      message={`${label}读取失败`}
      description={getApiErrorMessage(error)}
      action={
        <Button size="small" onClick={onRetry}>
          重试
        </Button>
      }
    />
  )
}

/**
 * Account record projections.  Each tab owns its query and only the visible
 * tab polls (positions/orders), so background tabs do not hit the API.
 */
export function PaperRecords({
  kind,
  orderId,
  onClearOrder,
  onSell,
  taxDisclosure,
  active = true,
}: PaperRecordsProps) {
  const queryClient = useQueryClient()
  const [riskCode, setRiskCode] = useState<string | null>(null)
  const [approvalOrder, setApprovalOrder] = useState<OrderView | null>(null)
  const [cancelError, setCancelError] = useState('')
  const [cancelling, setCancelling] = useState<string | null>(null)

  const positionsQuery = useQuery({
    queryKey: paperKeys.positions(),
    queryFn: () => paperApi.getPositions(),
    enabled: kind === 'positions',
  })

  const [historyFilters, setHistoryFilters] = useState<PaperRecordFilters>({})
  const orderFilters = useMemo<PaperRecordFilters>(
    () => ({
      ...(orderId ? {} : historyFilters),
      order_id: orderId ?? undefined,
      limit: 50,
    }),
    [historyFilters, orderId],
  )
  const ordersQuery = usePaperOrders(orderFilters, {
    enabled: kind === 'orders' && active,
  })
  const orderScope = `orders:${JSON.stringify(orderFilters)}`
  const orderPages = useCursorPages({
    scope: orderScope,
    baseRows: ordersQuery.data?.orders ?? [],
    baseCursor: ordersQuery.data?.next_cursor ?? null,
    fetchPage: async (cursor) => {
      const page = await paperApi.getOrders({ ...orderFilters, cursor })
      return { rows: page.orders, nextCursor: page.next_cursor }
    },
    keyOf: (row) => row.order_id,
  })

  const isRecordTab =
    kind === 'fills' || kind === 'cash-events' || kind === 'corporate-actions'
  const recordKind: PaperRecordKind =
    kind === 'fills'
      ? 'fills'
      : kind === 'cash-events'
        ? 'cash-events'
        : 'corporate-actions'
  const recordFilters = useMemo<PaperRecordFilters>(
    () => ({ ...(kind === 'fills' ? historyFilters : {}), limit: 50 }),
    [kind, historyFilters],
  )
  const recordsQuery = useQuery({
    queryKey: paperKeys.records(recordKind, recordFilters),
    queryFn: () => paperApi.getRecords(recordKind, recordFilters),
    enabled: isRecordTab && active,
  })

  const recordLabel =
    kind === 'fills' ? '成交' : kind === 'cash-events' ? '资金' : '公司行为'

  const recordRows = useMemo<PaperRecordRow[]>(() => {
    const data = recordsQuery.data
    if (kind === 'fills') return data?.fills ?? []
    if (kind === 'cash-events') return data?.cash_events ?? []
    if (kind === 'corporate-actions') return data?.corporate_actions ?? []
    return []
  }, [kind, recordsQuery.data])
  const recordPages = useCursorPages<PaperRecordRow>({
    scope: `${recordKind}:${JSON.stringify(recordFilters)}`,
    baseRows: recordRows,
    baseCursor: recordsQuery.data?.next_cursor ?? null,
    fetchPage: async (cursor) => {
      const page = await paperApi.getRecords(recordKind, { ...recordFilters, cursor })
      const rows: PaperRecordRow[] =
        recordKind === 'fills'
          ? (page.fills ?? [])
          : recordKind === 'cash-events'
            ? (page.cash_events ?? [])
            : (page.corporate_actions ?? [])
      return { rows, nextCursor: page.next_cursor }
    },
    keyOf: (row) => row.id,
  })

  const cancelOrder = async (id: string) => {
    if (cancelling) return
    setCancelling(id)
    setCancelError('')
    try {
      await paperApi.cancelOrder(id)
      // "加载更多" pages are not polled, so reflect the new status immediately;
      // the base page is refreshed by the invalidation below.
      orderPages.patch(id, (row) => ({ ...row, status: 'cancelled' }))
      await invalidatePaperState(queryClient).catch(() => undefined)
      message.success(`已提交撤单：${id}`)
    } catch (caught) {
      setCancelError(describePaperError(caught))
    } finally {
      setCancelling(null)
    }
  }

  if (kind === 'positions') {
    if (positionsQuery.isError) {
      return (
        <section aria-label="持仓记录" className="paper-records">
          <RecordQueryError
            label="持仓"
            error={positionsQuery.error}
            onRetry={() => void positionsQuery.refetch()}
          />
        </section>
      )
    }
    const rows = positionsQuery.data?.positions ?? []
    return (
      <section aria-label="持仓记录" className="paper-records">
        <Typography.Text type="secondary" className="paper-records-note">
          <span>待上市股份不可卖出</span>
          ；卖出委托只使用可卖数量，成本与市值保留服务端十进制字符串。
        </Typography.Text>
        <Table
          size="small"
          pagination={false}
          rowKey="stock_code"
          loading={positionsQuery.isLoading}
          dataSource={rows}
          scroll={{ x: 'max-content' }}
          locale={emptyText('暂无持仓', positionsQuery.isLoading)}
          columns={[
            {
              title: '证券',
              dataIndex: 'stock_code',
              fixed: 'left',
              render: (code: string, row) =>
                row.stock_name ? (
                  <span className="paper-cell-stack">
                    <strong>{row.stock_name}</strong>
                    <small>{code}</small>
                  </span>
                ) : (
                  code
                ),
            },
            { title: '已上市', dataIndex: 'listed_quantity', align: 'right' },
            {
              title: '待上市',
              dataIndex: 'pending_quantity',
              render: (value: number) => `${value}（不可卖出）`,
            },
            { title: '总经济持股', dataIndex: 'economic_quantity' },
            { title: '可卖', dataIndex: 'sellable_quantity' },
            { title: '冻结', dataIndex: 'reserved_quantity' },
            {
              title: '总成本',
              dataIndex: 'total_cost',
              render: (value: string) => formatPaperMoney(value),
            },
            {
              title: '现价（元）',
              dataIndex: 'valuation_price',
              align: 'right',
              render: (price: string | null, row) => (
                <span title={formatTimestamp(row.valuation_at)}>
                  {formatPaperMoney(price)}
                </span>
              ),
            },
            {
              title: '市值 / 权益占比',
              dataIndex: 'market_value',
              align: 'right',
              render: (value: string | null, row) => (
                <span
                  className="paper-cell-stack"
                  title={row.missing_price_reason ?? undefined}
                >
                  <span>{formatPaperMoney(value)}</span>
                  <small>
                    {formatEquityRatioPercent(row.equity_weight ?? null) ?? '—'}
                  </small>
                </span>
              ),
            },
            {
              title: '浮动盈亏 / 盈亏率',
              align: 'right',
              render: (_, row) => {
                const amount = formatPaperMoney(row.gross_unrealized_pnl)
                const rate = formatEquityRatioPercent(row.unrealized_return ?? null)
                const up = Number(amount) > 0
                return (
                  <span className="paper-cell-stack">
                    <span
                      className={
                        up
                          ? 'paper-value-up'
                          : Number(amount) < 0
                            ? 'paper-value-down'
                            : undefined
                      }
                    >
                      {up ? '+' : ''}
                      {amount}
                    </span>
                    <small>
                      {rate ? `${Number.parseFloat(rate) > 0 ? '+' : ''}${rate}` : '—'}
                    </small>
                  </span>
                )
              },
            },
            {
              title: '止损距离',
              dataIndex: 'stop_loss_pct',
              render: (value: string | null) =>
                value != null ? `${ratioToPercentText(value)}%` : '未设置',
            },
            {
              title: '操作',
              key: 'position-actions',
              render: (_, row) => (
                <Space size={4}>
                  {onSell ? (
                    <Button
                      size="small"
                      disabled={row.sellable_quantity <= 0}
                      title={row.sellable_quantity <= 0 ? '没有可卖股份' : undefined}
                      onClick={() => onSell(row.stock_code)}
                    >
                      卖出
                    </Button>
                  ) : null}
                  <Button size="small" onClick={() => setRiskCode(row.stock_code)}>
                    {row.stop_loss_pct != null ? '查看风险设置' : '补充风险设置'}
                  </Button>
                </Space>
              ),
            },
          ]}
        />
        <Drawer
          open={riskCode != null}
          onClose={() => setRiskCode(null)}
          width="min(420px, 100vw)"
          title={riskCode ? `${riskCode} 风险设置` : '风险设置'}
        >
          {riskCode ? (
            <Space direction="vertical" size={12} style={{ width: '100%' }}>
              <Alert
                type="warning"
                showIcon
                message="风险设置对全仓生效"
                description="保存前请确认：该证券全部已上市及待上市持仓共用同一止损距离；如存在已激活委托，请先撤单再修改；保存后本证券现有预检和待审批提议将失效，需要重新预检/重新提议。"
              />
              <RiskSettingsEditor stockCode={riskCode} />
            </Space>
          ) : null}
        </Drawer>
      </section>
    )
  }

  if (kind === 'orders') {
    return (
      <section aria-label="委托记录" className="paper-records">
        {orderId ? (
          <Alert
            type="info"
            showIcon
            message={`已定位订单 ${orderId}`}
            description="仅聚焦该订单，不会自动预检、确认或撤单。"
            action={
              onClearOrder && (
                <Button size="small" onClick={onClearOrder}>
                  查看全部委托
                </Button>
              )
            }
          />
        ) : null}
        <PaperRecordTools
          kind="orders"
          filters={orderFilters}
          onFilter={setHistoryFilters}
          focused={Boolean(orderId)}
        />
        {cancelError ? <Alert type="error" showIcon message={cancelError} /> : null}
        {orderPages.error ? (
          <Alert type="error" showIcon message={orderPages.error} />
        ) : null}
        {ordersQuery.isError ? (
          <RecordQueryError
            label="委托"
            error={ordersQuery.error}
            onRetry={() => void ordersQuery.refetch()}
          />
        ) : (
          <>
            <Table
              size="small"
              pagination={false}
              rowKey="order_id"
              loading={ordersQuery.isLoading}
              dataSource={orderPages.rows}
              scroll={{ x: 'max-content' }}
              locale={emptyText('暂无委托', ordersQuery.isLoading)}
              columns={[
                { title: '订单号', dataIndex: 'order_id' },
                {
                  title: '来源',
                  dataIndex: 'source',
                  render: (value: string) => PAPER_SOURCE_LABELS[value] ?? value,
                },
                {
                  title: '执行模式',
                  dataIndex: 'execution_mode',
                  render: (value: string) => PAPER_MODE_LABELS[value] ?? value,
                },
                {
                  title: '状态',
                  dataIndex: 'status',
                  render: (value: string) =>
                    value === 'pending_approval' ? '待审批' : value,
                },
                { title: '证券', dataIndex: 'stock_code' },
                {
                  title: '方向',
                  dataIndex: 'side',
                  render: (value: string) => (value === 'buy' ? '买入' : '卖出'),
                },
                { title: '数量', dataIndex: 'quantity' },
                {
                  title: '限价',
                  dataIndex: 'limit_price',
                  render: (value: string | null) => formatPaperMoney(value),
                },
                {
                  title: '有效期',
                  dataIndex: 'valid_until',
                  render: (value: string | null) => formatTimestamp(value),
                },
                {
                  title: '操作',
                  key: 'actions',
                  render: (_, row) => {
                    // The backend accepts cancel for open/approved/pending_approval;
                    // cancelling a pending order also expires its linked approval.
                    if (
                      row.status === 'open' ||
                      row.status === 'approved' ||
                      row.status === 'pending_approval'
                    ) {
                      const pendingApproval = row.status === 'pending_approval'
                      return (
                        <Space size={4}>
                          {pendingApproval && row.run_id && row.approval_id != null ? (
                            <Button size="small" onClick={() => setApprovalOrder(row)}>
                              查看审批
                            </Button>
                          ) : null}
                          <Button
                            size="small"
                            danger
                            title={
                              pendingApproval
                                ? '取消待审批委托（同时使审批失效）'
                                : undefined
                            }
                            loading={cancelling === row.order_id}
                            onClick={() => void cancelOrder(row.order_id)}
                          >
                            撤单
                          </Button>
                        </Space>
                      )
                    }
                    return <Tag>{row.status}</Tag>
                  },
                },
              ]}
            />
            <LoadMoreButton
              cursor={orderPages.cursor}
              loading={orderPages.loading}
              onClick={() => void orderPages.loadMore()}
            />
          </>
        )}
        {approvalOrder && (
          <PaperApprovalDrawer
            order={approvalOrder}
            onClose={() => setApprovalOrder(null)}
            onDecided={orderPages.reset}
          />
        )}
      </section>
    )
  }

  if (isRecordTab && recordsQuery.isError) {
    return (
      <section aria-label={`${recordLabel}记录`} className="paper-records">
        {kind === 'fills' && (
          <PaperRecordTools
            kind="fills"
            filters={recordFilters}
            onFilter={setHistoryFilters}
          />
        )}
        {kind === 'corporate-actions' ? (
          <div className="paper-records-disclosure">
            <strong>税务披露</strong>
            <span>{taxDisclosure ?? '税务假设以服务端披露为准。'}</span>
          </div>
        ) : null}
        <RecordQueryError
          label={recordLabel}
          error={recordsQuery.error}
          onRetry={() => void recordsQuery.refetch()}
        />
      </section>
    )
  }

  if (kind === 'fills') {
    return (
      <section aria-label="成交记录" className="paper-records">
        <PaperRecordTools
          kind="fills"
          filters={recordFilters}
          onFilter={setHistoryFilters}
        />
        {recordPages.error ? (
          <Alert type="error" showIcon message={recordPages.error} />
        ) : null}
        <Table
          size="small"
          pagination={false}
          rowKey="id"
          loading={recordsQuery.isLoading}
          dataSource={recordPages.rows}
          scroll={{ x: 'max-content' }}
          locale={emptyText('暂无成交', recordsQuery.isLoading)}
          columns={[
            { title: '成交编号', dataIndex: 'id' },
            { title: '订单', dataIndex: 'order_id' },
            { title: '证券', dataIndex: 'stock_code' },
            {
              title: '方向',
              dataIndex: 'side',
              render: (value: string) => (value === 'buy' ? '买入' : '卖出'),
            },
            {
              title: '价格',
              dataIndex: 'price',
              render: (value: string) => formatPaperMoney(value),
            },
            { title: '数量', dataIndex: 'quantity' },
            {
              title: '费用合计',
              dataIndex: 'total_fees',
              render: (value: string) => formatPaperMoney(value),
            },
            { title: '成交日', dataIndex: 'trade_date' },
            {
              title: '来源 / 模式',
              key: 'trace',
              render: (_, row) => {
                const fill = row as PaperFillRecord
                return `${PAPER_SOURCE_LABELS[fill.source] ?? fill.source} / ${PAPER_MODE_LABELS[fill.execution_mode] ?? fill.execution_mode}`
              },
            },
          ]}
        />
        <LoadMoreButton
          cursor={recordPages.cursor}
          loading={recordPages.loading}
          onClick={() => void recordPages.loadMore()}
        />
      </section>
    )
  }

  if (kind === 'cash-events') {
    return (
      <section aria-label="资金记录" className="paper-records">
        {recordPages.error ? (
          <Alert type="error" showIcon message={recordPages.error} />
        ) : null}
        <Table
          size="small"
          pagination={false}
          rowKey="id"
          loading={recordsQuery.isLoading}
          dataSource={recordPages.rows}
          scroll={{ x: 'max-content' }}
          locale={emptyText('暂无资金记录', recordsQuery.isLoading)}
          columns={[
            { title: '序号', dataIndex: 'seq' },
            { title: '类型', dataIndex: 'event_type' },
            {
              title: '金额',
              dataIndex: 'amount',
              render: (value: string) => formatPaperMoney(value),
            },
            {
              title: '订单',
              dataIndex: 'order_id',
              render: (value: string | null) => value ?? '—',
            },
            {
              title: '时间',
              dataIndex: 'created_at',
              render: (value: string | null) => formatTimestamp(value),
            },
          ]}
        />
        <LoadMoreButton
          cursor={recordPages.cursor}
          loading={recordPages.loading}
          onClick={() => void recordPages.loadMore()}
        />
      </section>
    )
  }

  return (
    <section aria-label="公司行为记录" className="paper-records">
      <div className="paper-records-disclosure">
        <strong>税务披露</strong>
        <span>{taxDisclosure ?? '税务假设以服务端披露为准。'}</span>
      </div>
      {recordPages.error ? (
        <Alert type="error" showIcon message={recordPages.error} />
      ) : null}
      <Table
        size="small"
        pagination={false}
        rowKey="id"
        loading={recordsQuery.isLoading}
        dataSource={recordPages.rows}
        scroll={{ x: 'max-content' }}
        locale={emptyText('暂无公司行为记录', recordsQuery.isLoading)}
        columns={[
          { title: '证券', dataIndex: 'stock_code' },
          { title: '类型', dataIndex: 'action_type' },
          { title: '登记日', dataIndex: 'record_date' },
          { title: '除权日', dataIndex: 'ex_date' },
          { title: '支付日', dataIndex: 'pay_date' },
          { title: '上市日', dataIndex: 'listing_date' },
          {
            title: '每股现金',
            dataIndex: 'cash_per_share',
            render: (value: string) => formatPaperMoney(value),
          },
          {
            title: '送股比例',
            dataIndex: 'bonus_ratio',
            render: (value: string) => formatPaperMoney(value),
          },
          {
            title: '应收红利',
            dataIndex: 'receivable_cash',
            render: (value: string) => formatPaperMoney(value),
          },
          { title: '待上市股份', dataIndex: 'pending_shares' },
          { title: '税率', dataIndex: 'tax_rate' },
          { title: '状态', dataIndex: 'status' },
          {
            title: '未解决原因',
            dataIndex: 'unresolved_reason',
            render: (value: string | null) => value ?? '—',
          },
        ]}
      />
      <LoadMoreButton
        cursor={recordPages.cursor}
        loading={recordPages.loading}
        onClick={() => void recordPages.loadMore()}
      />
    </section>
  )
}
