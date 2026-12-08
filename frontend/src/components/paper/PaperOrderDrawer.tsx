import { useEffect, useId, useRef, useState } from 'react'
import {
  Alert,
  Button,
  Descriptions,
  Drawer,
  Input,
  InputNumber,
  Radio,
  Space,
  Typography,
} from 'antd'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { getApiErrorMessage } from '../../services/api'
import { describePaperError } from '../../services/paperErrors'
import { invalidatePaperState, paperApi } from '../../services/paper'
import { paperKeys } from '../../services/queryKeys'
import type {
  OrderIntent,
  OrderView,
  PaperOrderSide,
  PreviewView,
} from '../../types/paper'
import { normalizeStockCode } from '../../utils/stockIdentity'
import StockSearch from '../StockSearch'
import { PaperBuyQuoteDetails } from './PaperBuyQuoteDetails'
import { formatPaperMoney } from './formatMoney'
import { RiskSettingsEditor } from './RiskSettingsEditor'

interface PreviewRisk {
  allowed?: boolean
  reason_code?: string | null
  required_cash?: string
  available_cash?: string
  estimated_fees?: {
    commission?: string
    stamp_tax?: string
    transfer_fee?: string
    total?: string
  }
  stop_risk?: string
  quote?: {
    source_id?: string
    vendor?: string
    last_price?: string
    market_at?: string
    received_at?: string
    stale?: boolean
  }
  sellable_shares?: number
  position?: { listed?: number; pending?: number; economic?: number }
}

const QUANTITY_TEXT = /^\d+$/
const PRICE_TEXT = /^\d+(?:\.\d+)?$/

function makeIdempotencyKey(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID()
  }
  return `paper-${Date.now()}-${Math.random().toString(36).slice(2)}`
}

function intentFingerprint(intent: OrderIntent): string {
  return [intent.stock_code, intent.side, intent.quantity, intent.limit_price].join('|')
}

function buildOrderIntent(
  stockCodeRaw: string,
  side: PaperOrderSide,
  quantityTextRaw: string,
  limitPriceRaw: string,
): OrderIntent | null {
  const stockCodeValue = normalizeStockCode(stockCodeRaw) ?? stockCodeRaw.trim()
  const quantityText = quantityTextRaw.trim()
  const priceText = limitPriceRaw.trim()
  const quantityValue = QUANTITY_TEXT.test(quantityText)
    ? Number(quantityText)
    : Number.NaN
  const priceValid = PRICE_TEXT.test(priceText) && !/^0+(?:\.0+)?$/.test(priceText)
  if (
    !stockCodeValue ||
    !Number.isSafeInteger(quantityValue) ||
    quantityValue <= 0 ||
    !priceValid
  ) {
    return null
  }
  return {
    stock_code: stockCodeValue,
    side,
    quantity: quantityValue,
    limit_price: priceText,
    execution_mode: 'intraday_snapshot',
  }
}

function formatOrderNotional(intent: OrderIntent | null): string {
  if (!intent) return '—'
  const [whole, fraction = ''] = intent.limit_price.split('.')
  const product = (BigInt(whole + fraction) * BigInt(intent.quantity)).toString()
  if (!fraction) return formatPaperMoney(product)
  const padded = product.padStart(fraction.length + 1, '0')
  return formatPaperMoney(
    `${padded.slice(0, -fraction.length)}.${padded.slice(-fraction.length)}`,
  )
}

function paperErrorCode(error: unknown): string | undefined {
  const response = (error as { response?: { data?: { error?: { code?: string } } } })
    ?.response
  return response?.data?.error?.code
}

function isAmbiguousTimeout(error: unknown): boolean {
  const shaped = error as {
    code?: string
    isAxiosError?: boolean
    response?: unknown
  }
  return (
    shaped?.code === 'ECONNABORTED' ||
    (shaped?.isAxiosError === true && shaped?.response == null)
  )
}

function formatTimestamp(value: string | undefined): string {
  if (!value) return '—'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  return date.toLocaleString('zh-CN', { hour12: false })
}

