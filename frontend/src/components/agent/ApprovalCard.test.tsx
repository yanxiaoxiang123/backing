import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import type { ReactElement } from 'react'
import { describe, expect, it, vi } from 'vitest'
import { ApprovalCard } from './ApprovalCard'
import type { ApprovalRequest } from '../../types/agent'

const dailyApproval: ApprovalRequest = {
  id: 3,
  action: 'paper.order',
  summary: 'buy 1000 股 sh.600000',
  direction: 'buy',
  target_position_pct: 0.1,
  risk_summary:
    '风险复核通过；获批后在下一交易日日线核验完成时，以开盘价模拟记账，成交前再次复核',
  expires_at: null,
  status: 'pending',
}

const intradayApproval: ApprovalRequest = {
  id: 11,
  action: 'paper.order',
  summary: 'buy 1000 股 sh.600000 限价 10.5000',
  direction: 'buy',
  target_position_pct: null,
  risk_summary: '盘中快照限价单：批准时重新校验行情与风险，通过后才授权、冻结并报单',
  expires_at: '2026-11-17T07:00:00+00:00',
  status: 'pending',
  order_id: 'paper-9',
  execution_mode: 'intraday_snapshot',
  source: 'agent',
  risk_settings_version: 4,
  valid_until: '2026-11-17T07:00:00+00:00',
  order_status: 'pending_approval',
}

function renderCard(ui: ReactElement) {
  return render(<MemoryRouter>{ui}</MemoryRouter>)
}

