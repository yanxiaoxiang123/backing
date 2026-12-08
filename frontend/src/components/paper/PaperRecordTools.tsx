import { useState, type FormEvent } from 'react'
import { Alert, Button, Input, Select } from 'antd'
import { getApiErrorMessage } from '../../services/api'
import { paperApi } from '../../services/paper'
import type { OrderView, PaperFillRecord, PaperRecordFilters } from '../../types/paper'
import { normalizeStockCode } from '../../utils/stockIdentity'
import { formatShanghaiTime } from '../agent/ApprovalCard'
import { PAPER_MODE_LABELS, PAPER_SOURCE_LABELS } from './labels'

export const ORDER_STATUS_LABELS: Record<string, string> = {
  pending_approval: '待审批',
  approved: '已批准',
  open: '挂单中',
  partially_filled: '部分成交',
  filled: '已成交',
  cancelled: '已撤单',
  expired: '已过期',
  rejected: '已拒绝',
}

export type TradeRecordKind = 'orders' | 'fills'

function csvCell(value: string | number | null | undefined): string {
  const text = String(value ?? '')
  // Preserve negative numeric amounts, but prevent text from becoming a spreadsheet formula.
  const safe =
    /^[\t\r\n]|^\s*[=+\-@＝＋－＠]/u.test(text) && !/^-?\d+(?:\.\d+)?$/.test(text)
      ? `'${text}`
      : text
  return `"${safe.replace(/"/g, '""')}"`
}

export function buildTradeCsv(
  kind: TradeRecordKind,
  rows: (OrderView | PaperFillRecord)[],
): string {
  const common = ['订单号', '证券代码', '方向', '数量（股）', '来源', '执行模式']
  const headers =
    kind === 'orders'
      ? [...common, '状态', '限价（元）', '报单时间（北京时间）', '有效期（北京时间）']
      : [
          '成交编号',
          ...common,
          '成交日',
          '成交价（元）',
          '佣金（元）',
          '印花税（元）',
          '过户费（元）',
          '费用合计（元）',
        ]
  const values = rows.map((row) => {
    const fields = [
      row.order_id,
      row.stock_code,
      row.side === 'buy' ? '买入' : '卖出',
      row.quantity,
      PAPER_SOURCE_LABELS[row.source] ?? row.source,
      PAPER_MODE_LABELS[row.execution_mode] ?? row.execution_mode,
    ]
    return 'trade_date' in row
      ? [
          row.id,
          ...fields,
          row.trade_date,
          row.price,
          row.commission,
          row.stamp_tax,
          row.transfer_fee,
          row.total_fees,
        ]
      : [
          ...fields,
          ORDER_STATUS_LABELS[row.status] ?? row.status,
          row.limit_price,
          formatShanghaiTime(row.created_at),
          formatShanghaiTime(row.valid_until),
        ]
  })
  return (
    '﻿' + [headers, ...values].map((row) => row.map(csvCell).join(',')).join('\r\n')
  )
}

export async function fetchTradeExport(
  kind: TradeRecordKind,
  filters: PaperRecordFilters,
): Promise<string> {
  const rows: (OrderView | PaperFillRecord)[] = []
  const seen = new Set<string>()
  let cursor: string | null = null
  do {
    const params: PaperRecordFilters = { ...filters, cursor, limit: 100 }
    if (kind === 'orders') {
      const page = await paperApi.getOrders(params)
      rows.push(...page.orders)
      cursor = page.next_cursor
    } else {
      const page = await paperApi.getRecords('fills', params)
      rows.push(...(page.fills ?? []))
      cursor = page.next_cursor
    }
    if (cursor && seen.has(cursor)) throw new Error('导出分页异常，请重试。')
    if (cursor && rows.length >= 5000)
      throw new Error('结果超过 5000 条，请缩小日期范围后重试。')
    if (cursor) seen.add(cursor)
  } while (cursor)
  return buildTradeCsv(kind, rows)
}

export function PaperRecordTools({
  kind,
  filters,
  onFilter,
  focused = false,
}: {
  kind: TradeRecordKind
  filters: PaperRecordFilters
  onFilter: (filters: PaperRecordFilters) => void
  focused?: boolean
}) {
  const [draft, setDraft] = useState<PaperRecordFilters>({})
  const [filterError, setFilterError] = useState('')
  const [exportError, setExportError] = useState('')
  const [exporting, setExporting] = useState(false)
  const apply = (event: FormEvent) => {
    event.preventDefault()
    const input = draft.stock_code?.trim()
    const code = input ? normalizeStockCode(input) : undefined
    if (input && !code) {
      setFilterError('请输入有效证券代码，如 600000 或 sh.600000。')
      return
    }
    if (draft.date_from && draft.date_to && draft.date_from > draft.date_to) {
      setFilterError('开始日期不能晚于结束日期。')
      return
    }
    setFilterError('')
    setExportError('')
    onFilter({ ...draft, stock_code: code ?? undefined })
  }

  const download = async () => {
    setExportError('')
    setExporting(true)
    try {
      const csv = await fetchTradeExport(kind, filters)
      const url = URL.createObjectURL(
        new Blob([csv], { type: 'text/csv;charset=utf-8' }),
      )
      const link = document.createElement('a')
      link.href = url
      link.download = `paper-${kind}.csv`
      link.click()
      setTimeout(() => URL.revokeObjectURL(url), 1000)
    } catch (error) {
      setExportError(getApiErrorMessage(error))
    } finally {
      setExporting(false)
    }
  }

  return (
    <div>
      <form className="paper-record-tools" onSubmit={apply}>
        {!focused && (
          <>
            <label>
              证券代码
              <Input
                value={draft.stock_code ?? ''}
                placeholder="如 600000"
                onChange={(event) =>
                  setDraft({ ...draft, stock_code: event.target.value })
                }
              />
            </label>
            <label>
              开始日期
              <Input
                type="date"
                value={draft.date_from ?? ''}
                onChange={(event) =>
                  setDraft({ ...draft, date_from: event.target.value || undefined })
                }
              />
            </label>
            <label>
              结束日期
              <Input
                type="date"
                value={draft.date_to ?? ''}
                onChange={(event) =>
                  setDraft({ ...draft, date_to: event.target.value || undefined })
                }
              />
            </label>
            {kind === 'orders' && (
              <label>
                委托状态
                <Select
                  aria-label="委托状态"
                  allowClear
                  placeholder="全部状态"
                  options={Object.entries(ORDER_STATUS_LABELS).map(
                    ([value, label]) => ({ value, label }),
                  )}
                  value={draft.status}
                  onChange={(status) => setDraft({ ...draft, status })}
                />
              </label>
            )}
            <Button htmlType="submit">筛选</Button>
            <Button
              onClick={() => {
                setDraft({})
                setFilterError('')
                setExportError('')
                onFilter({})
              }}
            >
              重置筛选
            </Button>
          </>
        )}
        <Button
          className="paper-export"
          loading={exporting}
          onClick={() => void download()}
        >
          导出 CSV
        </Button>
      </form>
      {filterError || exportError ? (
        <Alert type="error" message={filterError || exportError} />
      ) : null}
    </div>
  )
}
