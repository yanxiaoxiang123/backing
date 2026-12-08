import { Alert, Button, Descriptions, Drawer, Skeleton } from 'antd'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { decideApproval, listApprovals } from '../../services/agentRuns'
import { agentKeys } from '../../services/queryKeys'
import { describePaperError } from '../../services/paperErrors'
import type { OrderView } from '../../types/paper'
import { ApprovalCard } from '../agent/ApprovalCard'
import { formatPaperMoney } from './formatMoney'

export function PaperApprovalDrawer({
  order,
  onClose,
  onDecided,
}: {
  order: OrderView
  onClose: () => void
  onDecided: () => void
}) {
  const client = useQueryClient()
  const runId = order.run_id ?? ''
  const query = useQuery({
    queryKey: agentKeys.approvals(runId),
    queryFn: () => listApprovals(runId),
    enabled: Boolean(runId),
  })
  const approval = query.data?.find(
    (item) =>
      String(item.id) === String(order.approval_id) && item.order_id === order.order_id,
  )

  return (
    <Drawer open title="审批模拟委托" width="min(520px, 100vw)" onClose={onClose}>
      <Descriptions size="small" column={1}>
        <Descriptions.Item label="证券及方向">
          {order.stock_code} · {order.side === 'buy' ? '买入' : '卖出'}
        </Descriptions.Item>
        <Descriptions.Item label="数量">{order.quantity} 股</Descriptions.Item>
        <Descriptions.Item label="限价（元）">
          {formatPaperMoney(order.limit_price)}
        </Descriptions.Item>
        {order.trigger_note && (
          <Descriptions.Item label="提议理由">{order.trigger_note}</Descriptions.Item>
        )}
      </Descriptions>
      {query.isFetching && !query.data ? (
        <Skeleton aria-label="正在读取审批" />
      ) : query.isError ? (
        <Alert
          type="error"
          message="审批读取失败"
          description={describePaperError(query.error)}
          action={<Button onClick={() => void query.refetch()}>重试</Button>}
        />
      ) : approval ? (
        <ApprovalCard
          approval={approval}
          onDecide={async (current, decision) => {
            const result = await decideApproval(runId, current.id, decision, client)
            onDecided()
            return result
          }}
        />
      ) : (
        <Alert type="warning" message="未找到与这笔委托匹配的审批，未进行任何操作。" />
      )}
    </Drawer>
  )
}
