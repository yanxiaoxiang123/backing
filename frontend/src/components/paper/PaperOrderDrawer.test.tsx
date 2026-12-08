import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { useState, type ReactNode } from 'react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { PaperOrderDrawer } from './PaperOrderDrawer'
import { invalidatePaperState, paperApi } from '../../services/paper'
import { paperKeys } from '../../services/queryKeys'
import type { OrderView, PreviewView } from '../../types/paper'

vi.mock('../../services/paper', () => ({
  paperApi: {
    previewOrder: vi.fn(),
    confirmOrder: vi.fn(),
    getRiskSettings: vi.fn(),
    getBuyQuote: vi.fn(),
  },
  invalidatePaperState: vi.fn(),
}))

const mockedPreview = vi.mocked(paperApi.previewOrder)
const mockedConfirm = vi.mocked(paperApi.confirmOrder)
const mockedSettings = vi.mocked(paperApi.getRiskSettings)
const mockedInvalidate = vi.mocked(invalidatePaperState)
const mockedQuote = vi.mocked(paperApi.getBuyQuote)

function buyQuote(price = '10.2500', usable = true) {
  return {
    stock_code: 'sh.600000',
    stock_name: '浦发银行',
    last_price: price,
    change_percent: '2.5000',
    market_at: new Date(Date.now() - 1000).toISOString(),
    usable_until: usable ? new Date(Date.now() + 9000).toISOString() : null,
    reason: usable ? null : 'quote_age_out_of_bounds',
  }
}

const order: OrderView = {
  order_id: 'mo-1',
  source: 'manual',
  execution_mode: 'intraday_snapshot',
  status: 'open',
  stock_code: 'sh.600000',
  side: 'buy',
  quantity: 1000,
  limit_price: '10',
  valid_until: null,
  economic_fingerprint: 'fp-1',
  authorization_id: 1,
  risk_check_id: 1,
  quote_evidence_id: 1,
  run_id: null,
  approval_id: null,
  risk_artifact_id: null,
  target_trade_date: null,
  trigger_note: null,
  created_at: null,
  activated_at: null,
  expires_at: null,
}

function preview(overrides: Partial<PreviewView> = {}): PreviewView {
  return {
    preview_id: 'pv-1',
    expires_at: new Date(Date.now() + 30_000).toISOString(),
    economic_fingerprint: 'fp-1',
    account_revision: 1,
    risk_settings_version: 3,
    risk: {
      allowed: true,
      reason_code: null,
      required_cash: '10010.00',
      available_cash: '1000000.0000',
      estimated_fees: {
        commission: '5.0000',
        stamp_tax: '0.0000',
        transfer_fee: '0.1000',
        total: '5.1000',
      },
      stop_risk: '50.00',
      engine_version: 'intraday-risk-v1',
      policy_version: 'policy-v1',
      settings_version: 3,
      cash: '1000000.0000',
      reserved_cash: '0.0000',
      position: { listed: 0, pending: 0, economic: 0 },
      sellable_shares: 1000,
      quote: {
        source_id: 'tencent',
        vendor: 'tencent',
        last_price: '10.25',
        market_at: '2026-11-17T02:00:00+00:00',
        received_at: '2026-11-17T02:00:01+00:00',
        fingerprint: 'quote-1',
        stale: false,
      },
    },
    ...overrides,
  }
}

function apiError(code: string, message: string, status = 409): unknown {
  return Object.assign(new Error(message), {
    isAxiosError: true,
    response: { status, data: { error: { code, message } } },
  })
}

function timeoutError(): unknown {
  return Object.assign(new Error('timeout of 120000ms exceeded'), {
    isAxiosError: true,
    code: 'ECONNABORTED',
    response: undefined,
  })
}

function renderDrawer(
  props: {
    stockCode?: string
    side?: 'buy' | 'sell'
    onCompleted?: (order: OrderView) => void
  } = {},
) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity } },
  })
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>
  }
  const onClose = vi.fn()
  render(
    <PaperOrderDrawer
      open
      stockCode={props.stockCode ?? 'sh.600000'}
      side={props.side ?? 'buy'}
      onClose={onClose}
      onCompleted={props.onCompleted}
      availableCash="1000000.0000"
    />,
    { wrapper: Wrapper },
  )
  return { onClose, client }
}

async function fillIntent(
  user: ReturnType<typeof userEvent.setup>,
  quantity = '1000',
  price = '10.00',
) {
  const quantityInput = screen.getByLabelText('数量（股）')
  const priceInput = screen.getByLabelText('限价（元）')
  await user.clear(quantityInput)
  await user.type(quantityInput, quantity)
  await user.clear(priceInput)
  await user.type(priceInput, price)
}