function explainPreviewReason(reason: string | null | undefined): string {
  if (!reason) return ''
  if (reason === 'risk_settings_missing') {
    return '缺少该证券的风险设置，请先保存止损距离后再预检。'
  }
  if (reason === 'paper_paused') return '模拟盘已暂停新报单，请恢复后再试。'
  if (reason === 'paper_mode_conflict') return '账户尚未切换到盘中模拟模式。'
  if (reason === 'insufficient_cash') return '可用资金不足，请降低数量或限价。'
  if (reason === 'sell_availability_missing') {
    return '可卖股份不足或违反 T+1，不能卖出当日买入股份。'
  }
  if (reason === 'execution_facts_stale' || reason === 'stale_account_facts') {
    return '行情或账户证据已过期，请重新预检。'
  }
  if (reason.startsWith('open_order_conflict')) {
    return '该证券已有未完成委托，同一证券首版仅允许一笔活动委托。'
  }
  return `预检未通过：${reason}`
}

type ConfirmFailure = {
  message: string
  clearPreview: boolean
}

function explainConfirmFailure(error: unknown): ConfirmFailure {
  const code = paperErrorCode(error)
  const message = describePaperError(error)
  if (isAmbiguousTimeout(error)) {
    return {
      message:
        '请求超时，无法确认委托是否已受理。请使用同一确认重试，系统会返回原委托结果。',
      clearPreview: false,
    }
  }
  if (code === 'preview_expired') {
    return { message: '预检已过期，请重新预检后再确认。', clearPreview: true }
  }
  if (code === 'preview_stale') {
    return {
      message: '账户、行情或预检参数已变化，预检已失效，请重新预检后再确认。',
      clearPreview: true,
    }
  }
  if (code === 'risk_settings_changed') {
    return {
      message: '风险设置版本已变化，请重新预检后再确认。',
      clearPreview: true,
    }
  }
  if (code === 'paper_paused') {
    return {
      message: '模拟盘已暂停新报单，请恢复交易后再确认。',
      clearPreview: false,
    }
  }
  if (message.includes('sell_availability_missing') || /T\+1/.test(message)) {
    return {
      message: '卖出数量超过可卖股份或违反 T+1，请调整后重新预检。',
      clearPreview: true,
    }
  }
  return { message, clearPreview: false }
}

/**
 * Shared manual order drawer.
 *
 * Three invariants are enforced here:
 * 1. Preview is read-only: only an explicit "确认模拟买入/卖出" click calls the
 *    order endpoint.
 * 2. The idempotency key belongs to one economic intent. Any parameter change
 *    discards the preview and rotates the key; refreshing a preview for the
 *    same intent (including after a timeout) keeps it.
 * 3. The 30 second deadline comes from the server's `expires_at`; expiry,
 *    parameter changes and a changed account-wide risk settings version all
 *    disable confirmation.
 */
