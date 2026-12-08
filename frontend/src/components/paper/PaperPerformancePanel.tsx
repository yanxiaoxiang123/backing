import { useState } from 'react'
import { Alert, Button, Descriptions, Empty, Input, Skeleton } from 'antd'
import { useQuery } from '@tanstack/react-query'
import { getApiErrorMessage } from '../../services/api'
import { paperApi } from '../../services/paper'
import { paperKeys } from '../../services/queryKeys'
import { CHART_TEXT } from '../../styles/typography'
import type { PaperPerformance } from '../../types/paper'
import { LazyECharts } from '../charts/LazyECharts'
import { formatPaperMoney } from './formatMoney'

function initialRange() {
  const end = new Intl.DateTimeFormat('sv-SE', { timeZone: 'Asia/Shanghai' }).format(
    new Date(),
  )
  const start = new Date(Date.parse(end) - 29 * 86_400_000).toISOString().slice(0, 10)
  return { start, end }
}

const percent = (value: number | null) =>
  value == null ? '—' : `${(value * 100).toFixed(2)}%`

export function performanceChart(data: PaperPerformance, dark: boolean) {
  const ink = dark ? '#b4b4b4' : '#636361'
  const account = dark ? '#1eb3a2' : '#008a76'
  const benchmark = dark ? '#b4b4b4' : '#636361'
  const showBenchmark = data.points.some((point) => point.benchmark_return != null)
  const label = (value: number) => `${Number((value * 100).toFixed(2))}%`
  const dates = data.points.map((point) => point.date)
  const series = (
    name: string,
    field: 'portfolio_return' | 'benchmark_return',
    color: string,
    dashed = false,
  ) => ({
    name,
    type: 'line',
    connectNulls: false,
    showSymbol: true,
    symbolSize: (_value: unknown, { dataIndex }: { dataIndex: number }) =>
      dates.length < 4 ||
      (data.points[dataIndex - 1]?.[field] == null &&
        data.points[dataIndex + 1]?.[field] == null)
        ? 8
        : 0,
    z: dashed ? 2 : 3,
    lineStyle: { color, type: dashed ? 'dashed' : 'solid', width: 2 },
    itemStyle: { color },
    data: data.points.map((point) => [point.date, point[field]]),
  })
  return {
    animation: false,
    textStyle: { fontFamily: CHART_TEXT.fontFamily, color: ink },
    legend: showBenchmark ? { top: 0, textStyle: { color: ink } } : undefined,
    tooltip: {
      trigger: 'axis',
      confine: true,
      axisPointer: { type: 'cross' },
      valueFormatter: (value: unknown) =>
        typeof value === 'number' ? percent(value) : '—',
    },
    grid: {
      left: 12,
      right: 18,
      top: showBenchmark ? 42 : 16,
      bottom: 16,
      containLabel: true,
    },
    xAxis: {
      type: 'time',
      min: dates[0],
      max: dates[dates.length - 1],
      splitNumber: 4,
      axisLabel: { color: ink, hideOverlap: true, formatter: '{MM}-{dd}' },
      splitLine: { show: false },
    },
    yAxis: {
      type: 'value',
      splitNumber: 4,
      axisLabel: { color: ink, formatter: label },
      splitLine: { lineStyle: { color: dark ? '#2b2b2b' : '#eaeaea' } },
    },
    series: [
      series('模拟盘', 'portfolio_return', account),
      ...(showBenchmark
        ? [series('沪深 300', 'benchmark_return', benchmark, true)]
        : []),
    ],
  }
}

