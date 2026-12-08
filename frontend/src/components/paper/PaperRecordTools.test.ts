import { describe, expect, it, vi } from 'vitest'
import { paperApi } from '../../services/paper'
import type { OrderView } from '../../types/paper'
import { buildTradeCsv, fetchTradeExport } from './PaperRecordTools'

vi.mock('../../services/paper', () => ({
  paperApi: { getOrders: vi.fn(), getRecords: vi.fn() },
}))

const order: OrderView = {
  order_id: 'order-1',
  source: 'manual',
  execution_mode: 'intraday_snapshot',
  status: 'filled',
  stock_code: 'sh.600000',
  side: 'buy',
  quantity: 100,
  limit_price: '10.0275',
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
}

describe('paper trade exports', () => {
  it('preserves decimal text and quotes formula-like spreadsheet fields', () => {
    const csv = buildTradeCsv('orders', [{ ...order, order_id: '=SUM("A1")' }])
    expect(csv.charCodeAt(0)).toBe(0xfeff)
    expect(csv).toContain(`"'=SUM(""A1"")"`)
    expect(csv).toContain('"10.0275"')
  })

  it('walks every matching server page with the same filters', async () => {
    vi.mocked(paperApi.getOrders)
      .mockResolvedValueOnce({ orders: [order], next_cursor: 'next-page' })
      .mockResolvedValueOnce({
        orders: [{ ...order, order_id: 'order-2' }],
        next_cursor: null,
      })
    const csv = await fetchTradeExport('orders', {
      stock_code: 'sh.600000',
      status: 'filled',
    })
    expect(csv).toContain('order-1')
    expect(csv).toContain('order-2')
    expect(paperApi.getOrders).toHaveBeenNthCalledWith(2, {
      stock_code: 'sh.600000',
      status: 'filled',
      cursor: 'next-page',
      limit: 100,
    })
  })
})
