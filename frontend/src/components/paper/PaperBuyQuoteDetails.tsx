import { Button, Descriptions, Typography } from 'antd'
import type { PaperBuyQuote } from '../../types/paper'
import { formatPaperMoney } from './formatMoney'

const QUOTE_MESSAGES: Record<string, string> = {
  quote_provider_unavailable: '行情源暂不可用',
  quote_provider_unsupported: '当前行情源没有可验证的盘中报价',
  quote_missing: '暂未获取到该证券的盘中报价',
  quote_not_fresh: '报价已过期',
  quote_age_out_of_bounds: '报价已过期或时间异常',
  quote_market_date_mismatch: '报价不是今天的盘中报价',
  runtime_outside_trading_session: '当前不在连续竞价时段',
  quote_outside_trading_session: '报价不属于连续竞价时段',
}

const shanghaiTime = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai',
  year: 'numeric',
  month: '2-digit',
  day: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit',
  hourCycle: 'h23',
})

export function PaperBuyQuoteDetails({
  code,
  name,
  quote,
  live,
  loading,
  failed,
  onRetry,
}: {
  code: string
  name: string | null
  quote?: PaperBuyQuote
  live: boolean
  loading: boolean
  failed: boolean
  onRetry: () => void
}) {
  const time = Date.parse(quote?.market_at ?? '')
  const change = formatPaperMoney(quote?.change_percent ?? null)
  const reason = failed
    ? '行情读取失败'
    : quote?.reason
      ? (QUOTE_MESSAGES[quote.reason] ?? '报价暂不可用')
      : '报价已过期'
  return (
    <section aria-label="买入参考行情" className="paper-buy-quote">
      <Typography.Text strong>{name ? `${name} · ${code}` : code}</Typography.Text>
      <Descriptions size="small" column={2}>
        <Descriptions.Item label={live ? '最新价' : '参考报价'}>
          {quote?.last_price ? `${formatPaperMoney(quote.last_price)} 元` : '—'}
        </Descriptions.Item>
        <Descriptions.Item label="涨跌幅">
          {change === '—' ? change : `${Number(change) > 0 ? '+' : ''}${change}%`}
        </Descriptions.Item>
        <Descriptions.Item label="报价时间（北京时间）" span={2}>
          {Number.isFinite(time) ? shanghaiTime.format(time) : '—'}
        </Descriptions.Item>
      </Descriptions>
      {loading && !quote && !failed ? (
        <Typography.Text type="secondary" role="status">
          正在读取盘中报价…
        </Typography.Text>
      ) : !live ? (
        <SpaceForQuoteNotice
          message={`${reason}，不自动填价。`}
          onRetry={failed ? onRetry : undefined}
        />
      ) : null}
    </section>
  )
}

function SpaceForQuoteNotice({
  message,
  onRetry,
}: {
  message: string
  onRetry?: () => void
}) {
  return (
    <div role="status">
      <Typography.Text type="secondary">{message}</Typography.Text>
      {onRetry && (
        <Button size="small" type="link" onClick={onRetry}>
          重试报价
        </Button>
      )}
    </div>
  )
}
