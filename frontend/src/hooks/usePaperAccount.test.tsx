import { act, renderHook, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { ReactNode } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { paperApi } from '../services/paper'
import type {
  PaperOrderFilters,
  PaperOrderPage,
  PaperSummaryView,
} from '../types/paper'
import { usePaperAccount } from './usePaperAccount'
import { usePaperOrders } from './usePaperOrders'

vi.mock('../services/paper', () => ({
  paperApi: {
    getSummary: vi.fn(),
    getOrders: vi.fn(),
    getPositions: vi.fn(),
  },
}))

const mockedSummary = vi.mocked(paperApi.getSummary)
const mockedOrders = vi.mocked(paperApi.getOrders)

const summary = { account_id: 'default' } as unknown as PaperSummaryView
const emptyPage: PaperOrderPage = { orders: [], next_cursor: null }

function makeWrapper(): ({ children }: { children: ReactNode }) => ReactNode {
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: Infinity },
    },
  })
  return function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>
  }
}

function setVisibility(state: 'visible' | 'hidden'): void {
  Object.defineProperty(document, 'visibilityState', {
    configurable: true,
    get: () => state,
  })
  Object.defineProperty(document, 'hidden', {
    configurable: true,
    get: () => state === 'hidden',
  })
  document.dispatchEvent(new Event('visibilitychange'))
}

function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>((done) => {
    resolve = done
  })
  return { promise, resolve }
}

beforeEach(() => {
  mockedSummary.mockReset()
  mockedOrders.mockReset()
  setVisibility('visible')
})

afterEach(() => {
  vi.useRealTimers()
  setVisibility('visible')
})

describe('usePaperAccount polling visibility', () => {
  it('test_hidden_tab_stops_polling_and_visibility_refetches', async () => {
    vi.useFakeTimers()
    mockedSummary.mockResolvedValue(summary)
    const wrapper = makeWrapper()

    const { unmount } = renderHook(() => usePaperAccount({ enabled: true }), {
      wrapper,
    })

    await act(async () => {
      await vi.advanceTimersByTimeAsync(0)
    })
    expect(mockedSummary).toHaveBeenCalledTimes(1)

    await act(async () => {
      await vi.advanceTimersByTimeAsync(3000)
    })
    expect(mockedSummary).toHaveBeenCalledTimes(2)
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3000)
    })
    expect(mockedSummary).toHaveBeenCalledTimes(3)

    setVisibility('hidden')
    await act(async () => {
      await vi.advanceTimersByTimeAsync(9000)
    })
    expect(mockedSummary).toHaveBeenCalledTimes(3)

    setVisibility('visible')
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0)
    })
    expect(mockedSummary).toHaveBeenCalledTimes(4)

    unmount()
    await act(async () => {
      await vi.advanceTimersByTimeAsync(9000)
    })
    expect(mockedSummary).toHaveBeenCalledTimes(4)
  })

  it('test_disabled_paper_queries_do_not_poll', async () => {
    vi.useFakeTimers()
    mockedSummary.mockResolvedValue(summary)
    mockedOrders.mockResolvedValue(emptyPage)

    renderHook(() => usePaperAccount({ enabled: false }), {
      wrapper: makeWrapper(),
    })
    renderHook(() => usePaperOrders({ status: 'open' }, { enabled: false }), {
      wrapper: makeWrapper(),
    })

    await act(async () => {
      await vi.advanceTimersByTimeAsync(9000)
    })
    expect(mockedSummary).not.toHaveBeenCalled()
    expect(mockedOrders).not.toHaveBeenCalled()
  })
})

describe('usePaperOrders stale responses', () => {
  it('test_unmount_or_switch_filters_never_shows_stale_data', async () => {
    type Props = { filters: PaperOrderFilters }
    const openFilters: PaperOrderFilters = { status: 'open' }
    const filledFilters: PaperOrderFilters = { status: 'filled' }
    const openRequest = deferred<PaperOrderPage>()
    const filledRequest = deferred<PaperOrderPage>()
    const pageOpen: PaperOrderPage = {
      orders: [{ order_id: 'open-1' } as PaperOrderPage['orders'][number]],
      next_cursor: null,
    }
    const pageFilled: PaperOrderPage = {
      orders: [{ order_id: 'filled-1' } as PaperOrderPage['orders'][number]],
      next_cursor: null,
    }

    mockedOrders.mockImplementation((filters) =>
      filters?.status === 'open' ? openRequest.promise : filledRequest.promise,
    )

    const { result, rerender, unmount } = renderHook(
      (props: Props) => usePaperOrders(props.filters, { enabled: true }),
      { initialProps: { filters: openFilters }, wrapper: makeWrapper() },
    )

    await waitFor(() => expect(mockedOrders).toHaveBeenCalledTimes(1))
    expect(mockedOrders).toHaveBeenLastCalledWith(openFilters)

    rerender({ filters: filledFilters })
    await waitFor(() => expect(mockedOrders).toHaveBeenCalledTimes(2))
    expect(mockedOrders).toHaveBeenLastCalledWith(filledFilters)

    await act(async () => {
      filledRequest.resolve(pageFilled)
    })
    await waitFor(() => expect(result.current.data).toEqual(pageFilled))

    // The earlier request resolving after the switch must not replace the
    // result of the filters the user is actually looking at.
    await act(async () => {
      openRequest.resolve(pageOpen)
    })
    await act(async () => {
      await Promise.resolve()
    })
    expect(result.current.data).toEqual(pageFilled)

    unmount()
    await act(async () => {
      await Promise.resolve()
    })
    expect(result.current.data).toEqual(pageFilled)
  })
})