beforeEach(() => {
  mockedPreview.mockReset()
  mockedConfirm.mockReset()
  mockedSettings.mockReset()
  mockedInvalidate.mockReset()
  mockedQuote.mockReset().mockResolvedValue(buyQuote('10.2500', false))
  mockedSettings.mockResolvedValue({ version: 3, stops: { 'sh.600000': '0.0500' } })
  mockedInvalidate.mockResolvedValue(undefined)
})

describe('PaperOrderDrawer', () => {
  it('test_preview_is_read_only_until_explicit_confirm', async () => {
    mockedPreview.mockResolvedValue(preview())
    mockedConfirm.mockResolvedValue(order)
    const onCompleted = vi.fn()
    renderDrawer({ onCompleted })
    const user = userEvent.setup()
    await fillIntent(user)

    await user.click(screen.getByRole('button', { name: '预检' }))

    await waitFor(() =>
      expect(mockedPreview).toHaveBeenCalledWith({
        stock_code: 'sh.600000',
        side: 'buy',
        quantity: 1000,
        limit_price: '10',
        execution_mode: 'intraday_snapshot',
      }),
    )
    expect(mockedConfirm).not.toHaveBeenCalled()
    expect(await screen.findByText('5.10')).toBeInTheDocument()
    expect(screen.getByText(/snapshot-limit-v1/)).toBeInTheDocument()
    expect(screen.getByText(/止损距离仅用于风险测算，不会自动卖出/)).toBeInTheDocument()
    expect(screen.getByText(/未模拟红利差异税/)).toBeInTheDocument()
    expect(screen.getByText(/tencent/)).toBeInTheDocument()
    expect(
      screen.getByText(/将提交：sh\.600000 · 买入 1000 股 · 限价 10\.00/),
    ).toBeInTheDocument()

    const confirmButton = screen.getByRole('button', { name: '确认模拟买入' })
    expect(confirmButton).toBeEnabled()
    await user.click(confirmButton)

    await waitFor(() =>
      expect(mockedConfirm).toHaveBeenCalledWith(
        {
          intent: {
            stock_code: 'sh.600000',
            side: 'buy',
            quantity: 1000,
            limit_price: '10',
            execution_mode: 'intraday_snapshot',
          },
          preview_id: 'pv-1',
        },
        expect.any(String),
      ),
    )
    expect(mockedPreview).toHaveBeenCalledTimes(1)
    expect(onCompleted).toHaveBeenCalledWith(order)
    expect(mockedInvalidate).toHaveBeenCalledTimes(1)
  })

  it('test_change_intent_discards_preview_and_rotates_key', async () => {
    mockedPreview.mockResolvedValue(preview())
    mockedConfirm.mockRejectedValue(
      apiError('preview_stale', 'preview_stale: account changed'),
    )
    renderDrawer()
    const user = userEvent.setup()
    await fillIntent(user)

    const confirmAndReadKey = async (): Promise<string> => {
      await user.click(screen.getByRole('button', { name: '预检' }))
      const button = await screen.findByRole('button', { name: '确认模拟买入' })
      await waitFor(() => expect(button).toBeEnabled())
      await user.click(button)
      await waitFor(() => expect(mockedConfirm).toHaveBeenCalled())
      const calls = mockedConfirm.mock.calls
      return String(calls[calls.length - 1]?.[1])
    }

    const firstKey = await confirmAndReadKey()

    // A timeout keeps the same economic intent and key; refreshing the preview
    // for the same intent must keep that key too.
    mockedConfirm.mockRejectedValueOnce(timeoutError())
    await user.click(screen.getByRole('button', { name: '预检' }))
    await user.click(await screen.findByRole('button', { name: '确认模拟买入' }))
    await waitFor(() =>
      expect(screen.getByText(/无法确认委托是否已受理/)).toBeInTheDocument(),
    )
    await user.click(screen.getByRole('button', { name: '确认模拟买入' }))
    await waitFor(() => expect(mockedConfirm).toHaveBeenCalledTimes(3))
    expect(mockedConfirm.mock.calls[mockedConfirm.mock.calls.length - 1]?.[1]).toBe(
      firstKey,
    )

    await user.click(screen.getByRole('button', { name: '预检' }))
    await user.click(await screen.findByRole('button', { name: '确认模拟买入' }))
    await waitFor(() => expect(mockedConfirm).toHaveBeenCalledTimes(4))
    expect(mockedConfirm.mock.calls[mockedConfirm.mock.calls.length - 1]?.[1]).toBe(
      firstKey,
    )

    // Every economic parameter change discards the preview and rotates the key.
    const rotateFor = async (
      mutate: () => Promise<void>,
      label = '确认模拟买入',
    ): Promise<string> => {
      await mutate()
      expect(screen.queryByRole('button', { name: label })).not.toBeInTheDocument()
      await user.click(screen.getByRole('button', { name: '预检' }))
      const button = await screen.findByRole('button', { name: label })
      await waitFor(() => expect(button).toBeEnabled())
      await user.click(button)
      await waitFor(() => expect(mockedConfirm).toHaveBeenCalled())
      return String(mockedConfirm.mock.calls[mockedConfirm.mock.calls.length - 1]?.[1])
    }

    const quantityKey = await rotateFor(async () => {
      const quantityInput = screen.getByLabelText('数量（股）')
      await user.clear(quantityInput)
      await user.type(quantityInput, '2000')
    })
    expect(quantityKey).not.toBe(firstKey)

    const priceKey = await rotateFor(async () => {
      const priceInput = screen.getByLabelText('限价（元）')
      await user.clear(priceInput)
      await user.type(priceInput, '10.50')
    })
    expect(priceKey).not.toBe(quantityKey)
    expect(priceKey).not.toBe(firstKey)

    const sideKey = await rotateFor(async () => {
      await user.click(screen.getByText('卖出'))
    }, '确认模拟卖出')
    expect(sideKey).not.toBe(priceKey)

    const stockKey = await rotateFor(async () => {
      const codeInput = screen.getByLabelText('证券代码')
      await user.clear(codeInput)
      await user.type(codeInput, 'sz.000002')
    }, '确认模拟卖出')
    expect(stockKey).not.toBe(sideKey)
    expect(new Set([firstKey, quantityKey, priceKey, sideKey, stockKey]).size).toBe(5)
  })

  it('test_expired_stale_paused_and_t1_errors_keep_input', async () => {
    const expired = preview({
      expires_at: new Date(Date.now() - 1000).toISOString(),
    })
    mockedPreview.mockResolvedValueOnce(expired).mockResolvedValue(preview())
    renderDrawer()
    const user = userEvent.setup()
    await fillIntent(user, '1000', '10.00')

    await user.click(screen.getByRole('button', { name: '预检' }))
    expect(await screen.findByText(/预检已过期/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '确认模拟买入' })).toBeDisabled()

    const assertInputKept = () => {
      expect(screen.getByLabelText('数量（股）')).toHaveValue('1000')
      expect(screen.getByLabelText('限价（元）')).toHaveValue('10')
    }

    mockedConfirm.mockRejectedValueOnce(
      apiError('preview_stale', 'preview_stale: account changed since preview'),
    )
    await user.click(screen.getByRole('button', { name: '预检' }))
    await user.click(await screen.findByRole('button', { name: '确认模拟买入' }))
    expect(await screen.findByText(/请重新预检/)).toBeInTheDocument()
    assertInputKept()

    mockedConfirm.mockRejectedValueOnce(
      apiError('paper_paused', 'paper_paused: new orders are paused'),
    )
    await user.click(screen.getByRole('button', { name: '预检' }))
    await user.click(await screen.findByRole('button', { name: '确认模拟买入' }))
    expect(await screen.findByText(/已暂停新报单/)).toBeInTheDocument()
    assertInputKept()

    mockedConfirm.mockRejectedValueOnce(
      apiError(
        'paper_order_not_executable',
        'preview_rejected:sell_availability_missing: T+1 shares are not sellable',
      ),
    )
    await user.click(screen.getByRole('button', { name: '预检' }))
    await user.click(await screen.findByRole('button', { name: '确认模拟买入' }))
    expect(await screen.findByText(/T\+1/)).toBeInTheDocument()
    assertInputKept()

    expect(screen.queryByText(/委托已报/)).not.toBeInTheDocument()
  })

  it('prefills a fresh buy quote before preview and preserves manual limits during updates', async () => {
    mockedQuote.mockResolvedValueOnce(buyQuote()).mockResolvedValue(buyQuote('10.3000'))
    const { client } = renderDrawer()
    const user = userEvent.setup()
    const price = screen.getByLabelText('限价（元）')
    await waitFor(() => expect(price).toHaveValue('10.25'))
    expect(screen.getByText(/浦发银行/)).toBeInTheDocument()
    expect(screen.getByLabelText('数量（股）')).toHaveValue('')
    expect(mockedPreview).not.toHaveBeenCalled()
    await fillIntent(user, '1000', '9')

    await act(async () =>
      client.invalidateQueries({ queryKey: ['paper', 'buy-quote'] }),
    )
    expect(await screen.findByText('10.30 元')).toBeInTheDocument()
    expect(price).toHaveValue('9')
    await user.click(screen.getByRole('button', { name: '填入当前价' }))

    expect(price).toHaveValue('10.3')
    expect(mockedPreview).not.toHaveBeenCalled()
    expect(mockedConfirm).not.toHaveBeenCalled()
  })

  it('does not overwrite a limit entered while the first quote is still loading', async () => {
    let releaseQuote: (quote: ReturnType<typeof buyQuote>) => void = () => undefined
    mockedQuote.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          releaseQuote = resolve
        }),
    )
    renderDrawer()
    const user = userEvent.setup()
    await user.type(screen.getByLabelText('限价（元）'), '9.88')

    await act(async () => releaseQuote(buyQuote()))

    expect(await screen.findByText('10.25 元')).toBeInTheDocument()
    expect(screen.getByLabelText('限价（元）')).toHaveValue('9.88')
    expect(mockedPreview).not.toHaveBeenCalled()
  })

  it('does not default to an old quote and leaves manual limits available', async () => {
    renderDrawer()
    expect(await screen.findByText(/报价已过期/)).toBeInTheDocument()
    expect(screen.getByLabelText('限价（元）')).toHaveValue('')
    expect(screen.getByRole('button', { name: '填入当前价' })).toBeDisabled()
    expect(mockedPreview).not.toHaveBeenCalled()
  })

  it('keeps the sell drawer unchanged: it can copy the price after a preview', async () => {
    mockedPreview.mockResolvedValue(preview())
    renderDrawer({ side: 'sell' })
    const user = userEvent.setup()
    await fillIntent(user, '1000', '9.00')
    await user.click(screen.getByRole('button', { name: '预检' }))
    await screen.findByRole('button', { name: '确认模拟卖出' })
    await user.click(screen.getByRole('button', { name: '填入当前价' }))
    expect(screen.getByLabelText('限价（元）')).toHaveValue('10.25')
    expect(mockedQuote).not.toHaveBeenCalled()
    expect(mockedConfirm).not.toHaveBeenCalled()
  })

  it('test_confirmation_button_keyboard_reachable', async () => {
    mockedPreview.mockResolvedValue(preview())
    mockedConfirm.mockResolvedValue(order)
    renderDrawer()
    const user = userEvent.setup()
    await fillIntent(user)
    await user.click(screen.getByRole('button', { name: '预检' }))

    const confirmButton = await screen.findByRole('button', {
      name: '确认模拟买入',
    })
    expect(confirmButton).toBeEnabled()
    confirmButton.focus()
    expect(confirmButton).toHaveFocus()
    await user.keyboard('{Enter}')

    await waitFor(() => expect(mockedConfirm).toHaveBeenCalledTimes(1))
  })

  it('test_missing_allowed_flag_does_not_authorize_confirmation', async () => {
    mockedPreview.mockResolvedValue(
      preview({
        risk: { ...preview().risk, allowed: undefined },
      }),
    )
    renderDrawer()
    const user = userEvent.setup()
    await fillIntent(user)
    await user.click(screen.getByRole('button', { name: '预检' }))

    const confirmButton = await screen.findByRole('button', {
      name: '确认模拟买入',
    })
    expect(confirmButton).toBeDisabled()
    expect(mockedConfirm).not.toHaveBeenCalled()
  })

  it('test_settings_version_change_disables_confirmation', async () => {
    mockedPreview.mockResolvedValue(preview())
    const { client } = renderDrawer()
    const user = userEvent.setup()
    await fillIntent(user)
    await user.click(screen.getByRole('button', { name: '预检' }))
    const confirmButton = await screen.findByRole('button', { name: '确认模拟买入' })
    await waitFor(() => expect(confirmButton).toBeEnabled())

    act(() => {
      client.setQueryData(paperKeys.riskSettings(), {
        version: 4,
        stops: { 'sh.600000': '0.0500' },
      })
    })

    expect(
      await screen.findByText(/风险设置版本已在其他操作中变化/),
    ).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '确认模拟买入' })).toBeDisabled()
    expect(mockedConfirm).not.toHaveBeenCalled()
  })

  it('test_confirm_blocks_duplicate_clicks', async () => {
    mockedPreview.mockResolvedValue(preview())
    let release: (value: OrderView) => void = () => undefined
    mockedConfirm.mockReturnValue(
      new Promise<OrderView>((resolve) => {
        release = resolve
      }),
    )
    renderDrawer()
    const user = userEvent.setup()
    await fillIntent(user)
    await user.click(screen.getByRole('button', { name: '预检' }))
    const confirmButton = await screen.findByRole('button', { name: '确认模拟买入' })

    fireEvent.click(confirmButton)
    fireEvent.click(confirmButton)
    fireEvent.click(confirmButton)
    expect(mockedConfirm).toHaveBeenCalledTimes(1)

    await act(async () => release(order))
    await waitFor(() => expect(screen.getByText(/委托已报/)).toBeInTheDocument())
    expect(mockedConfirm).toHaveBeenCalledTimes(1)
  })

  it('test_sell_without_saved_setting_can_still_preview', async () => {
    mockedSettings.mockResolvedValue({ version: 3, stops: {} })
    mockedPreview.mockResolvedValue(preview())
    renderDrawer({ side: 'sell' })
    const user = userEvent.setup()
    await fillIntent(user)

    expect(screen.queryByText(/买入前须先保存/)).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '预检' }))
    await waitFor(() => expect(mockedPreview).toHaveBeenCalledTimes(1))
    expect(screen.queryByText(/买入前须先保存/)).not.toBeInTheDocument()
  })

  it('test_late_preview_response_cannot_restore_stale_intent', async () => {
    let releasePreview: (value: PreviewView) => void = () => undefined
    mockedPreview.mockImplementationOnce(
      () =>
        new Promise<PreviewView>((resolve) => {
          releasePreview = resolve
        }),
    )
    mockedPreview.mockResolvedValue(preview())
    mockedConfirm.mockResolvedValue(order)
    renderDrawer()
    const user = userEvent.setup()
    await fillIntent(user)

    await user.click(screen.getByRole('button', { name: '预检' }))
    // Edit both economic inputs while the preview request is still pending.
    const quantityInput = screen.getByLabelText('数量（股）')
    await user.clear(quantityInput)
    await user.type(quantityInput, '2000')
    const priceInput = screen.getByLabelText('限价（元）')
    await user.clear(priceInput)
    await user.type(priceInput, '9.5')

    await act(async () => releasePreview(preview()))

    // The late response belongs to the discarded intent and must not bring the
    // confirmation button back.
    expect(
      screen.queryByRole('button', { name: '确认模拟买入' }),
    ).not.toBeInTheDocument()
    expect(mockedConfirm).not.toHaveBeenCalled()

    await user.click(screen.getByRole('button', { name: '预检' }))
    await user.click(await screen.findByRole('button', { name: '确认模拟买入' }))

    await waitFor(() => expect(mockedConfirm).toHaveBeenCalledTimes(1))
    expect(mockedConfirm.mock.calls[0][0].intent).toMatchObject({
      stock_code: 'sh.600000',
      side: 'buy',
      quantity: 2000,
      limit_price: '9.5',
    })
  })

  it('test_parent_stock_change_invalidates_inflight_preview', async () => {
    let releasePreview: (value: PreviewView) => void = () => undefined
    mockedPreview.mockImplementationOnce(
      () =>
        new Promise<PreviewView>((resolve) => {
          releasePreview = resolve
        }),
    )
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: Infinity } },
    })
    function Harness() {
      const [stock, setStock] = useState('sh.600000')
      return (
        <>
          <button type="button" onClick={() => setStock('sz.000002')}>
            切换证券
          </button>
          <PaperOrderDrawer
            open
            stockCode={stock}
            side="buy"
            availableCash="1000000.0000"
            onClose={vi.fn()}
          />
        </>
      )
    }
    function Wrapper({ children }: { children: ReactNode }) {
      return <QueryClientProvider client={client}>{children}</QueryClientProvider>
    }
    render(<Harness />, { wrapper: Wrapper })
    const user = userEvent.setup()
    await fillIntent(user)
    await user.click(screen.getByRole('button', { name: '预检' }))

    await user.click(screen.getByRole('button', { name: '切换证券' }))
    expect(screen.getByRole('dialog')).toHaveAccessibleName('模拟买入委托 · sz.000002')
    expect(screen.getByLabelText('数量（股）')).toHaveValue('')

    await act(async () => releasePreview(preview()))
    expect(
      screen.queryByRole('button', { name: '确认模拟买入' }),
    ).not.toBeInTheDocument()
    expect(mockedConfirm).not.toHaveBeenCalled()
  })
})
