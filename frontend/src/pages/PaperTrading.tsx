import { Prose } from '../components/Prose'
import { useEffect, useMemo, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { Alert, Button, Segmented, Space, Tabs, Tag, Typography, message } from 'antd'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { usePaperAccount } from '../hooks/usePaperAccount'
import { getApiErrorMessage } from '../services/api'
import { describePaperError } from '../services/paperErrors'
import {
  getHistoricalCompanyActions,
  invalidatePaperState,
  paperApi,
} from '../services/paper'
import { paperKeys } from '../services/queryKeys'
import type {
  ExecutionMode,
  HistoricalCompanyAction,
  OrderView,
  PaperOrderSide,
  PaperRecordFilters,
} from '../types/paper'
import {
  PaperEquityChart,
  formatEquityRatioPercent,
} from '../components/paper/PaperEquityChart'
import { PaperOrderDrawer } from '../components/paper/PaperOrderDrawer'
import { PaperRecords, type PaperRecordTab } from '../components/paper/PaperRecords'
import { PaperPerformancePanel } from '../components/paper/PaperPerformancePanel'
import { AlertsPanel } from '../components/agent/AlertsPanel'
import { formatPaperMoney } from '../components/paper/formatMoney'
import { PAPER_MODE_LABELS } from '../components/paper/labels'
import { normalizeStockCode } from '../utils/stockIdentity'

const EQUITY_FILTERS: PaperRecordFilters = { limit: 100 }

/**
 * Paper-trading workspace.
 *
 * URL parameters only focus the page: `order_id` selects and filters the
 * orders tab, `stock_code` pre-fills the shared order drawer.  Neither triggers
 * a preview, confirm or other mutation — submission stays an explicit click.
 */
export default function PaperTrading() {
  const [searchParams, setSearchParams] = useSearchParams()
  const queryClient = useQueryClient()
  const orderId = searchParams.get('order_id')
  const stockCodeParam = normalizeStockCode(searchParams.get('stock_code')) ?? undefined

  const summaryQuery = usePaperAccount({ enabled: true })
  const summary = summaryQuery.data

  // 状态徽标：加载/错误时显示"状态未知"
  const statusLabel = summary
    ? summary.paused
      ? '已暂停新报单'
      : '交易中'
    : summaryQuery.isLoading
      ? '状态未知'
      : summaryQuery.isError
        ? `状态未知（${getApiErrorMessage(summaryQuery.error)}）`
        : '读取模式中'

  const [activeTab, setActiveTab] = useState<PaperRecordTab | 'performance' | 'alerts'>(
    orderId ? 'orders' : 'positions',
  )
  const [selectedMode, setSelectedMode] = useState<ExecutionMode | null>(null)
  const [controlError, setControlError] = useState('')
  const [historicalActions, setHistoricalActions] = useState<
    HistoricalCompanyAction[] | null
  >(null)
  const [controlBusy, setControlBusy] = useState(false)
  const [drawerOpen, setDrawerOpen] = useState(Boolean(stockCodeParam))
  const [drawerCode, setDrawerCode] = useState<string | undefined>(stockCodeParam)
  const [drawerSide, setDrawerSide] = useState<PaperOrderSide>('buy')

  const equityQuery = useQuery({
    queryKey: paperKeys.records('equity', EQUITY_FILTERS),
    queryFn: () => paperApi.getRecords('equity', EQUITY_FILTERS),
  })
  const equityPoints = useMemo(
    () => equityQuery.data?.points ?? [],
    [equityQuery.data?.points],
  )

  useEffect(() => {
    if (orderId) setActiveTab('orders')
  }, [orderId])

  useEffect(() => {
    if (!stockCodeParam) return
    setDrawerCode(stockCodeParam)
    setDrawerOpen(true)
  }, [stockCodeParam])

  // Until the user picks a mode explicitly, the selector mirrors the account.
  const modeValue = selectedMode ?? summary?.execution_mode ?? null

  const openTrade = (side: PaperOrderSide = 'buy', code?: string) => {
    setDrawerCode(code)
    setDrawerSide(side)
    setDrawerOpen(true)
  }

  const handleOrderCompleted = (order: OrderView) => {
    setActiveTab('orders')
    setSearchParams(
      (current) => {
        const next = new URLSearchParams(current)
        next.set('order_id', order.order_id)
        next.delete('stock_code')
        return next
      },
      { replace: true },
    )
    void invalidatePaperState(queryClient).catch(() => undefined)
  }

  const switchMode = async (options?: {
    acknowledgeHistoricalCompanyActions?: boolean
  }) => {
    if (!summary || modeValue == null || modeValue === summary.execution_mode) return
    setControlBusy(true)
    setControlError('')
    try {
      if (options) {
        await paperApi.setMode(modeValue, options)
      } else {
        await paperApi.setMode(modeValue)
      }
      setSelectedMode(null)
      setHistoricalActions(null)
      await invalidatePaperState(queryClient).catch(() => undefined)
      message.success(`执行模式已切换为${PAPER_MODE_LABELS[modeValue]}`)
    } catch (caught) {
      // The server never auto-cancels orders; surface its exact blocker.
      const pendingHistory = getHistoricalCompanyActions(caught)
      if (pendingHistory != null) {
        setHistoricalActions(pendingHistory)
        setControlError('')
      } else {
        setHistoricalActions(null)
        setControlError(describePaperError(caught))
      }
    } finally {
      setControlBusy(false)
    }
  }

  const togglePause = async () => {
    if (!summary) return
    setControlBusy(true)
    setControlError('')
    try {
      await paperApi.setTradingState(!summary.paused)
      await invalidatePaperState(queryClient).catch(() => undefined)
      message.success(summary.paused ? '已恢复交易' : '已暂停新报单')
    } catch (caught) {
      setControlError(describePaperError(caught))
    } finally {
      setControlBusy(false)
    }
  }

  const dailyReturnText =
    summary?.benchmark_available && summary.daily_return != null
      ? (formatEquityRatioPercent(summary.daily_return) ?? '—')
      : (summary?.daily_pnl_reason ?? '无可用基准，不显示 0% 收益')

  const incomplete =
    summary != null && (!summary.complete || summary.total_equity == null)

  // 不完整估值时显示 "—" 和 last_complete_equity/last_complete_at
  const incompleteEquityDisplay =
    summary?.total_equity == null ? '—' : formatPaperMoney(summary.total_equity)

  return (
    <div className="fade-in paper-page">
      <header className="page-header paper-header">
        <div>
          <div className="eyebrow">PAPER TRADING</div>
          <Prose as="h1" className="page-title">
            模拟盘
          </Prose>
          <Typography.Text type="secondary">
            唯一模拟账户 · 盘中快照限价单 · 人工授权后方可成交
          </Typography.Text>
        </div>
        <Space wrap>
          <Button onClick={() => openTrade('buy')}>模拟买入</Button>
          <Button danger onClick={() => openTrade('sell')}>
            模拟卖出
          </Button>
        </Space>
      </header>

      {summaryQuery.isError ? (
        <Alert
          type="error"
          showIcon
          message="模拟盘摘要暂不可用"
          description={getApiErrorMessage(summaryQuery.error)}
        />
      ) : null}

      <section className="paper-overview" aria-label="账户概览">
        <div className="paper-metrics">
          <div className="paper-metric">
            <span>总权益</span>
            <strong>{incompleteEquityDisplay}</strong>
          </div>
          <div className="paper-metric">
            <span>可用资金</span>
            <strong>{formatPaperMoney(summary?.available_cash ?? null)}</strong>
          </div>
          <div className="paper-metric">
            <span>冻结资金</span>
            <strong>{formatPaperMoney(summary?.reserved_cash ?? null)}</strong>
          </div>
          <div className="paper-metric">
            <span>累计费用</span>
            <strong>{formatPaperMoney(summary?.cumulative_fees ?? null)}</strong>
          </div>
          <div className="paper-metric">
            <span>净盈亏</span>
            <strong>{formatPaperMoney(summary?.net_pnl ?? null)}</strong>
          </div>
          <div className="paper-metric">
            <span>应收红利</span>
            <strong>{formatPaperMoney(summary?.receivable ?? null)}</strong>
          </div>
          {/* Only an incomplete valuation needs the last verified complete pair;
              when complete it merely repeats 总权益. */}
          {incomplete && summary?.last_complete_equity != null && (
            <div className="paper-metric">
              <span>上次完整权益</span>
              <strong>{formatPaperMoney(summary.last_complete_equity)}</strong>
            </div>
          )}
          {incomplete && summary?.last_complete_at != null && (
            <div className="paper-metric">
              <span>上次完整时间</span>
              <strong>
                {new Date(summary.last_complete_at).toLocaleString('zh-CN', {
                  hour12: false,
                })}
              </strong>
            </div>
          )}
        </div>

        <div className="paper-overview-meta">
          <Tag color={!summary ? 'default' : summary.paused ? 'orange' : 'green'}>
            {statusLabel}
          </Tag>
          <Tag>
            {summary ? PAPER_MODE_LABELS[summary.execution_mode] : '读取模式中'}
          </Tag>
          <span>当日收益：{dailyReturnText}</span>
          <span>估值时间：{summary?.valuation_at ?? '—'}</span>
          <span>撮合模型：{summary?.matching_model ?? '—'}</span>
          <span>税务披露：{summary?.tax_disclosure ?? '—'}</span>
        </div>

        {incomplete ? (
          <Alert
            type="warning"
            showIcon
            message="估值不完整"
            description={
              summary?.missing_reason ??
              '缺少可用行情或权益证据；未补价前不以 0 代替持仓市值。'
            }
          />
        ) : null}

        {summary?.blockers.length ? (
          <Alert
            type="error"
            showIcon
            message="账户存在阻碍"
            description={
              <ul className="paper-blockers">
                {summary.blockers.map((blocker) => (
                  <li key={blocker}>{blocker}</li>
                ))}
              </ul>
            }
          />
        ) : null}

        {equityQuery.isError ? (
          <Alert
            type="error"
            showIcon
            message="权益读取失败"
            description={getApiErrorMessage(equityQuery.error)}
            action={
              <Button size="small" onClick={() => void equityQuery.refetch()}>
                重试
              </Button>
            }
          />
        ) : (
          <PaperEquityChart points={equityPoints} loading={equityQuery.isLoading} />
        )}

        <div className="paper-controls" aria-label="账户控制">
          <Space wrap>
            <Segmented
              aria-label="执行模式"
              value={modeValue}
              onChange={(value) => setSelectedMode(value as ExecutionMode)}
              options={[
                { label: '日线开盘', value: 'daily_open' },
                { label: '盘中快照', value: 'intraday_snapshot' },
              ]}
            />
            <Button
              onClick={() => void switchMode()}
              loading={controlBusy}
              disabled={
                !summary ||
                modeValue == null ||
                modeValue === summary.execution_mode ||
                controlBusy
              }
            >
              切换执行模式
            </Button>
            <Button
              onClick={() => void togglePause()}
              loading={controlBusy}
              disabled={!summary || controlBusy}
            >
              {summary?.paused ? '恢复交易' : '暂停新报单'}
            </Button>
          </Space>
          <Typography.Text type="secondary">
            切换模式与恢复交易均以服务端检查为准；存在在途委托、未结权益或账务阻碍时不会自动撤单或绕过。
          </Typography.Text>
          {controlError ? <Alert type="error" showIcon message={controlError} /> : null}
          {historicalActions != null ? (
            <Alert
              type="warning"
              showIcon
              message="首次启用盘中需要确认历史公司行为"
              description={
                <div>
                  <p>
                    以下公司行为的登记日早于新的账务起点，旧账务从未登记，因此不会被结算或补记。
                    确认后仅从本次启用开始记账；历史现金/股数不会回溯调整。
                  </p>
                  <ul className="paper-blockers">
                    {historicalActions.map((action) => (
                      <li
                        key={
                          action.business_key ??
                          `${action.stock_code}:${action.record_date}`
                        }
                      >
                        {action.stock_code} · {action.action_type} · 登记日{' '}
                        {action.record_date} · 除权日 {action.ex_date}
                      </li>
                    ))}
                  </ul>
                  <Button
                    type="primary"
                    danger
                    loading={controlBusy}
                    onClick={() =>
                      void switchMode({ acknowledgeHistoricalCompanyActions: true })
                    }
                  >
                    确认并启用（历史公司行为不补记）
                  </Button>
                </div>
              }
            />
          ) : null}
        </div>
      </section>

      <section className="paper-records-panel" aria-label="账户记录">
        <Tabs
          more={{ icon: <span>更多</span>, trigger: 'click' }}
          activeKey={activeTab}
          onChange={(key) => setActiveTab(key as typeof activeTab)}
          items={[
            {
              key: 'positions',
              label: '持仓',
              children: (
                <PaperRecords
                  kind="positions"
                  active={activeTab === 'positions'}
                  onSell={(code) => openTrade('sell', code)}
                />
              ),
            },
            {
              key: 'orders',
              label: '委托',
              children: (
                <PaperRecords
                  kind="orders"
                  orderId={orderId}
                  onClearOrder={() =>
                    setSearchParams(
                      (current) => {
                        const next = new URLSearchParams(current)
                        next.delete('order_id')
                        return next
                      },
                      { replace: true },
                    )
                  }
                  active={activeTab === 'orders'}
                />
              ),
            },
            {
              key: 'fills',
              label: '成交',
              children: <PaperRecords kind="fills" active={activeTab === 'fills'} />,
            },
            {
              key: 'cash-events',
              label: '资金',
              children: (
                <PaperRecords kind="cash-events" active={activeTab === 'cash-events'} />
              ),
            },
            {
              key: 'corporate-actions',
              label: '公司行为',
              children: (
                <PaperRecords
                  kind="corporate-actions"
                  active={activeTab === 'corporate-actions'}
                  taxDisclosure={summary?.tax_disclosure}
                />
              ),
            },
            {
              key: 'performance',
              label: '收益与归因',
              children: <PaperPerformancePanel active={activeTab === 'performance'} />,
            },
            {
              key: 'alerts',
              label: '风险告警',
              children: <AlertsPanel showUnreadFilter />,
            },
          ]}
        />
      </section>

      <PaperOrderDrawer
        open={drawerOpen}
        stockCode={drawerCode}
        side={drawerSide}
        onClose={() => setDrawerOpen(false)}
        onCompleted={handleOrderCompleted}
        matchingModel={summary?.matching_model}
        taxDisclosure={summary?.tax_disclosure}
        availableCash={summary?.available_cash ?? null}
      />
    </div>
  )
}
