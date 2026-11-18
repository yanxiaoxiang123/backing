import { beforeEach, describe, expect, it, vi } from 'vitest'
import { QueryClient } from '@tanstack/react-query'
import api from './api'
import { getHistoricalCompanyActions, invalidatePaperState, paperApi } from './paper'
import type { OrderIntent, OrderView } from '../types/paper'

vi.mock('./api', () => ({
  default: { get: vi.fn(), post: vi.fn() },
}))

const mockApi = api as unknown as {
  get: ReturnType<typeof vi.fn>
  post: ReturnType<typeof vi.fn>
}

const order = {
  order_id: 'ord-1',
  source: 'manual',
  execution_mode: 'intraday_snapshot',
  status: 'open',
  stock_code: 'sh.600000',
  side: 'buy',
  quantity: 100,
  limit_price: '10.0100',
  valid_until: '2026-11-17T07:00:00Z',
  economic_fingerprint: 'fingerprint-1',
  run_id: null,
  approval_id: null,
} as OrderView

const intent: OrderIntent = {
  stock_code: 'sh.600000',
  side: 'buy',
  quantity: 100,
  limit_price: '10.0100',
  execution_mode: 'intraday_snapshot',
}

function serverError(status: number, code: string) {
  return Object.assign(new Error(`${status} ${code}`), {
    response: { status, data: { error: { code, message: code } } },
  })
}

describe('paperApi decimal and idempotency contract', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('test_confirm_preserves_decimal_strings_and_idempotency_header', async () => {
    mockApi.post.mockResolvedValue({ data: order })
    const input = { intent, preview_id: 'preview-1' }

    await paperApi.confirmOrder(input, 'idem-001')
    // A retry of the same economic intent keeps the original key.
    await paperApi.confirmOrder(input, 'idem-001')

    expect(mockApi.post).toHaveBeenCalledTimes(2)
    for (const call of mockApi.post.mock.calls) {
      expect(call[0]).toBe('/paper/orders')
      expect(call[2]).toEqual({ headers: { 'Idempotency-Key': 'idem-001' } })
      const body = call[1] as typeof input
      expect(body.intent.limit_price).toBe('10.0100')
      expect(typeof body.intent.limit_price).toBe('string')
      expect(body.intent.quantity).toBe(100)
      expect(body.intent.execution_mode).toBe('intraday_snapshot')
      expect(body.preview_id).toBe('preview-1')
    }
  })

  it('test_preview_and_risk_setting_keep_decimal_strings', async () => {
    mockApi.post.mockResolvedValueOnce({ data: { preview_id: 'preview-1' } })
    await paperApi.previewOrder(intent)

    expect(mockApi.post).toHaveBeenLastCalledWith('/paper/orders/preview', intent)
    const previewBody = mockApi.post.mock.calls[0][1] as OrderIntent
    expect(previewBody.limit_price).toBe('10.0100')
    expect(typeof previewBody.limit_price).toBe('string')

    mockApi.post.mockResolvedValueOnce({
      data: { version: 4, stops: { 'sh.600000': '0.0500' } },
    })
    await paperApi.saveRiskSetting({
      stock_code: 'sh.600000',
      stop_loss_pct: '0.0500',
      expected_version: 3,
    })

    expect(mockApi.post).toHaveBeenLastCalledWith('/paper/risk-settings', {
      stock_code: 'sh.600000',
      stop_loss_pct: '0.0500',
      expected_version: 3,
    })
    const riskBody = mockApi.post.mock.calls[1][1] as { stop_loss_pct: string }
    expect(riskBody.stop_loss_pct).toBe('0.0500')
    expect(typeof riskBody.stop_loss_pct).toBe('string')
  })

  it('test_order_and_record_pages_keep_wrapper_and_filters', async () => {
    mockApi.get.mockResolvedValueOnce({
      data: { orders: [order], next_cursor: 'cursor-2' },
    })

    const page = await paperApi.getOrders({ status: 'open', limit: 20 })
    expect(mockApi.get).toHaveBeenLastCalledWith('/paper/orders', {
      params: { status: 'open', limit: 20 },
    })
    expect(page).toEqual({ orders: [order], next_cursor: 'cursor-2' })

    // 无显式分页时也带 limit，确保后端返回新版 orders 包装而不是旧数组。
    mockApi.get.mockResolvedValueOnce({
      data: { orders: [], next_cursor: null },
    })
    await paperApi.getOrders()
    expect(mockApi.get).toHaveBeenLastCalledWith('/paper/orders', {
      params: { limit: 50 },
    })

    mockApi.get.mockResolvedValueOnce({
      data: { cash_events: [], next_cursor: null },
    })
    await paperApi.getRecords('cash-events', {
      date_from: '2026-11-01',
      limit: 10,
    })
    expect(mockApi.get).toHaveBeenLastCalledWith('/paper/cash-events', {
      params: { date_from: '2026-11-01', limit: 10 },
    })
  })

  it('test_503_and_409_keep_server_error_codes', async () => {
    const busy = serverError(409, 'paper_ledger_busy')
    mockApi.post.mockRejectedValueOnce(busy)
    await expect(paperApi.cancelOrder('ord-1')).rejects.toBe(busy)
    expect(busy.response.status).toBe(409)
    expect(busy.response.data.error.code).toBe('paper_ledger_busy')

    const incompatible = serverError(409, 'intraday_mode_incompatible')
    mockApi.get.mockRejectedValueOnce(incompatible)
    await expect(paperApi.getPositions()).rejects.toBe(incompatible)
    expect(incompatible.response.data.error.code).toBe('intraday_mode_incompatible')

    const unavailable = serverError(503, 'provider_unavailable')
    mockApi.post.mockRejectedValueOnce(unavailable)
    await expect(paperApi.previewOrder(intent)).rejects.toBe(unavailable)
    expect(unavailable.response.status).toBe(503)
    expect(unavailable.response.data.error.code).toBe('provider_unavailable')

    const invalidCursor = serverError(422, 'invalid_cursor')
    mockApi.get.mockRejectedValueOnce(invalidCursor)
    await expect(paperApi.getOrders({ cursor: 'stale' })).rejects.toBe(invalidCursor)
    expect(invalidCursor.response.data.error.code).toBe('invalid_cursor')
  })

  it('test_mutation_invalidates_all_affected_paper_queries', async () => {
    mockApi.post.mockResolvedValue({ data: order })
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })
    const invalidate = vi.spyOn(client, 'invalidateQueries')

    await paperApi.confirmOrder({ intent, preview_id: 'preview-1' }, 'idem-002')
    await invalidatePaperState(client)

    const keys = invalidate.mock.calls.map(([options]) =>
      JSON.stringify(options?.queryKey),
    )
    expect(keys).toEqual(
      expect.arrayContaining([
        JSON.stringify(['paper', 'summary']),
        JSON.stringify(['paper', 'positions']),
        JSON.stringify(['paper', 'orders']),
        JSON.stringify(['paper', 'fills']),
        JSON.stringify(['paper', 'cash-events']),
        JSON.stringify(['paper', 'equity']),
        JSON.stringify(['paper', 'corporate-actions']),
        JSON.stringify(['paper', 'risk-settings']),
        JSON.stringify(['agent', 'approvals']),
      ]),
    )
  })
})

