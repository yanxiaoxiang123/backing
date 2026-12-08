import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { decideApproval, listApprovals } from '../../services/agentRuns'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { PaperRecords, type PaperRecordTab } from './PaperRecords'
import { invalidatePaperState, paperApi } from '../../services/paper'
import { paperKeys } from '../../services/queryKeys'
import type { OrderView, PaperPositionView } from '../../types/paper'

vi.mock('../../services/agentRuns', () => ({
  listApprovals: vi.fn(),
  decideApproval: vi.fn(),
}))

vi.mock('../../services/paper', () => ({
  paperApi: {
    getPositions: vi.fn(),
    getOrders: vi.fn(),
    getRecords: vi.fn(),
    cancelOrder: vi.fn(),
    getRiskSettings: vi.fn(),
    saveRiskSetting: vi.fn(),
  },
  invalidatePaperState: vi.fn().mockResolvedValue(undefined),
}))

const position: PaperPositionView = {
  stock_code: 'sh.600000',
  listed_quantity: 1000,
  pending_quantity: 0,
  economic_quantity: 1000,
  sellable_quantity: 1000,
  reserved_quantity: 0,
  total_cost: '10000.0000',
  avg_cost: '10.0000',
  market_value: '10500.0000',
  valuation_price: '10.5000',
  valuation_at: '2026-11-17T02:30:00+00:00',
  gross_unrealized_pnl: '500.0000',
  missing_price_reason: null,
  stop_loss_pct: null,
}

function renderRecords(
  kind: PaperRecordTab,
  { active = true }: { active?: boolean } = {},
) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity } },
  })
  const ui = (isActive: boolean) => (
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <PaperRecords kind={kind} active={isActive} />
      </MemoryRouter>
    </QueryClientProvider>
  )
  const view = render(ui(active))
  return {
    ...view,
    client,
    rerenderActive: (isActive: boolean) => view.rerender(ui(isActive)),
  }
}

function orderRow(overrides: Partial<OrderView> = {}): OrderView {
  return {
    order_id: 'order-a',
    source: 'manual',
    execution_mode: 'intraday_snapshot',
    status: 'open',
    stock_code: 'sh.600000',
    side: 'buy',
    quantity: 100,
    limit_price: '10.0000',
    valid_until: null,
    economic_fingerprint: null,
    authorization_id: null,
    risk_check_id: null,
    quote_evidence_id: null,
    run_id: null,
    approval_id: null,
    risk_artifact_id: null,
    target_trade_date: null,
    trigger_note: null,
    created_at: null,
    activated_at: null,
    expires_at: null,
    ...overrides,
  }
}

const ORDER_BASE_FILTERS = { order_id: undefined, limit: 50 }

beforeEach(() => {
  vi.mocked(paperApi.getPositions)
    .mockReset()
    .mockResolvedValue({ positions: [position] })
  vi.mocked(paperApi.getOrders).mockReset().mockResolvedValue({
    orders: [],
    next_cursor: null,
  })
  vi.mocked(paperApi.getRecords).mockReset().mockResolvedValue({ next_cursor: null })
  vi.mocked(paperApi.getRiskSettings)
    .mockReset()
    .mockResolvedValue({ version: 4, stops: {} })
  vi.mocked(paperApi.cancelOrder)
    .mockReset()
    .mockResolvedValue(orderRow({ order_id: 'cancelled-1', status: 'cancelled' }))
  vi.mocked(invalidatePaperState).mockClear()
})

