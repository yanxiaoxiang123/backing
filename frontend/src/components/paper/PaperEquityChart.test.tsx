import { render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import type { EquityPointView } from '../../types/paper'
import { buildEquityChartOption, PaperEquityChart } from './PaperEquityChart'

vi.mock('../charts/LazyECharts', () => ({
  LazyECharts: ({ option }: { option: Record<string, unknown> }) => (
    <div data-testid="paper-equity-option">{JSON.stringify(option)}</div>
  ),
}))

function point(overrides: Partial<EquityPointView>): EquityPointView {
  return {
    observed_at: '2026-11-17T01:30:00+00:00',
    kind: 'intraday',
    total_equity: '1000000.0000',
    complete: true,
    valuation_source: 'quote',
    missing_reason: null,
    cash: '1000000.0000',
    receivable: '0.0000',
    market_value: '0.0000',
    valuation_at: '2026-11-17T01:30:00+00:00',
    daily_pnl: '0.0000',
    daily_return: '0.0000',
    daily_return_reason: null,
    ...overrides,
  }
}

describe('PaperEquityChart', () => {
  it('test_chart_omits_incomplete_returns', () => {
    const points = [
      point({
        observed_at: '2026-11-17T01:30:00+00:00',
        total_equity: '1000000.0000',
        daily_return: '0.0100',
        valuation_at: '2026-11-17T01:30:00+00:00',
      }),
      point({
        observed_at: '2026-11-17T01:35:00+00:00',
        total_equity: '999999.0000',
        complete: false,
        missing_reason: 'quote_missing:sh.600000',
        valuation_at: null,
        daily_pnl: null,
        daily_return: null,
        daily_return_reason: 'valuation_incomplete',
      }),
      point({
        observed_at: '2026-11-17T01:40:00+00:00',
        total_equity: '1005000.0000',
        valuation_at: '2026-11-17T01:40:00+00:00',
        daily_pnl: null,
        daily_return: null,
        daily_return_reason: 'benchmark_missing',
      }),
    ]

    const option = buildEquityChartOption(points) as unknown as {
      xAxis: { data: string[] }
      series: Array<{ data: Array<string | null>; connectNulls: boolean }>
    }
    const series = option.series
    const axis = option.xAxis

    // Only complete valuations are plotted; the incomplete point becomes a
    // gap, so the line never connects across a missing valuation.
    expect(series[0].data).toEqual(['1000000.0000', null, '1005000.0000'])
    expect(series[0].connectNulls).toBe(false)
    expect(axis.data).toHaveLength(3)

    render(<PaperEquityChart points={points} />)
    const chart = screen.getByTestId('paper-equity-option')
    expect(chart).toHaveTextContent('1005000.0000')
    expect(chart).not.toHaveTextContent('999999.0000')
    expect(screen.getByText(/估值时间/)).toHaveTextContent('2026-11-17T01:40:00+00:00')
    expect(screen.getByText(/缺口/)).toHaveTextContent('1')
    // The footer reports the last complete observation, not the overview's
    // summary.daily_return.
    expect(screen.getByText(/最后完整观测收益/)).toHaveTextContent('不可用')
    expect(screen.getByText(/最后完整观测收益/)).toHaveTextContent('benchmark_missing')
    expect(screen.queryByText(/当日收益/)).not.toBeInTheDocument()
    expect(screen.queryByText('0.00%')).not.toBeInTheDocument()
  })
})
