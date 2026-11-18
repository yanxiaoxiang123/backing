import { useMemo } from 'react'
import { LazyECharts } from '../charts/LazyECharts'
import { CHART_TEXT } from '../../styles/typography'
import type { DecimalString, EquityPointView } from '../../types/paper'
import { formatPaperMoney } from './formatMoney'

const RATIO_TEXT = /^[+-]?\d+(?:\.\d+)?$/

/** Shift decimal text right by `places` without binary floats. */
function shiftDecimalText(text: string, places: number): string | null {
  if (!RATIO_TEXT.test(text)) return null
  const negative = text.startsWith('-')
  const unsigned = text.replace(/^[+-]/, '')
  const [whole, fraction = ''] = unsigned.split('.')
  const digits = (whole + fraction).replace(/^0+(?=\d)/, '') || '0'
  const scale = fraction.length - places
  let shifted: string
  if (scale <= 0) {
    shifted = digits + '0'.repeat(-scale)
  } else {
    const padded = digits.padStart(scale + 1, '0')
    const nextWhole = padded.slice(0, padded.length - scale)
    const nextFraction = padded.slice(padded.length - scale).replace(/0+$/, '')
    shifted = nextFraction ? `${nextWhole}.${nextFraction}` : nextWhole
  }
  return negative ? `-${shifted}` : shifted
}

export function formatEquityRatioPercent(value: DecimalString | null): string | null {
  if (value == null) return null
  const shifted = shiftDecimalText(String(value), 2)
  return shifted == null ? null : `${formatPaperMoney(shifted)}%`
}

/**
 * Equity line option.
 *
 * Only `complete` valuations carry a value.  Incomplete observations stay on
 * the time axis as `null`, so ECharts draws a visible gap instead of joining
 * two valid points across an unknown valuation.  `connectNulls` is explicit.
 */
export function buildEquityChartOption(
  points: EquityPointView[],
): Record<string, unknown> {
  const ordered = [...points].sort(
    (left, right) => Date.parse(left.observed_at) - Date.parse(right.observed_at),
  )
  return {
    animation: false,
    textStyle: { fontFamily: CHART_TEXT.fontFamily },
    tooltip: { trigger: 'axis', confine: true },
    grid: { left: 48, right: 20, top: 24, bottom: 36 },
    xAxis: {
      type: 'category',
      data: ordered.map((point) => point.observed_at),
      boundaryGap: false,
      axisLabel: {
        fontSize: CHART_TEXT.label,
        color: '#777777',
        hideOverlap: true,
      },
    },
    yAxis: {
      type: 'value',
      scale: true,
      axisLabel: {
        fontSize: CHART_TEXT.label,
        color: '#777777',
        formatter: (value: number) => formatPaperMoney(String(value)),
      },
      splitLine: { lineStyle: { color: '#eeeeee' } },
    },
    series: [
      {
        name: '总权益',
        type: 'line',
        data: ordered.map((point) => (point.complete ? point.total_equity : null)),
        connectNulls: false,
        showSymbol: true,
        symbolSize: 6,
        lineStyle: { color: '#c4242a', width: 2 },
        itemStyle: { color: '#c4242a' },
        areaStyle: { color: 'rgba(196, 36, 42, 0.08)' },
      },
    ],
  }
}

/**
 * Aggregate-equity curve.  The footer always names the valuation time and the
 * number of gaps; a missing benchmark is described by its reason and never
 * replaced with a fabricated 0% return.
 */
export function PaperEquityChart({
  points,
  loading = false,
}: {
  points: EquityPointView[]
  loading?: boolean
}) {
  const ordered = useMemo(
    () =>
      [...points].sort(
        (left, right) => Date.parse(left.observed_at) - Date.parse(right.observed_at),
      ),
    [points],
  )
  const option = useMemo(() => buildEquityChartOption(ordered), [ordered])
  const complete = ordered.filter((point) => point.complete)
  const incompleteCount = ordered.length - complete.length
  const last = complete[complete.length - 1]
  const lastReturn = formatEquityRatioPercent(last?.daily_return ?? null)
  const lastCompleteTime = last?.valuation_at
    ? new Date(last.valuation_at).toLocaleString('zh-CN', { hour12: false })
    : '—'
  // The footer reports the last *complete* observation, not the summary's
  // daily return; the overview keeps using summary.daily_return.
  const lastCompleteReturnText =
    lastReturn ??
    `不可用（${last?.daily_return_reason ?? '无可用基准，不显示 0% 收益'}）`

  return (
    <section className="paper-equity" aria-label="权益曲线">
      {ordered.length ? (
        <LazyECharts
          option={option}
          className="paper-equity-chart"
          summary="权益曲线，仅连接完整估值点，缺口不连线"
        />
      ) : loading ? (
        <div className="paper-empty" role="status">
          加载权益数据…
        </div>
      ) : (
        <div className="paper-empty">暂无权益观测</div>
      )}
      <div className="paper-equity-meta">
        <span>估值时间：{last?.valuation_at ?? '—'}</span>
        <span>缺口：{incompleteCount} 个不完整估值点不连线。</span>
        <span>
          最后完整观测收益（{lastCompleteTime}）：{lastCompleteReturnText}
        </span>
      </div>
    </section>
  )
}
