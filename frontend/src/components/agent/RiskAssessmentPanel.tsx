import { Prose } from '../Prose'
import { useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { Alert, Button, Descriptions, Form, Input, InputNumber, Table } from 'antd'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import {
  assessIntradayRunRisk,
  assessRunRisk,
  proposeRiskOrder,
} from '../../services/agentRuns'
import { describePaperError } from '../../services/paperErrors'
import { invalidatePaperState, paperApi } from '../../services/paper'
import { paperKeys } from '../../services/queryKeys'
import type {
  IntradayRunRiskRequest,
  IntradayRunRiskView,
  PortfolioRiskAssessment,
  RiskPanelData,
} from '../../types/agent'
import type { ExecutionMode, OrderIntent } from '../../types/paper'
import { normalizeStockCode } from '../../utils/stockIdentity'
import { formatPaperMoney } from '../paper/formatMoney'
import { percentToRatioText, ratioToPercentText } from '../paper/RiskSettingsEditor'
import { RiskPanel } from './RiskPanel'

interface RiskFormValues {
  weight: number
  stop?: number
  reason: string
  limit?: string
}

const PRICE_TEXT = /^\d+(?:\.\d+)?$/

function makeIdempotencyKey(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID()
  }
  return `intraday-proposal-${Date.now()}-${Math.random().toString(36).slice(2)}`
}

function sideLabel(side: string): string {
  return side === 'buy' ? '买入' : '卖出'
}

/**
 * Run-scoped risk proposal panel.
 *
 * The account's execution mode is passed explicitly by the workspace: daily
 * accounts keep the original `portfolio-risk-v1` request and copy; intraday
 * accounts use the saved account-wide stop, require an explicit limit price and
 * never let the Agent save risk settings on the user's behalf.
 */
