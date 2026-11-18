import { useState } from 'react'
import { Link } from 'react-router-dom'
import { Alert, Button, Card, Descriptions, Tag } from 'antd'
import { describePaperError } from '../../services/paperErrors'
import type { ApprovalDecisionResult, ApprovalRequest } from '../../types/agent'

interface ApprovalCardProps {
  approval: ApprovalRequest
  onDecide?: (
    approval: ApprovalRequest,
    decision: 'approved' | 'rejected',
  ) =>
    Promise<ApprovalDecisionResult | null | void> | ApprovalDecisionResult | null | void
}

const ORDER_STATUS_LABELS: Record<string, string> = {
  pending: '待审批',
  pending_approval: '待审批',
  approved: '已批准',
  open: '挂单中',
  filled: '已成交',
  partially_filled: '部分成交',
  cancelled: '已撤单',
  expired: '已过期',
  rejected: '已拒绝',
}

function orderStatusText(status: string | null | undefined): string {
  if (!status) return '—'
  return ORDER_STATUS_LABELS[status] ?? status
}

/**
 * Order deadlines are displayed in Beijing time.  A timestamp without an
 * explicit offset is the project's naive-UTC convention, so it is interpreted
 * as UTC rather than as the browser's local time.
 */
export function formatShanghaiTime(value: string | null | undefined): string {
  if (!value) return '—'
  const text = value.trim().replace(' ', 'T')
  const zoned = /(?:Z|[+-]\d{2}:?\d{2})$/i.test(text) ? text : `${text}Z`
  const parsed = Date.parse(zoned)
  if (!Number.isFinite(parsed)) return value
  return new Intl.DateTimeFormat('zh-CN', {
    timeZone: 'Asia/Shanghai',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  }).format(new Date(parsed))
}

function sourceText(source: ApprovalRequest['source']): string {
  return source === 'manual' ? '手动委托' : 'Agent 提议'
}

/**
 * Human approval card.
 *
 * Everything shown here comes from the structured approval payload; the
 * free-text `summary` is never parsed into quantity/price.  Success is only
 * reported after the caller's real mutation resolves — a failure keeps the
 * order pending and surfaces the server reason.
 */
export function ApprovalCard({ approval, onDecide }: ApprovalCardProps) {
  const pending = approval.status === 'pending'
  const isIntraday = approval.execution_mode === 'intraday_snapshot'

  const [busy, setBusy] = useState<'approved' | 'rejected' | null>(null)
  const [decisionError, setDecisionError] = useState('')
  const [decisionResult, setDecisionResult] = useState<ApprovalDecisionResult | null>(
    null,
  )

  const decide = async (decision: 'approved' | 'rejected') => {
    if (busy || decisionResult) return
    setBusy(decision)
    setDecisionError('')
    try {
      if (!onDecide) throw new Error('缺少审批处理函数，无法提交审批')
      const result = await onDecide(approval, decision)
      setDecisionResult(result ?? {})
    } catch (caught) {
      // The order stays pending; the user retries after the server reason is fixed.
      setDecisionError(describePaperError(caught))
    } finally {
      setBusy(null)
    }
  }

  const decided = decisionResult != null

  return (
    <Card
      size="small"
      title={
        <span>
          <Tag
            color={
              pending ? 'orange' : approval.status === 'approved' ? 'green' : 'red'
            }
          >
            {orderStatusText(approval.status)}
          </Tag>
          {approval.action}
        </span>
      }
      className="agent-approval-card"
    >
      <Descriptions size="small" column={1}>
        <Descriptions.Item label="摘要">{approval.summary}</Descriptions.Item>
        <Descriptions.Item label="方向">{approval.direction ?? '—'}</Descriptions.Item>
        <Descriptions.Item label="目标仓位">
          {approval.target_position_pct != null
            ? `${(approval.target_position_pct * 100).toFixed(1)}%`
            : '—'}
        </Descriptions.Item>
        <Descriptions.Item label="风险摘要">
          {approval.risk_summary ?? '—'}
        </Descriptions.Item>
        {/* The backend clears `execution_mode` together with `order_id`, so the
            missing-order notice cannot depend on the mode. */}
        {isIntraday || approval.order_id == null ? (
          <Descriptions.Item label="订单">
            {approval.order_id ? (
              <Link to={`/paper?order_id=${encodeURIComponent(approval.order_id)}`}>
                {approval.order_id}
              </Link>
            ) : (
              <span>关联订单不存在/已清理</span>
            )}
          </Descriptions.Item>
        ) : null}
        {isIntraday ? (
          <>
            <Descriptions.Item label="订单来源">
              {sourceText(approval.source)}
            </Descriptions.Item>
            <Descriptions.Item label="执行模式">盘中快照限价单</Descriptions.Item>
            <Descriptions.Item label="订单状态">
              {orderStatusText(approval.order_status)}
            </Descriptions.Item>
            {approval.risk_settings_version != null ? (
              <Descriptions.Item label="风险设置版本">
                {`v${approval.risk_settings_version}（提议绑定版本）`}
              </Descriptions.Item>
            ) : null}
            <Descriptions.Item label="当日有效期">
              {approval.valid_until
                ? `北京时间 ${formatShanghaiTime(approval.valid_until)}；以服务端 valid_until 为准`
                : '以服务端 valid_until 为准；当日有效'}
            </Descriptions.Item>
          </>
        ) : (
          <Descriptions.Item label="有效期">
            {approval.expires_at ?? '—'}
          </Descriptions.Item>
        )}
      </Descriptions>

      {pending && (
        <div className="agent-approval-actions">
          <Button
            type="primary"
            danger
            aria-label="拒绝"
            autoInsertSpace={false}
            loading={busy === 'rejected'}
            disabled={busy !== null || decided}
            onClick={() => void decide('rejected')}
          >
            拒绝
          </Button>
          <Button
            type="primary"
            loading={busy === 'approved'}
            disabled={busy !== null || decided}
            onClick={() => void decide('approved')}
          >
            批准（仅模拟盘）
          </Button>
        </div>
      )}

      {decisionError ? (
        <Alert
          type="error"
          showIcon
          message={decisionError}
          description="审批未确认，订单仍保持待审批；请根据上方原因处理后再试。"
          style={{ marginTop: 12 }}
        />
      ) : null}

      {decided ? (
        <Alert
          type="success"
          showIcon
          message={decisionResult?.status === 'rejected' ? '已拒绝' : '已批准'}
          description={
            <>
              审批结果已由服务端确认并刷新模拟盘。
              {decisionResult?.order_id ? (
                <>
                  {' '}
                  <Link
                    to={`/paper?order_id=${encodeURIComponent(decisionResult.order_id)}`}
                  >
                    查看订单 {decisionResult.order_id}
                  </Link>
                </>
              ) : null}
            </>
          }
          style={{ marginTop: 12 }}
        />
      ) : null}

      {!pending && (
        <Tag color={approval.status === 'approved' ? 'green' : 'red'}>
          {orderStatusText(approval.status)}
        </Tag>
      )}
    </Card>
  )
}