describe('paperApi historical company-action acknowledgment', () => {
  it('test_set_mode_only_sends_ack_when_explicitly_requested', async () => {
    mockApi.post.mockResolvedValue({
      data: {
        execution_mode: 'intraday_snapshot',
        paused: false,
        revision: 1,
        blockers: [],
      },
    })

    await paperApi.setMode('intraday_snapshot')
    expect(mockApi.post).toHaveBeenLastCalledWith('/paper/account/mode', {
      execution_mode: 'intraday_snapshot',
    })

    await paperApi.setMode('intraday_snapshot', {
      acknowledgeHistoricalCompanyActions: true,
    })
    expect(mockApi.post).toHaveBeenLastCalledWith('/paper/account/mode', {
      execution_mode: 'intraday_snapshot',
      acknowledge_historical_company_actions: true,
    })
  })

  it('test_structured_historical_conflict_is_extracted', () => {
    const actions = [
      {
        stock_code: 'sh.600000',
        record_date: '2026-10-01',
        ex_date: '2026-10-02',
        action_type: 'cash_dividend',
        business_key: 'hist-1',
      },
    ]
    const conflict = Object.assign(new Error('409'), {
      response: {
        status: 409,
        data: {
          error: {
            code: 'historical_company_actions_required',
            message: 'acknowledge',
            historical_company_actions: actions,
          },
        },
      },
    })
    expect(getHistoricalCompanyActions(conflict)).toEqual(actions)
    expect(
      getHistoricalCompanyActions(serverError(409, 'corporate_action_unresolved')),
    ).toBeNull()
    expect(getHistoricalCompanyActions(new Error('boom'))).toBeNull()
  })
})