describe('PaperRecords query failures', () => {
  it('test_positions_query_error_is_not_empty_ledger', async () => {
    vi.mocked(paperApi.getPositions).mockRejectedValue(new Error('持仓接口 503'))
    renderRecords('positions')

    expect(await screen.findByText('持仓读取失败')).toBeInTheDocument()
    expect(screen.getByText('持仓接口 503')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /重\s*试/ })).toBeInTheDocument()
    expect(screen.queryByText('暂无持仓')).not.toBeInTheDocument()
  })

  it('test_orders_query_error_is_not_empty_ledger', async () => {
    vi.mocked(paperApi.getOrders).mockRejectedValue(new Error('委托接口 503'))
    renderRecords('orders')

    expect(await screen.findByText('委托读取失败')).toBeInTheDocument()
    expect(screen.getByText('委托接口 503')).toBeInTheDocument()
    expect(screen.queryByText('暂无委托')).not.toBeInTheDocument()
  })

  it('test_fills_query_error_is_not_empty_ledger', async () => {
    vi.mocked(paperApi.getRecords).mockRejectedValue(new Error('成交接口 503'))
    renderRecords('fills')

    expect(await screen.findByText('成交读取失败')).toBeInTheDocument()
    expect(screen.getByText('成交接口 503')).toBeInTheDocument()
    expect(screen.queryByText('暂无成交')).not.toBeInTheDocument()
  })

  it('test_cash_events_query_error_is_not_empty_ledger', async () => {
    vi.mocked(paperApi.getRecords).mockRejectedValue(new Error('资金接口 503'))
    renderRecords('cash-events')

    expect(await screen.findByText('资金读取失败')).toBeInTheDocument()
    expect(screen.getByText('资金接口 503')).toBeInTheDocument()
    expect(screen.queryByText('暂无资金记录')).not.toBeInTheDocument()
  })

  it('test_corporate_actions_query_error_is_not_empty_ledger', async () => {
    vi.mocked(paperApi.getRecords).mockRejectedValue(new Error('公司行为接口 503'))
    renderRecords('corporate-actions')

    expect(await screen.findByText('公司行为读取失败')).toBeInTheDocument()
    expect(screen.getByText('公司行为接口 503')).toBeInTheDocument()
    expect(screen.queryByText('暂无公司行为记录')).not.toBeInTheDocument()
  })

  it('test_orders_retry_refetches_after_error', async () => {
    const user = userEvent.setup()
    vi.mocked(paperApi.getOrders)
      .mockRejectedValueOnce(new Error('委托接口 503'))
      .mockResolvedValueOnce({ orders: [], next_cursor: null })
    renderRecords('orders')

    expect(await screen.findByText('委托读取失败')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: /重\s*试/ }))

    expect(await screen.findByText('暂无委托')).toBeInTheDocument()
    await waitFor(() => expect(paperApi.getOrders).toHaveBeenCalledTimes(2))
  })

  it('test_orders_load_more_uses_cursor_and_deduplicates', async () => {
    const user = userEvent.setup()
    const baseOrder = {
      order_id: 'order-a',
      source: 'manual',
      execution_mode: 'intraday_snapshot',
      status: 'open',
      stock_code: 'sh.600000',
      side: 'buy',
      quantity: 100,
      limit_price: '10.0000',
      valid_until: null,
      economic_fingerprint: null,
      authorization_id: null,
      risk_check_id: null,
      quote_evidence_id: null,
      run_id: null,
      approval_id: null,
      risk_artifact_id: null,
      target_trade_date: null,
      trigger_note: null,
      created_at: null,
      activated_at: null,
      expires_at: null,
    } as const
    vi.mocked(paperApi.getOrders)
      .mockResolvedValueOnce({
        orders: [baseOrder],
        next_cursor: 'cursor-2',
      })
      .mockResolvedValueOnce({
        // The server may repeat the last row of the previous page; the UI must
        // not render it twice.
        orders: [baseOrder, { ...baseOrder, order_id: 'order-b' }],
        next_cursor: null,
      })
    renderRecords('orders')

    await user.click(await screen.findByRole('button', { name: '加载更多' }))

    expect(await screen.findByText('order-b')).toBeInTheDocument()
    expect(screen.getAllByText('order-a')).toHaveLength(1)
    expect(paperApi.getOrders).toHaveBeenLastCalledWith(
      expect.objectContaining({ cursor: 'cursor-2', limit: 50 }),
    )
    await waitFor(() =>
      expect(
        screen.queryByRole('button', { name: '加载更多' }),
      ).not.toBeInTheDocument(),
    )
  })

  it('test_cancel_on_a_loaded_page_updates_the_row_without_reload', async () => {
    const user = userEvent.setup()
    vi.mocked(paperApi.getOrders)
      .mockResolvedValueOnce({
        orders: [orderRow({ order_id: 'order-a', status: 'filled' })],
        next_cursor: 'cursor-2',
      })
      .mockResolvedValueOnce({
        orders: [orderRow({ order_id: 'order-b', status: 'open' })],
        next_cursor: null,
      })
    renderRecords('orders')

    await user.click(await screen.findByRole('button', { name: '加载更多' }))
    const row = (await screen.findByText('order-b')).closest('tr') as HTMLElement
    await user.click(within(row).getByRole('button', { name: /撤\s*单/ }))

    // The appended page is not polled, so the row must be patched directly;
    // it loses its cancel action without waiting for a refetch.
    await waitFor(() =>
      expect(
        within(row).queryByRole('button', { name: /撤\s*单/ }),
      ).not.toBeInTheDocument(),
    )
    expect(within(row).getAllByText('cancelled').length).toBeGreaterThanOrEqual(1)
    expect(paperApi.cancelOrder).toHaveBeenCalledWith('order-b')
    expect(invalidatePaperState).toHaveBeenCalled()
  })

  it('test_base_cursor_change_clears_pages_loaded_with_load_more', async () => {
    const user = userEvent.setup()
    vi.mocked(paperApi.getOrders)
      .mockResolvedValueOnce({
        orders: [orderRow({ order_id: 'order-a' })],
        next_cursor: 'cursor-2',
      })
      .mockResolvedValueOnce({
        orders: [orderRow({ order_id: 'order-b' })],
        next_cursor: null,
      })
      .mockResolvedValue({
        orders: [orderRow({ order_id: 'order-new' })],
        next_cursor: 'cursor-new',
      })
    const { client } = renderRecords('orders')

    await user.click(await screen.findByRole('button', { name: '加载更多' }))
    expect(await screen.findByText('order-b')).toBeInTheDocument()

    // A new order shifts the polled first page: the old page-2 window no
    // longer aligns with the new cursor, so it must be discarded.
    act(() => {
      client.setQueryData(paperKeys.orders(ORDER_BASE_FILTERS), {
        orders: [orderRow({ order_id: 'order-new' })],
        next_cursor: 'cursor-new',
      })
    })

    await waitFor(() => expect(screen.queryByText('order-b')).not.toBeInTheDocument())
    expect(screen.getByText('order-new')).toBeInTheDocument()
  })

  it('test_pending_approval_exposes_cancel_that_expires_the_approval', async () => {
    const user = userEvent.setup()
    vi.mocked(paperApi.getOrders).mockResolvedValue({
      orders: [
        orderRow({
          order_id: 'pending-1',
          source: 'agent',
          execution_mode: 'daily_open',
          status: 'pending_approval',
          limit_price: null,
          run_id: 'run-1',
          approval_id: 1,
        }),
        orderRow({
          order_id: 'approved-1',
          source: 'agent',
          execution_mode: 'daily_open',
          status: 'approved',
          limit_price: null,
          run_id: 'run-1',
          approval_id: 2,
        }),
      ],
      next_cursor: null,
    })
    renderRecords('orders')

    expect(await screen.findByText('pending-1')).toBeInTheDocument()
    expect(screen.getByText('待审批')).toBeInTheDocument()
    expect(screen.getAllByRole('button', { name: /撤\s*单/ })).toHaveLength(2)

    const pendingRow = screen.getByText('pending-1').closest('tr') as HTMLElement
    const cancel = within(pendingRow).getByRole('button', { name: /撤\s*单/ })
    expect(cancel).toHaveAttribute('title', '取消待审批委托（同时使审批失效）')
    await user.click(cancel)

    // Cancelling an unapproved order makes its approval unusable server-side.
    expect(paperApi.cancelOrder).toHaveBeenCalledWith('pending-1')
  })

  it('only submits an approval after explicitly choosing a decision for the linked order', async () => {
    const user = userEvent.setup()
    vi.mocked(paperApi.getOrders).mockResolvedValue({
      orders: [
        orderRow({
          run_id: 'run-1',
          approval_id: 42,
          status: 'pending_approval',
          source: 'agent',
        }),
      ],
      next_cursor: null,
    })
    vi.mocked(listApprovals).mockResolvedValue([
      {
        id: 42,
        action: '买入',
        summary: '冲高前的小仓位提议',
        order_id: 'order-a',
        status: 'pending',
      },
    ])
    vi.mocked(decideApproval).mockResolvedValue({ status: 'rejected' })
    renderRecords('orders')
    await user.click(await screen.findByRole('button', { name: '查看审批' }))
    expect(await screen.findByText('冲高前的小仓位提议')).toBeInTheDocument()
    expect(decideApproval).not.toHaveBeenCalled()
    await user.click(screen.getByRole('button', { name: '拒绝' }))
    expect(decideApproval).toHaveBeenCalledWith(
      'run-1',
      42,
      'rejected',
      expect.any(QueryClient),
    )
    expect(await screen.findByText('已拒绝')).toBeInTheDocument()
  })

  it('sends stock filters to the server without reusing the previous cursor', async () => {
    const user = userEvent.setup()
    renderRecords('orders')
    await user.type(screen.getByLabelText('证券代码'), '600000')
    await user.click(screen.getByRole('button', { name: /^筛\s*选$/ }))
    await waitFor(() =>
      expect(paperApi.getOrders).toHaveBeenLastCalledWith({
        stock_code: 'sh.600000',
        order_id: undefined,
        limit: 50,
      }),
    )
  })

  it('test_inactive_orders_pane_does_not_fetch_until_selected', async () => {
    const { rerenderActive } = renderRecords('orders', { active: false })

    expect(await screen.findByText('暂无委托')).toBeInTheDocument()
    expect(paperApi.getOrders).not.toHaveBeenCalled()

    rerenderActive(true)

    await waitFor(() => expect(paperApi.getOrders).toHaveBeenCalledTimes(1))
  })

  it('test_risk_setting_save_invalidates_existing_previews_and_proposals', async () => {
    const user = userEvent.setup()
    renderRecords('positions')

    await user.click(await screen.findByRole('button', { name: '补充风险设置' }))

    const copy = await screen.findAllByText(
      /保存后本证券现有预检和待审批提议将失效，需要重新预检\/重新提议/,
    )
    expect(copy.length).toBeGreaterThanOrEqual(2)
  })
})