export function PaperOrderDrawer({
  open,
  stockCode,
  side,
  onClose,
  onCompleted,
  matchingModel,
  taxDisclosure,
  availableCash,
}: {
  open: boolean
  stockCode?: string
  side?: PaperOrderSide
  onClose: () => void
  onCompleted?: (order: OrderView) => void
  /** Server-reported matching model (`summary.matching_model`). */
  matchingModel?: string | null
  /** Server-reported tax disclosure (`summary.tax_disclosure`). */
  taxDisclosure?: string | null
  /** Pass the page's existing summary where available; other entries load it on open. */
  availableCash?: string | null
}) {
  const queryClient = useQueryClient()
  const settingsQuery = useQuery({
    queryKey: paperKeys.riskSettings(),
    queryFn: () => paperApi.getRiskSettings(),
    enabled: open,
  })

  const stockInputId = useId()
  const [code, setCode] = useState(stockCode ?? '')
  const [stockName, setStockName] = useState('')
  const [orderSide, setOrderSide] = useState<PaperOrderSide>(side ?? 'buy')
  const [quantity, setQuantity] = useState('')
  const [limitPrice, setLimitPrice] = useState('')
  const [preview, setPreview] = useState<PreviewView | null>(null)
  const [previewIntent, setPreviewIntent] = useState<OrderIntent | null>(null)
  const [previewing, setPreviewing] = useState(false)
  const [confirming, setConfirming] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [confirmedOrder, setConfirmedOrder] = useState<OrderView | null>(null)
  const [clock, setClock] = useState(() => Date.now())
  const keyRef = useRef<{ fingerprint: string; key: string } | null>(null)
  const confirmingRef = useRef(false)
  const previewInFlightRef = useRef(false)
  // Monotonic token for preview requests.  Any edit, parent prop change or
  // reset invalidates responses that were already in flight.
  const previewGenerationRef = useRef(0)
  const priceEntryRef = useRef<{ code: string; source: 'empty' | 'auto' | 'manual' }>({
    code: normalizeStockCode(stockCode) ?? '',
    source: 'empty',
  })

  const selectedCode = normalizeStockCode(code)
  const isBuy = orderSide === 'buy'
  const summaryQuery = useQuery({
    queryKey: paperKeys.summary(),
    queryFn: () => paperApi.getSummary(),
    enabled: open && isBuy && availableCash === undefined,
    staleTime: 3000,
  })
  const buyQuoteQuery = useQuery({
    queryKey: paperKeys.buyQuote(selectedCode ?? ''),
    queryFn: ({ signal }) => paperApi.getBuyQuote(selectedCode!, signal),
    enabled: open && isBuy && selectedCode != null,
    retry: false,
    refetchInterval: open && isBuy && selectedCode ? 5000 : false,
    refetchIntervalInBackground: false,
  })
  const buyQuote =
    buyQuoteQuery.data?.stock_code === selectedCode ? buyQuoteQuery.data : undefined
  const buyQuoteExpiry = Date.parse(buyQuote?.usable_until ?? '')
  const usableBuyPrice =
    !buyQuoteQuery.isError && !buyQuote?.reason && buyQuoteExpiry > Date.now()
      ? (buyQuote?.last_price ?? null)
      : null

  useEffect(() => {
    previewGenerationRef.current += 1
    previewInFlightRef.current = false
    setPreviewing(false)
    setCode(stockCode ?? '')
    setStockName('')
    setOrderSide(side ?? 'buy')
    setQuantity('')
    setLimitPrice('')
    priceEntryRef.current = {
      code: normalizeStockCode(stockCode) ?? '',
      source: 'empty',
    }
    setPreview(null)
    setPreviewIntent(null)
    setError('')
    setNotice('')
    setConfirmedOrder(null)
    setClock(Date.now())
    keyRef.current = null
  }, [open, stockCode, side])

  useEffect(() => {
    const entry = priceEntryRef.current
    if (
      open &&
      isBuy &&
      selectedCode === entry.code &&
      entry.source === 'empty' &&
      usableBuyPrice
    ) {
      // Seed once per selection. Live price updates never rewrite the limit.
      entry.source = 'auto'
      setLimitPrice(usableBuyPrice)
    }
  }, [open, isBuy, selectedCode, usableBuyPrice])

  useEffect(() => {
    if (!preview && !(open && isBuy && usableBuyPrice)) return undefined
    const timer = window.setInterval(() => setClock(Date.now()), 1000)
    return () => window.clearInterval(timer)
  }, [preview, open, isBuy, usableBuyPrice])

  const previewRisk = (preview?.risk ?? {}) as PreviewRisk
  const normalizedCode = normalizeStockCode(code) ?? code.trim()
  const targetStop = normalizedCode
    ? settingsQuery.data?.stops[normalizedCode]
    : undefined
  const needsRiskSetting =
    orderSide === 'buy' &&
    settingsQuery.data != null &&
    !targetStop &&
    Boolean(normalizedCode)
  const settingsChanged =
    preview != null &&
    settingsQuery.data?.version != null &&
    settingsQuery.data.version !== preview.risk_settings_version
  const expired =
    preview != null &&
    Number.isFinite(Date.parse(preview.expires_at)) &&
    clock >= Date.parse(preview.expires_at)
  // Only an explicit `allowed: true` authorizes confirmation. A missing field
  // is not permission — it means the server did not approve this preview.
  const previewAllowed = previewRisk.allowed === true
  const currentIntent = buildOrderIntent(code, orderSide, quantity, limitPrice)
  const currentFingerprint = currentIntent ? intentFingerprint(currentIntent) : null
  const previewFingerprint = previewIntent ? intentFingerprint(previewIntent) : null
  const intentMatchesPreview =
    currentFingerprint != null && currentFingerprint === previewFingerprint
  const canConfirm =
    preview != null &&
    previewIntent != null &&
    intentMatchesPreview &&
    !expired &&
    !settingsChanged &&
    previewAllowed &&
    confirmedOrder == null

  const sideLabel = orderSide === 'buy' ? '买入' : '卖出'

  const discardPreview = (keepKey: boolean) => {
    previewGenerationRef.current += 1
    setPreview(null)
    setPreviewIntent(null)
    setError('')
    setNotice('')
    setConfirmedOrder(null)
    if (!keepKey) keyRef.current = null
  }

  const runPreview = async () => {
    if (previewInFlightRef.current) return
    const intent = buildOrderIntent(code, orderSide, quantity, limitPrice)
    if (intent == null) {
      setError('请填写有效的证券代码、整数股数（大于 0）和大于 0 的限价。')
      return
    }
    const generation = previewGenerationRef.current + 1
    previewGenerationRef.current = generation
    previewInFlightRef.current = true
    setPreviewing(true)
    setError('')
    setNotice('')
    setConfirmedOrder(null)
    try {
      const view = await paperApi.previewOrder(intent)
      // A late response for an intent the user has already edited must never
      // restore an obsolete preview/confirmation target.
      if (generation !== previewGenerationRef.current) return
      setPreview(view)
      setPreviewIntent(intent)
      setClock(Date.now())
      const fingerprint = intentFingerprint(intent)
      if (keyRef.current?.fingerprint !== fingerprint) {
        keyRef.current = { fingerprint, key: makeIdempotencyKey() }
      }
    } catch (caught) {
      if (generation !== previewGenerationRef.current) return
      setError(getApiErrorMessage(caught))
      setPreview(null)
      setPreviewIntent(null)
    } finally {
      previewInFlightRef.current = false
      setPreviewing(false)
    }
  }

  const handleConfirm = async () => {
    if (
      confirmingRef.current ||
      !canConfirm ||
      preview == null ||
      previewIntent == null ||
      currentIntent == null ||
      intentFingerprint(currentIntent) !== intentFingerprint(previewIntent)
    )
      return
    const key = keyRef.current?.key
    if (!key) {
      setError('缺少本次经济意图的确认标识，请重新预检。')
      return
    }
    confirmingRef.current = true
    setConfirming(true)
    setError('')
    setNotice('')
    let order: OrderView
    try {
      order = await paperApi.confirmOrder(
        { intent: currentIntent, preview_id: preview.preview_id },
        key,
      )
    } catch (caught) {
      const failure = explainConfirmFailure(caught)
      setError(failure.message)
      if (paperErrorCode(caught) === 'risk_settings_changed') {
        void settingsQuery.refetch()
      }
      if (failure.clearPreview) {
        setPreview(null)
        setPreviewIntent(null)
      }
      return
    } finally {
      confirmingRef.current = false
      setConfirming(false)
    }
    setConfirmedOrder(order)
    setPreview(null)
    setPreviewIntent(null)
    setNotice('')
    await invalidatePaperState(queryClient).catch(() => undefined)
    onCompleted?.(order)
  }

  const fillCurrentPrice = () => {
    const lastPrice = isBuy
      ? buyQuoteExpiry > Date.now()
        ? usableBuyPrice
        : null
      : previewRisk.quote?.last_price
    if (!lastPrice) return
    priceEntryRef.current.source = 'manual'
    setLimitPrice(String(lastPrice))
    // Filling a price changes the economic intent; it must be previewed again.
    discardPreview(false)
  }

  const changeField = (apply: () => void) => {
    apply()
    discardPreview(false)
  }

  const handleSettingsSaved = () => {
    discardPreview(true)
    setNotice('风险设置已保存，请重新预检后再确认。')
  }

  return (
    <Drawer
      open={open}
      onClose={onClose}
      width={480}
      title={`模拟${sideLabel}委托${normalizedCode ? ` · ${normalizedCode}` : ''}`}
    >
      <Space direction="vertical" size={12} style={{ width: '100%' }}>
        <div aria-label="委托参数">
          <Typography.Text strong>委托参数</Typography.Text>
          {isBuy ? (
            <div style={{ marginTop: 8 }}>
              <label htmlFor={stockInputId} className="paper-editor-label">
                证券代码
              </label>
              <StockSearch
                id={stockInputId}
                allowClear
                value={selectedCode ?? undefined}
                onChange={(nextCode, option) => {
                  const next = normalizeStockCode(nextCode) ?? ''
                  if (next === selectedCode) return
                  changeField(() => {
                    priceEntryRef.current = { code: next, source: 'empty' }
                    setCode(next)
                    setStockName(next ? option.name : '')
                    setLimitPrice('')
                    setQuantity('')
                  })
                }}
              />
              {selectedCode && (
                <PaperBuyQuoteDetails
                  code={selectedCode}
                  name={buyQuote?.stock_name || stockName || null}
                  quote={buyQuote}
                  live={usableBuyPrice != null}
                  loading={buyQuoteQuery.isFetching}
                  failed={buyQuoteQuery.isError}
                  onRetry={() => void buyQuoteQuery.refetch()}
                />
              )}
            </div>
          ) : (
            <label style={{ display: 'block', marginTop: 8 }}>
              <span className="paper-editor-label">证券代码</span>
              <Input
                aria-label="证券代码"
                value={code}
                onChange={(event) =>
                  changeField(() => {
                    const next = event.target.value
                    setCode(next)
                    setStockName('')
                    priceEntryRef.current = {
                      code: normalizeStockCode(next) ?? '',
                      source: limitPrice ? 'manual' : 'empty',
                    }
                  })
                }
                placeholder="如 sh.600000"
              />
            </label>
          )}
          <div style={{ marginTop: 8 }}>
            <Typography.Text>方向</Typography.Text>
            <Radio.Group
              value={orderSide}
              onChange={(event) =>
                changeField(() => {
                  const next = event.target.value as PaperOrderSide
                  if (next === 'sell' && priceEntryRef.current.source === 'auto') {
                    setLimitPrice('')
                    priceEntryRef.current.source = 'empty'
                  }
                  setOrderSide(next)
                })
              }
              style={{ display: 'block', marginTop: 4 }}
            >
              <Radio.Button value="buy">买入</Radio.Button>
              <Radio.Button value="sell">卖出</Radio.Button>
            </Radio.Group>
          </div>
          <label style={{ display: 'block', marginTop: 8 }}>
            <span className="paper-editor-label">数量（股）</span>
            <InputNumber
              stringMode
              min="1"
              step="100"
              value={quantity}
              aria-label="数量（股）"
              style={{ width: '100%' }}
              onChange={(value) =>
                changeField(() => setQuantity(value == null ? '' : String(value)))
              }
            />
          </label>
          <label style={{ display: 'block', marginTop: 8 }}>
            <span className="paper-editor-label">限价（元）</span>
            <InputNumber
              stringMode
              min="0.01"
              value={limitPrice}
              aria-label="限价（元）"
              style={{ width: '100%' }}
              onChange={(value) =>
                changeField(() => {
                  priceEntryRef.current.source = 'manual'
                  setLimitPrice(value == null ? '' : String(value))
                })
              }
            />
          </label>
          {isBuy && (
            <dl className="paper-buy-totals">
              <div>
                <dt>可用资金（元）</dt>
                <dd>
                  {formatPaperMoney(
                    availableCash ?? summaryQuery.data?.available_cash ?? null,
                  )}
                </dd>
              </div>
              <div>
                <dt>预计买入金额（元）</dt>
                <dd>{formatOrderNotional(currentIntent)}</dd>
              </div>
            </dl>
          )}
          <Space style={{ marginTop: 8 }} wrap>
            <Button
              onClick={fillCurrentPrice}
              disabled={isBuy ? usableBuyPrice == null : !previewRisk.quote?.last_price}
            >
              填入当前价
            </Button>
            <Button
              type="primary"
              aria-label="预检"
              onClick={() => void runPreview()}
              loading={previewing}
            >
              预检
            </Button>
          </Space>
          <Typography.Text type="secondary" style={{ display: 'block', marginTop: 4 }}>
            {isBuy
              ? '行情刷新不改已填限价。预计金额不含费用，预检和确认仍需手动操作。'
              : '“填入当前价”只填写限价，不提交委托；成交仍是限价单。'}
          </Typography.Text>
        </div>

        {error ? <Alert type="error" showIcon message={error} /> : null}
        {notice ? <Alert type="info" showIcon message={notice} /> : null}
        {confirmedOrder ? (
          <Alert
            type="success"
            showIcon
            message={`委托已报：${confirmedOrder.order_id}（状态 ${confirmedOrder.status}）`}
          />
        ) : null}

        {needsRiskSetting ? (
          <Alert
            type="warning"
            showIcon
            message="买入前须先保存该证券的止损距离（对全仓生效）。"
            description={
              <RiskSettingsEditor
                stockCode={normalizedCode}
                onSaved={handleSettingsSaved}
              />
            }
          />
        ) : null}

        {preview && previewIntent ? (
          <section aria-label="预检结果">
            <Typography.Text strong>预检结果</Typography.Text>
            <Descriptions column={1} size="small" style={{ marginBlock: 8 }}>
              <Descriptions.Item label="预计费用合计">
                {formatPaperMoney(previewRisk.estimated_fees?.total ?? null)}
              </Descriptions.Item>
              <Descriptions.Item label="佣金 / 印花税 / 过户费">
                {`${formatPaperMoney(previewRisk.estimated_fees?.commission ?? null)} / ${formatPaperMoney(previewRisk.estimated_fees?.stamp_tax ?? null)} / ${formatPaperMoney(previewRisk.estimated_fees?.transfer_fee ?? null)}`}
              </Descriptions.Item>
              <Descriptions.Item label="所需资金">
                {formatPaperMoney(previewRisk.required_cash ?? null)}
              </Descriptions.Item>
              <Descriptions.Item label="可用资金">
                {formatPaperMoney(previewRisk.available_cash ?? null)}
              </Descriptions.Item>
              <Descriptions.Item label="可卖股份">
                {previewRisk.sellable_shares ?? '—'}
              </Descriptions.Item>
              <Descriptions.Item label="行情来源">
                {previewRisk.quote?.vendor ?? '—'}
                {previewRisk.quote?.source_id
                  ? `（${previewRisk.quote.source_id}）`
                  : ''}
              </Descriptions.Item>
              <Descriptions.Item label="行情时间">
                {formatTimestamp(previewRisk.quote?.market_at)}
                {previewRisk.quote?.stale ? '（已标记过期）' : ''}
              </Descriptions.Item>
              <Descriptions.Item label="风险设置版本">
                v{preview.risk_settings_version}
              </Descriptions.Item>
              <Descriptions.Item label="经济指纹">
                {preview.economic_fingerprint}
              </Descriptions.Item>
            </Descriptions>
            {previewAllowed ? (
              <Alert
                type="success"
                showIcon
                message="预检通过；确认前服务端会再次校验账户、行情和风险。"
              />
            ) : (
              <Alert
                type="warning"
                showIcon
                message={explainPreviewReason(previewRisk.reason_code)}
              />
            )}
            {settingsChanged ? (
              <Alert
                type="warning"
                showIcon
                message="全账户风险设置版本已在其他操作中变化，请重新预检后再确认。"
                style={{ marginTop: 8 }}
              />
            ) : null}
            {expired ? (
              <Alert
                type="warning"
                showIcon
                message={`预检已过期（有效期至 ${formatTimestamp(preview.expires_at)}），请重新预检后再确认。`}
                style={{ marginTop: 8 }}
              />
            ) : null}
            <Typography.Paragraph type="secondary" style={{ marginTop: 8 }}>
              30 秒有效，截止时间以服务端 expires_at 为准。
            </Typography.Paragraph>
            <Typography.Paragraph type="secondary">
              止损距离仅用于风险测算，不会自动卖出。
            </Typography.Paragraph>
            <Typography.Paragraph type="secondary">
              撮合模型：{matchingModel ?? 'snapshot-limit-v1'}
              （提交后的新快照到价，按限价整笔模拟成交）。
            </Typography.Paragraph>
            <Typography.Paragraph type="secondary">
              税务披露：{taxDisclosure ?? '金额已扣交易费用，未模拟红利差异税。'}
            </Typography.Paragraph>
            <Typography.Paragraph strong aria-label="待确认委托摘要">
              将提交：{currentIntent?.stock_code} · {sideLabel}{' '}
              {currentIntent?.quantity} 股 · 限价{' '}
              {formatPaperMoney(currentIntent?.limit_price ?? null)}
            </Typography.Paragraph>
            <Button
              type="primary"
              danger={orderSide === 'sell'}
              block
              disabled={!canConfirm}
              loading={confirming}
              onClick={() => void handleConfirm()}
            >
              确认模拟{sideLabel}
            </Button>
            <Typography.Text
              type="secondary"
              style={{ display: 'block', marginTop: 4 }}
            >
              只有明确点击“确认模拟{sideLabel}”才会报单并冻结资金；预检不冻结、不成交。
            </Typography.Text>
          </section>
        ) : null}
      </Space>
    </Drawer>
  )
}