describe('ApprovalCard', () => {
  it('test_daily_approval_copy_and_payload_unchanged', async () => {
    const user = userEvent.setup()
    const onDecide = vi.fn().mockResolvedValue({
      approval_id: 3,
      status: 'approved',
      order_id: 'daily-1',
      target_trade_date: '2026-11-18',
    })
    renderCard(<ApprovalCard approval={dailyApproval} onDecide={onDecide} />)

    expect(
      screen.getByText(
        '风险复核通过；获批后在下一交易日日线核验完成时，以开盘价模拟记账，成交前再次复核',
      ),
    ).toBeInTheDocument()
    expect(screen.queryByText(/盘中快照限价单/)).not.toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: /批准（仅模拟盘）/ }))

    // The daily payload keeps the original approval object and decision; no
    // intraday fields are injected by the card.
    expect(onDecide).toHaveBeenCalledWith(dailyApproval, 'approved')
    expect(await screen.findByText(/已批准/)).toBeInTheDocument()
  })

  it('test_approval_only_reports_success_after_real_mutation', async () => {
    const user = userEvent.setup()
    const onDecide = vi
      .fn()
      .mockRejectedValueOnce(new Error('行情已过期，订单保持待审批'))
      .mockResolvedValueOnce({
        approval_id: 11,
        status: 'approved',
        order_id: 'paper-9',
      })
    renderCard(<ApprovalCard approval={intradayApproval} onDecide={onDecide} />)

    await user.click(screen.getByRole('button', { name: /批准（仅模拟盘）/ }))

    expect(await screen.findByText('行情已过期，订单保持待审批')).toBeInTheDocument()
    expect(screen.queryByText(/已批准/)).not.toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: /批准（仅模拟盘）/ }))

    expect(await screen.findByText(/已批准/)).toBeInTheDocument()
    const link = screen.getByRole('link', { name: /查看订单 paper-9/ })
    expect(link).toHaveAttribute('href', '/paper?order_id=paper-9')
  })

  it('test_intraday_deadline_is_formatted_in_shanghai_time', () => {
    const utcApproval = { ...intradayApproval, valid_until: '2026-11-18T07:00:00Z' }
    const first = renderCard(<ApprovalCard approval={utcApproval} />)

    const shanghai = screen.getByText(/北京时间/)
    expect(shanghai).toHaveTextContent('15:00')
    expect(shanghai).toHaveTextContent('以服务端 valid_until 为准')
    expect(screen.queryByText(/07:00/)).not.toBeInTheDocument()
    first.unmount()

    // A naive server timestamp (no timezone suffix) is UTC, not local time.
    const naiveApproval = { ...utcApproval, valid_until: '2026-11-18T07:00:00' }
    renderCard(<ApprovalCard approval={naiveApproval} />)
    expect(screen.getByText(/北京时间/)).toHaveTextContent('15:00')
    expect(screen.queryByText(/07:00/)).not.toBeInTheDocument()
  })

  it('test_intraday_card_uses_structured_order_fields', async () => {
    renderCard(<ApprovalCard approval={intradayApproval} />)

    expect(screen.getByText('Agent 提议')).toBeInTheDocument()
    expect(screen.getAllByText('盘中快照限价单').length).toBeGreaterThanOrEqual(1)
    // Proposal-bound settings version comes from the approval itself; no
    // account-level version is inferred.
    expect(screen.getByText(/v4（提议绑定/)).toBeInTheDocument()
    expect(screen.getAllByText('待审批').length).toBeGreaterThanOrEqual(1)
    expect(screen.getByRole('link', { name: 'paper-9' })).toHaveAttribute(
      'href',
      '/paper?order_id=paper-9',
    )
    // One deadline only, in Beijing time; the raw UTC value is not repeated.
    expect(screen.queryByText('2026-11-17T07:00:00+00:00')).not.toBeInTheDocument()
    expect(screen.queryByText('有效期')).not.toBeInTheDocument()
    const deadlines = screen.getAllByText(/北京时间/)
    expect(deadlines).toHaveLength(1)
    expect(deadlines[0]).toHaveTextContent('15:00')
    expect(deadlines[0]).toHaveTextContent('以服务端 valid_until 为准')
  })

  it('test_approval_shows_its_own_bound_settings_version', () => {
    renderCard(
      <ApprovalCard approval={{ ...intradayApproval, risk_settings_version: 3 }} />,
    )
    expect(screen.getByText(/v3（提议绑定/)).toBeInTheDocument()
    expect(screen.queryByText(/v4（提议绑定/)).not.toBeInTheDocument()
  })

  it('test_missing_order_is_reported_without_summary_parsing', () => {
    // The backend sends `execution_mode: null` together with `order_id: null`
    // when the order row is gone; the notice must not depend on the mode.
    renderCard(
      <ApprovalCard
        approval={{
          ...intradayApproval,
          order_id: null,
          execution_mode: null,
          source: null,
          risk_settings_version: null,
          valid_until: null,
          order_status: null,
        }}
      />,
    )

    expect(screen.getByText(/关联订单不存在\/已清理/)).toBeInTheDocument()
    expect(screen.queryByRole('link', { name: 'paper-9' })).not.toBeInTheDocument()
    // The card never reconstructs quantity/price from the free-text summary.
    expect(screen.queryByText(/v\d+（提议绑定/)).not.toBeInTheDocument()
  })

  it('test_approved_approval_card_uses_localized_status', () => {
    renderCard(
      <ApprovalCard
        approval={{
          ...intradayApproval,
          status: 'approved',
          order_status: 'approved',
        }}
      />,
    )

    expect(screen.getAllByText('已批准').length).toBeGreaterThanOrEqual(1)
    // Raw backend statuses never leak into the card.
    expect(screen.queryByText('approved')).not.toBeInTheDocument()
  })

  it('test_decision_buttons_disable_immediately_after_success', async () => {
    const user = userEvent.setup()
    const onDecide = vi.fn().mockResolvedValue({
      approval_id: 11,
      status: 'approved',
      order_id: 'paper-9',
    })
    renderCard(<ApprovalCard approval={intradayApproval} onDecide={onDecide} />)

    await user.click(screen.getByRole('button', { name: /批准（仅模拟盘）/ }))

    expect(await screen.findByText(/已批准/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /批准（仅模拟盘）/ })).toBeDisabled()
    expect(screen.getByRole('button', { name: '拒绝' })).toBeDisabled()
  })

  it('test_decision_conflict_is_localized', async () => {
    const user = userEvent.setup()
    const conflict = Object.assign(new Error('approval_already_used'), {
      response: {
        status: 409,
        data: {
          error: { code: 'approval_already_used', message: 'approval_already_used' },
        },
      },
    })
    renderCard(
      <ApprovalCard
        approval={intradayApproval}
        onDecide={vi.fn().mockRejectedValue(conflict)}
      />,
    )

    await user.click(screen.getByRole('button', { name: /批准（仅模拟盘）/ }))

    expect(await screen.findByText(/该审批已被处理或失效/)).toBeInTheDocument()
    expect(screen.queryByText('approval_already_used')).not.toBeInTheDocument()
  })
})
