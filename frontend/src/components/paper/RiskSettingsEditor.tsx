import { useEffect, useRef, useState } from 'react'
import { Alert, Button, InputNumber, Space, Typography } from 'antd'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { getApiErrorMessage } from '../../services/api'
import { invalidatePaperState, paperApi } from '../../services/paper'
import { paperKeys } from '../../services/queryKeys'
import type { DecimalString } from '../../types/paper'
import { formatPaperMoney } from './formatMoney'
import { normalizeStockCode } from '../../utils/stockIdentity'

const PERCENT_TEXT = /^\d+(?:\.\d{1,4})?$/

/** Shift decimal text right by `places` (negative shifts left) without floats. */
function shiftDecimalText(text: string, places: number): string | null {
  const match = /^(\d+)(?:\.(\d+))?$/.exec(text.trim())
  if (!match) return null
  const digits = (match[1] + (match[2] ?? '')).replace(/^0+(?=\d)/, '') || '0'
  const scale = (match[2]?.length ?? 0) - places
  if (scale <= 0) return digits + '0'.repeat(-scale)
  const padded = digits.padStart(scale + 1, '0')
  const whole = padded.slice(0, padded.length - scale)
  const fraction = padded.slice(padded.length - scale).replace(/0+$/, '')
  return fraction ? `${whole}.${fraction}` : whole
}

/** Ratio text (0.05) -> display percent (5.00). */
export function ratioToPercentText(ratio: DecimalString): string {
  const shifted = shiftDecimalText(String(ratio), 2)
  return shifted == null ? '' : formatPaperMoney(shifted)
}

/** User percent text (5) -> ratio text (0.05); null when invalid or out of (0, 1]. */
export function percentToRatioText(percent: string): string | null {
  const trimmed = percent.trim()
  if (!PERCENT_TEXT.test(trimmed)) return null
  const ratio = shiftDecimalText(trimmed, -2)
  if (ratio == null) return null
  const numeric = Number(ratio)
  if (!Number.isFinite(numeric) || numeric <= 0 || numeric > 1) return null
  return ratio
}

function paperErrorCode(error: unknown): string | undefined {
  const response = (error as { response?: { data?: { error?: { code?: string } } } })
    ?.response
  return response?.data?.error?.code
}

/**
 * Account-wide stop-loss assumption editor for one security.
 *
 * Saving is a separate, explicit user operation (never a side effect of
 * editing or of the order flow).  The request carries the version that was
 * read; a 409 refreshes that version instead of silently overwriting a newer
 * value written by another tab.
 */
export function RiskSettingsEditor({
  stockCode,
  onSaved,
}: {
  stockCode: string
  onSaved?: () => void
}) {
  const queryClient = useQueryClient()
  const settingsQuery = useQuery({
    queryKey: paperKeys.riskSettings(),
    queryFn: () => paperApi.getRiskSettings(),
    enabled: Boolean(stockCode),
  })
  const code = normalizeStockCode(stockCode) ?? stockCode

  const [stopText, setStopText] = useState('')
  const [dirty, setDirty] = useState(false)
  const [busy, setBusy] = useState(false)
  const busyRef = useRef(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')

  useEffect(() => {
    setStopText('')
    setDirty(false)
    setError('')
    setNotice('')
  }, [stockCode])

  const stopForCode = settingsQuery.data?.stops[code]
  useEffect(() => {
    if (dirty || stopForCode == null) return
    const text = ratioToPercentText(stopForCode)
    if (text) setStopText(text)
  }, [dirty, stopForCode])

  const version = settingsQuery.data?.version

  const handleSave = async () => {
    if (busyRef.current) return
    const ratio = percentToRatioText(stopText)
    if (ratio == null) {
      setError('止损距离须大于 0 且不超过 100%。')
      return
    }
    if (version == null) {
      setError('尚未读取到全账户风险设置版本，请稍后重试。')
      return
    }
    busyRef.current = true
    setBusy(true)
    setError('')
    setNotice('')
    try {
      const saved = await paperApi.saveRiskSetting({
        stock_code: code,
        stop_loss_pct: ratio,
        expected_version: version,
      })
      queryClient.setQueryData(paperKeys.riskSettings(), saved)
      await invalidatePaperState(queryClient).catch(() => undefined)
      setDirty(false)
      setNotice('风险设置已保存，对全仓生效。')
      onSaved?.()
    } catch (caught) {
      const errorCode = paperErrorCode(caught)
      if (errorCode === 'risk_settings_version_conflict') {
        setError('风险设置已被其他操作更新，已读取最新版本，请核对后再保存。')
        // Read the new version; never replay the stale write automatically.
        await settingsQuery.refetch()
      } else if (errorCode === 'risk_settings_locked') {
        setError('存在已激活委托，请先撤单后再修改风险设置。')
      } else if (errorCode === 'risk_settings_invalid') {
        setError(getApiErrorMessage(caught) || '风险设置参数无效。')
      } else {
        setError(getApiErrorMessage(caught))
      }
    } finally {
      busyRef.current = false
      setBusy(false)
    }
  }

  return (
    <section aria-label="证券风险设置">
      <Space direction="vertical" size={8} style={{ width: '100%' }}>
        <Typography.Text strong>{code} 的止损距离</Typography.Text>
        <Typography.Text>
          该止损距离对全仓生效：同一证券的全部已上市及待上市持仓共用这一个假设。
        </Typography.Text>
        <Typography.Text type="secondary">
          如存在已激活委托，请先撤单再修改设置。保存后本证券现有预检和待审批提议将失效，需要重新预检/重新提议。
        </Typography.Text>
        <label>
          <span className="paper-editor-label">止损距离（%）</span>
          <InputNumber
            stringMode
            min="0.01"
            max="100"
            value={stopText}
            aria-label="止损距离（%）"
            style={{ width: '100%' }}
            onChange={(value) => {
              setStopText(value == null ? '' : String(value))
              setDirty(true)
              setError('')
              setNotice('')
            }}
          />
        </label>
        <Typography.Text type="secondary">
          止损距离仅用于风险测算，不会自动卖出。
        </Typography.Text>
        <Typography.Text type="secondary">
          当前全账户设置版本：v{version ?? '—'}
        </Typography.Text>
        <Button
          type="primary"
          onClick={() => void handleSave()}
          loading={busy}
          disabled={settingsQuery.isLoading}
        >
          保存风险设置
        </Button>
        {error ? <Alert type="error" showIcon message={error} /> : null}
        {notice ? <Alert type="success" showIcon message={notice} /> : null}
      </Space>
    </section>
  )
}