export function RiskAssessmentPanel({
  runId,
  stockCode,
  data,
  executionMode,
  modeLoading = false,
  modeError = null,
  onRetryMode,
  onAssessed,
}: {
  runId?: string | null
  stockCode?: string | null
  data?: RiskPanelData | null
  executionMode?: ExecutionMode | null
  /** The account-mode query is still in flight (no run ⇒ never shown). */
  modeLoading?: boolean
  modeError?: string | null
  onRetryMode?: () => void
  onAssessed?: () => void
}) {
  const queryClient = useQueryClient()
  const mode = executionMode === undefined ? 'daily_open' : executionMode
  const hasRun = Boolean(runId)
  const isIntraday = mode === 'intraday_snapshot'
  const normalizedCode = normalizeStockCode(stockCode) ?? stockCode ?? ''

  const settingsQuery = useQuery({
    queryKey: paperKeys.riskSettings(),
    queryFn: () => paperApi.getRiskSettings(),
    enabled: isIntraday && Boolean(normalizedCode),
  })

  const [assessment, setAssessment] = useState<PortfolioRiskAssessment | null>(null)
  const [intradayAssessment, setIntradayAssessment] =
    useState<IntradayRunRiskView | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [proposing, setProposing] = useState<string | null>(null)
  const [proposed, setProposed] = useState<string[]>([])
  const [proposedOrders, setProposedOrders] = useState<
    Record<string, { orderId: string; approvalId: number }>
  >({})
  const idempotencyKeys = useRef<Record<string, string>>({})

  const savedStop = normalizedCode
    ? settingsQuery.data?.stops[normalizedCode]
    : undefined
  const settingsVersion = settingsQuery.data?.version

  const clearProposalState = () => {
    setAssessment(null)
    setIntradayAssessment(null)
    setProposed([])
    setProposedOrders({})
    setError('')
  }

  const proposeDaily = async (order: PortfolioRiskAssessment['orders'][number]) => {
    if (!runId || !assessment) return
    setProposing(order.stock_code)
    setError('')
    try {
      const result = await proposeRiskOrder(runId, {
        stock_code: order.stock_code,
        side: order.side,
        quantity: order.quantity,
        risk_artifact_id: assessment.artifact_id,
      })
      setProposed((codes) => [...codes, order.stock_code])
      setProposedOrders((orders) => ({
        ...orders,
        [order.stock_code]: {
          orderId: result.order_id,
          approvalId: result.approval_id,
        },
      }))
      // A new proposal creates an order and an approval; both read models must
      // refresh so the new card is visible immediately.
      await invalidatePaperState(queryClient).catch(() => undefined)
      onAssessed?.()
    } catch (caught) {
      setError(describePaperError(caught))
    } finally {
      setProposing(null)
    }
  }

  const proposeIntraday = async (order: OrderIntent) => {
    if (!runId || !intradayAssessment) return
    setProposing(order.stock_code)
    setError('')
    try {
      // One key per economic intent: a changed quantity/limit or a new risk
      // artifact must not replay the previous proposal's idempotency key.
      const fingerprint = [
        order.stock_code,
        order.side,
        order.quantity,
        order.limit_price,
        intradayAssessment.risk_artifact_id,
      ].join('|')
      const key = idempotencyKeys.current[fingerprint] ?? makeIdempotencyKey()
      idempotencyKeys.current[fingerprint] = key
      const result = await proposeRiskOrder(
        runId,
        {
          stock_code: order.stock_code,
          side: order.side,
          quantity: order.quantity,
          risk_artifact_id: intradayAssessment.risk_artifact_id,
        },
        {
          execution_mode: 'intraday_snapshot',
          limit_price: order.limit_price,
          idempotency_key: key,
          trigger_note: '盘中快照限价单，待人工批准',
        },
      )
      setProposed((codes) => [...codes, order.stock_code])
      setProposedOrders((orders) => ({
        ...orders,
        [order.stock_code]: {
          orderId: result.order_id,
          approvalId: result.approval_id,
        },
      }))
      await invalidatePaperState(queryClient).catch(() => undefined)
      onAssessed?.()
    } catch (caught) {
      setError(describePaperError(caught))
    } finally {
      setProposing(null)
    }
  }

  const submitDaily = async (values: RiskFormValues) => {
    if (!runId || !stockCode) return
    setBusy(true)
    setError('')
    setAssessment(null)
    setIntradayAssessment(null)
    setProposed([])
    setProposedOrders({})
    try {
      const report = await assessRunRisk(runId, {
        targets: [
          {
            stock_code: stockCode,
            target_weight: values.weight / 100,
            stop_loss_pct: values.stop == null ? null : values.stop / 100,
            reason: values.reason,
          },
        ],
      })
      setAssessment(report)
      onAssessed?.()
    } catch (caught) {
      setError(describePaperError(caught))
    } finally {
      setBusy(false)
    }
  }

  const submitIntraday = async (values: RiskFormValues) => {
    if (!runId || !normalizedCode) return
    setError('')
    setAssessment(null)
    setIntradayAssessment(null)
    setProposed([])
    setProposedOrders({})

    const limitText = String(values.limit ?? '').trim()
    if (!PRICE_TEXT.test(limitText) || Number(limitText) <= 0) {
      setError('盘中委托必须填写限价。')
      return
    }
    const savedStopText = savedStop
    if (!savedStopText || settingsVersion == null) {
      setError('请先在模拟盘保存该证券的止损距离，Agent 不能代设。')
      return
    }
    const targetWeight = percentToRatioText(String(values.weight ?? ''))
    if (targetWeight == null) {
      setError('目标仓位须大于 0 且不超过 100%。')
      return
    }

    const request: IntradayRunRiskRequest = {
      execution_mode: 'intraday_snapshot',
      targets: [
        {
          stock_code: normalizedCode,
          target_weight: targetWeight,
          stop_loss_pct: savedStopText,
          reason: values.reason,
        },
      ],
      limit_prices: { [normalizedCode]: limitText },
      risk_settings_version: settingsVersion,
    }

    setBusy(true)
    try {
      const report = await assessIntradayRunRisk(runId, request)
      setIntradayAssessment(report)
      onAssessed?.()
    } catch (caught) {
      setError(describePaperError(caught))
    } finally {
      setBusy(false)
    }
  }

  const submit = (values: RiskFormValues) =>
    isIntraday ? submitIntraday(values) : submitDaily(values)

  if (mode == null) {
    // Without a Run there is nothing to assess and no reason to claim the
    // mode is loading.  With a Run, a failed summary must be actionable: the
    // daily flow is never silently submitted against an unknown account.
    if (!hasRun) return null
    if (modeError) {
      return (
        <section aria-label="组合风险评估">
          <Alert
            type="error"
            showIcon
            message="无法确认账户执行模式"
            description={`${modeError}。请重试后再计算或提议风险；不会按日线模式静默提交。`}
            action={
              onRetryMode ? (
                <Button size="small" onClick={onRetryMode}>
                  重试账户模式
                </Button>
              ) : undefined
            }
          />
        </section>
      )
    }
    return (
      <section aria-label="组合风险评估">
        <Alert
          type="info"
          showIcon
          message={modeLoading ? '正在读取账户执行模式…' : '尚未取得账户执行模式'}
          description={
            modeLoading
              ? '读取完成后再按账户当前模式计算风险。'
              : '请重试账户模式读取；在确认前不会提交任何模拟委托。'
          }
          action={
            !modeLoading && onRetryMode ? (
              <Button size="small" onClick={onRetryMode}>
                重试账户模式
              </Button>
            ) : undefined
          }
        />
      </section>
    )
  }

  return (
    <section aria-label="组合风险评估">
      <Alert
        type={isIntraday ? 'info' : 'success'}
        showIcon
        message={
          isIntraday
            ? '风险模式：盘中快照（intraday_snapshot）'
            : '风险模式：日线（daily_open）'
        }
        description={
          isIntraday
            ? '按已保存的全账户风险设置计算；限价单当日有效，批准时才重新校验行情与风险。'
            : '沿用既有日线组合风险契约与审批语义。'
        }
        style={{ marginBottom: 12 }}
      />

      {isIntraday && normalizedCode ? (
        <div className="agent-intraday-settings" aria-label="已保存风险设置">
          {savedStop ? (
            <>
              <p>已保存止损距离：{ratioToPercentText(savedStop)}%（对全仓生效）</p>
              <p>风险设置版本 v{settingsVersion ?? '—'}</p>
            </>
          ) : (
            <Alert
              type="warning"
              showIcon
              message="尚未保存该证券的止损距离"
              description={
                <>
                  盘中买入前须由用户明确保存全账户止损假设，Agent 不能代设。
                  <Link to={`/paper?stock_code=${encodeURIComponent(normalizedCode)}`}>
                    前往模拟盘补充风险设置
                  </Link>
                </>
              }
            />
          )}
        </div>
      ) : null}

      {runId && stockCode ? (
        <Form
          layout="vertical"
          onFinish={(values) => void submit(values)}
          onValuesChange={clearProposalState}
        >
          <Prose as="p">
            为 {stockCode} 提供明确目标，按当前账户现金、持仓和风险限制计算建议数量。
          </Prose>
          <Form.Item
            name="weight"
            label="目标仓位（%）"
            rules={[{ required: true, message: '请输入目标仓位' }]}
          >
            <InputNumber
              min={0}
              max={100}
              style={{ width: '100%' }}
              placeholder="如 10"
            />
          </Form.Item>
          {isIntraday ? (
            <Form.Item
              name="limit"
              label="限价（元）"
              extra="盘中委托必须明确限价；不会按当前价自动成交。"
            >
              <InputNumber
                stringMode
                min="0.01"
                style={{ width: '100%' }}
                placeholder="如 10.50"
              />
            </Form.Item>
          ) : (
            <Form.Item
              name="stop"
              label="止损距离（%）"
              extra="加仓及保留持仓须提供止损假设。"
            >
              <InputNumber
                min={0.01}
                max={99.99}
                style={{ width: '100%' }}
                placeholder="如 5"
              />
            </Form.Item>
          )}
          {isIntraday ? (
            <Prose as="p">
              盘中加仓沿用该证券已保存的全账户止损距离，不使用表单临时值。
            </Prose>
          ) : null}
          <Form.Item
            name="reason"
            label="调整理由"
            rules={[{ required: true, whitespace: true, message: '请说明调整理由' }]}
          >
            <Input.TextArea maxLength={1000} autoSize={{ minRows: 2, maxRows: 4 }} />
          </Form.Item>
          <Button htmlType="submit" loading={busy}>
            计算风险与建议数量
          </Button>
          <Prose as="p">
            {isIntraday
              ? '提议后须由人工批准；提议本身不冻结资金、不报单。'
              : '提议后须人工审批；获批委托在下个交易日日线核验后，以开盘价模拟记账。'}
          </Prose>
        </Form>
      ) : null}
      {error ? <Alert type="error" showIcon message={error} /> : null}
      {!isIntraday ? <RiskPanel data={assessment?.proposal ?? data} /> : null}

      {assessment ? (
        <>
          <Descriptions column={1} size="small" style={{ marginBlock: 12 }}>
            <Descriptions.Item label="账户">{assessment.account_id}</Descriptions.Item>
            <Descriptions.Item label="账户权益">
              {assessment.equity.toLocaleString()}
            </Descriptions.Item>
            <Descriptions.Item label="预计剩余现金">
              {assessment.projected_cash.toFixed(2)}
            </Descriptions.Item>
            <Descriptions.Item label="预计费用">
              {assessment.estimated_fees.toFixed(2)}
            </Descriptions.Item>
          </Descriptions>
          {assessment.orders.length ? (
            <Table
              size="small"
              pagination={false}
              rowKey="stock_code"
              dataSource={assessment.orders}
              scroll={{ x: true }}
              columns={[
                { title: '股票', dataIndex: 'stock_code' },
                {
                  title: '方向',
                  dataIndex: 'side',
                  render: (side: string) => (side === 'buy' ? '买入' : '卖出'),
                },
                { title: '建议数量', dataIndex: 'quantity' },
                {
                  title: '参考价',
                  dataIndex: 'reference_price',
                  render: (price: number) => price.toFixed(2),
                },
                {
                  title: '数量依据',
                  dataIndex: 'sizing_reasons',
                  render: (reasons: string[]) => reasons.join('、'),
                },
                {
                  title: '委托',
                  key: 'propose',
                  render: (_, order) => (
                    <Button
                      size="small"
                      loading={proposing === order.stock_code}
                      disabled={
                        busy ||
                        proposing !== null ||
                        proposed.includes(order.stock_code)
                      }
                      onClick={() => void proposeDaily(order)}
                    >
                      {proposed.includes(order.stock_code)
                        ? '已提议，待审批'
                        : '提议开盘委托'}
                    </Button>
                  ),
                },
              ]}
            />
          ) : null}
        </>
      ) : null}

      {intradayAssessment ? (
        <section aria-label="盘中风险结果">
          <Descriptions column={1} size="small" style={{ marginBlock: 12 }}>
            <Descriptions.Item label="风险产物">
              #{intradayAssessment.risk_artifact_id}
            </Descriptions.Item>
            <Descriptions.Item label="引擎版本">
              {intradayAssessment.engine_version}
            </Descriptions.Item>
            <Descriptions.Item label="账户版本">
              {intradayAssessment.account_revision}
            </Descriptions.Item>
            <Descriptions.Item label="风险设置版本">
              v{intradayAssessment.risk_settings_version}
            </Descriptions.Item>
            <Descriptions.Item label="风险拒绝">
              {intradayAssessment.rejected ? '是' : '否'}
            </Descriptions.Item>
          </Descriptions>
          {intradayAssessment.rejected ? (
            <Alert
              type="warning"
              showIcon
              message="风险引擎拒绝了本次盘中提议"
              description={intradayAssessment.rejection_reasons.join('；')}
            />
          ) : null}
          {intradayAssessment.orders.length ? (
            <Table
              size="small"
              pagination={false}
              rowKey={(row) => `${row.stock_code}:${row.side}:${row.limit_price}`}
              dataSource={intradayAssessment.orders}
              scroll={{ x: true }}
              columns={[
                { title: '股票', dataIndex: 'stock_code' },
                {
                  title: '方向',
                  dataIndex: 'side',
                  render: (side: string) => sideLabel(side),
                },
                { title: '数量', dataIndex: 'quantity' },
                {
                  title: '限价',
                  dataIndex: 'limit_price',
                  render: (price: string) => formatPaperMoney(price),
                },
                {
                  title: '执行模式',
                  dataIndex: 'execution_mode',
                  render: () => '盘中快照限价单',
                },
                {
                  title: '委托',
                  key: 'propose',
                  render: (_, order) => (
                    <Button
                      size="small"
                      loading={proposing === order.stock_code}
                      disabled={
                        busy ||
                        proposing !== null ||
                        proposed.includes(order.stock_code)
                      }
                      onClick={() => void proposeIntraday(order)}
                    >
                      {proposed.includes(order.stock_code)
                        ? '已提议，待审批'
                        : '提议盘中委托'}
                    </Button>
                  ),
                },
              ]}
            />
          ) : null}
          <Prose as="p">
            预估费用：批准时按服务端费用版本重新计算；提议不冻结资金、不承诺成交。
          </Prose>
          <Prose as="p">有效期限：当日有效（以服务端订单 valid_until 为准）。</Prose>
          <Prose as="p">
            提议后须由人工批准；提议与批准分离，Agent 不能批准自己的提议。
          </Prose>
          {Object.entries(proposedOrders).map(([code, order]) => (
            <Prose as="p" key={code}>
              已提议 {code}：订单 {order.orderId}，审批 #{order.approvalId}。
              <Link to={`/paper?order_id=${encodeURIComponent(order.orderId)}`}>
                查看订单 {order.orderId}
              </Link>
            </Prose>
          ))}
        </section>
      ) : null}
    </section>
  )
}