export function PaperPerformancePanel({ active }: { active: boolean }) {
  const [range, setRange] = useState(initialRange)
  const [draft, setDraft] = useState(range)
  const [invalid, setInvalid] = useState(false)
  const query = useQuery({
    queryKey: paperKeys.performance(range.start, range.end),
    queryFn: () => paperApi.getPerformance(range.start, range.end),
    enabled: active,
    staleTime: 60_000,
    retry: false,
  })
  const data = query.data
  const dark = document.documentElement.dataset.theme === 'dark'

  return (
    <section className="paper-records" aria-label="模拟盘收益与归因">
      <form
        className="paper-record-tools"
        onSubmit={(event) => {
          event.preventDefault()
          const days = (Date.parse(draft.end) - Date.parse(draft.start)) / 86_400_000
          const valid = days >= 0 && days <= 365
          setInvalid(!valid)
          if (valid) {
            if (draft.start === range.start && draft.end === range.end)
              void query.refetch()
            else setRange(draft)
          }
        }}
      >
        <label>
          起始日期
          <Input
            type="date"
            required
            value={draft.start}
            onChange={(event) => setDraft({ ...draft, start: event.target.value })}
          />
        </label>
        <label>
          截止日期
          <Input
            type="date"
            required
            value={draft.end}
            onChange={(event) => setDraft({ ...draft, end: event.target.value })}
          />
        </label>
        <Button htmlType="submit" loading={query.isFetching}>
          查询收益
        </Button>
      </form>
      {invalid && (
        <Alert type="warning" message="请选择不超过 366 个自然日的有效区间。" />
      )}
      {query.isError && (
        <Alert
          type="error"
          message="收益读取失败"
          description={getApiErrorMessage(query.error)}
          action={<Button onClick={() => void query.refetch()}>重试</Button>}
        />
      )}
      {query.isPending && active ? (
        <Skeleton aria-label="正在加载收益" paragraph={{ rows: 3 }} />
      ) : null}
      {data && (!data.start_date || !data.end_date) && (
        <Empty description="所选区间至少需要两次完整的收盘估值，才能计算收益和回撤。" />
      )}
      {data?.start_date && data.end_date && (
        <>
          <div className="paper-records-note">
            实际比较区间：{data.start_date} 至 {data.end_date} · {data.close_count}{' '}
            个完整收盘观测
          </div>
          <dl className="paper-performance-metrics">
            <div>
              <dt>模拟盘累计收益</dt>
              <dd>{percent(data.portfolio_return)}</dd>
            </div>
            <div>
              <dt>沪深 300 累计收益</dt>
              <dd>{percent(data.benchmark_return)}</dd>
            </div>
            <div>
              <dt>超额收益</dt>
              <dd>
                {data.excess_return == null
                  ? '—'
                  : `${(data.excess_return * 100).toFixed(2)} 个百分点`}
              </dd>
            </div>
            <div>
              <dt>最大回撤（收盘）</dt>
              <dd>{percent(data.max_drawdown)}</dd>
            </div>
          </dl>
          {data.benchmark_return == null && (
            <Alert
              type="info"
              message="沪深 300 缺少同期起点或终点收盘价，不计算区间超额收益。"
            />
          )}
          {data.missing_close_count > 0 && (
            <div className="paper-records-note">
              区间内有 {data.missing_close_count}{' '}
              个已知收盘估值缺口；曲线不跨缺口连线，回撤仅基于完整收盘值。
            </div>
          )}
          <LazyECharts
            className="paper-performance-chart"
            option={performanceChart(data, dark)}
            notMerge
            summary="模拟盘和沪深 300 的同期累计收益曲线"
          />
          <Descriptions size="small" column={{ xs: 1, sm: 2, lg: 4 }}>
            <Descriptions.Item label="Beta（基准暴露）">
              {data.beta?.toFixed(2) ?? '—'}
            </Descriptions.Item>
            <Descriptions.Item label="基准暴露贡献">
              {percent(data.exposure_effect)}
            </Descriptions.Item>
            <Descriptions.Item label="非基准残差（含费用）">
              {percent(data.residual_effect)}
            </Descriptions.Item>
            <Descriptions.Item label="区间交易费用（元）">
              {formatPaperMoney(data.fees)}
            </Descriptions.Item>
          </Descriptions>
          <div className="paper-records-note">
            归因仅使用对齐的收盘收益；样本不足时不估算
            Beta。基准为价格指数，不含股息再投资。
          </div>
          <details>
            <summary>查看逐日数据</summary>
            <div className="paper-data-scroll">
              <table className="paper-performance-table">
                <thead>
                  <tr>
                    <th scope="col">交易日</th>
                    <th scope="col">模拟盘</th>
                    <th scope="col">沪深 300</th>
                  </tr>
                </thead>
                <tbody>
                  {data.points.map((point) => (
                    <tr key={point.date}>
                      <th scope="row">{point.date}</th>
                      <td>{percent(point.portfolio_return)}</td>
                      <td>{percent(point.benchmark_return)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </details>
        </>
      )}
    </section>
  )
}
