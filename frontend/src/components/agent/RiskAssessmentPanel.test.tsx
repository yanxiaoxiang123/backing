import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import type { ReactNode } from 'react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { RiskAssessmentPanel } from './RiskAssessmentPanel'
import { ApprovalCard } from './ApprovalCard'
import {
  assessIntradayRunRisk,
  assessRunRisk,
  proposeRiskOrder,
} from '../../services/agentRuns'
import { paperApi, invalidatePaperState } from '../../services/paper'
import type { ApprovalRequest } from '../../types/agent'

vi.mock('../../services/agentRuns', () => ({
  assessRunRisk: vi.fn(),
  assessIntradayRunRisk: vi.fn(),
  proposeRiskOrder: vi.fn(),
}))

vi.mock('../../services/paper', () => ({
  paperApi: {
    getRiskSettings: vi.fn(),
  },
  invalidatePaperState: vi.fn().mockResolvedValue(undefined),
}))

const mockGetRiskSettings = vi.mocked(paperApi.getRiskSettings)
const mockIntradayRisk = vi.mocked(assessIntradayRunRisk)
const mockPropose = vi.mocked(proposeRiskOrder)

function renderAgent(ui: ReactNode) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity } },
  })
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>{ui}</MemoryRouter>
    </QueryClientProvider>,
  )
}

beforeEach(() => {
  vi.mocked(assessRunRisk).mockReset()
  mockIntradayRisk.mockReset()
  mockPropose.mockReset()
  mockGetRiskSettings.mockReset().mockResolvedValue({ version: 4, stops: {} })
})

describe('RiskAssessmentPanel', () => {
  it('requires explicit target and rationale before requesting an assessment', async () => {
    renderAgent(<RiskAssessmentPanel runId="run-1" stockCode="sh.600000" />)
    await userEvent
      .setup()
      .click(screen.getByRole('button', { name: /计算风险与建议数量/ }))
    expect(await screen.findByText('请输入目标仓位')).toBeInTheDocument()
    expect(assessRunRisk).not.toHaveBeenCalled()
  })

  it('submits user intent and displays the calculated quantity and evidence outcome', async () => {
    vi.mocked(proposeRiskOrder).mockResolvedValue({
      order_id: 'paper-1',
      approval_id: 2,
      status: 'pending_approval',
    })
    vi.mocked(assessRunRisk).mockResolvedValue({
      account_id: 'default',
      equity: 100000,
      projected_cash: 89994,
      estimated_fees: 6,
      evidence_sha256: 'proof',
      artifact_id: 1,
      as_of: '2026-10-30T08:00:00',
      proposal: {
        rejected: false,
        constraints: [{ rule: 'cash_buffer', passed: true, detail: '保留现金缓冲' }],
      },
      orders: [
        {
          stock_code: 'sh.600000',
          side: 'buy',
          quantity: 1000,
          reference_price: 10,
          estimated_fees: 6,
          sizing_reasons: ['账户可用现金', '单票止损预算'],
        },
      ],
    })
    renderAgent(<RiskAssessmentPanel runId="run-1" stockCode="sh.600000" />)
    const user = userEvent.setup()
    await user.type(screen.getByRole('spinbutton', { name: '目标仓位（%）' }), '10')
    await user.type(screen.getByRole('spinbutton', { name: '止损距离（%）' }), '5')
    await user.type(
      screen.getByRole('textbox', { name: '调整理由' }),
      '明确研究后的目标',
    )
    await user.click(screen.getByRole('button', { name: /计算风险与建议数量/ }))
    await waitFor(() =>
      expect(assessRunRisk).toHaveBeenCalledWith('run-1', {
        targets: [
          {
            stock_code: 'sh.600000',
            target_weight: 0.1,
            stop_loss_pct: 0.05,
            reason: '明确研究后的目标',
          },
        ],
      }),
    )
    expect(await screen.findByText('1000')).toBeInTheDocument()
    expect(screen.getByText('保留现金缓冲')).toBeInTheDocument()
    expect(screen.getByText('账户可用现金、单票止损预算')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '提议开盘委托' }))
    expect(proposeRiskOrder).toHaveBeenCalledWith('run-1', {
      stock_code: 'sh.600000',
      side: 'buy',
      quantity: 1000,
      risk_artifact_id: 1,
    })
    expect(await screen.findByRole('button', { name: '已提议，待审批' })).toBeDisabled()
    // A successful proposal must refresh the paper order/approval read models
    // so the new order and approval card are visible immediately.
    expect(invalidatePaperState).toHaveBeenCalled()
    await user.clear(screen.getByRole('spinbutton', { name: '目标仓位（%）' }))
    expect(screen.queryByText('1000')).not.toBeInTheDocument()
  })

  it('test_intraday_agent_proposal_requires_limit_saved_risk_and_human_approval', async () => {
    mockGetRiskSettings.mockResolvedValue({
      version: 4,
      stops: { 'sh.600000': '0.0500' },
    })
    mockIntradayRisk.mockResolvedValue({
      risk_artifact_id: 7,
      engine_version: 'intraday-risk-v1',
      account_revision: 12,
      risk_settings_version: 4,
      rejected: false,
      rejection_reasons: [],
      orders: [
        {
          stock_code: 'sh.600000',
          side: 'buy',
          quantity: 1000,
          limit_price: '10.5000',
          execution_mode: 'intraday_snapshot',
        },
      ],
      created_at: '2026-11-17T02:00:00+00:00',
    })
    mockPropose.mockResolvedValue({
      order_id: 'paper-9',
      approval_id: 11,
      status: 'pending_approval',
    })

    const approval: ApprovalRequest = {
      id: 11,
      action: 'paper.order',
      summary: 'buy 1000 股 sh.600000 限价 10.5000',
      direction: 'buy',
      target_position_pct: null,
      risk_summary:
        '盘中快照限价单：批准时重新校验行情与风险，通过后才授权、冻结并报单',
      expires_at: '2026-11-17T07:00:00+00:00',
      status: 'pending',
      order_id: 'paper-9',
      execution_mode: 'intraday_snapshot',
      source: 'agent',
      risk_settings_version: 4,
      valid_until: '2026-11-17T07:00:00+00:00',
      order_status: 'pending_approval',
    }
    const onDecide = vi.fn().mockResolvedValue({
      approval_id: 11,
      status: 'approved',
      order_id: 'paper-9',
    })

    renderAgent(
      <>
        <RiskAssessmentPanel
          runId="run-1"
          stockCode="sh.600000"
          executionMode="intraday_snapshot"
        />
        <ApprovalCard approval={approval} onDecide={onDecide} />
      </>,
    )
    const user = userEvent.setup()

    expect(await screen.findByText(/风险模式：盘中快照/)).toBeInTheDocument()
    expect(await screen.findByText(/已保存止损距离：5\.00%/)).toBeInTheDocument()
    expect(screen.getByText(/风险设置版本 v4/)).toBeInTheDocument()

    await user.type(screen.getByRole('spinbutton', { name: '目标仓位（%）' }), '10')
    await user.type(screen.getByRole('textbox', { name: '调整理由' }), '盘中目标仓位')
    await user.click(screen.getByRole('button', { name: /计算风险与建议数量/ }))
    expect(await screen.findByText('盘中委托必须填写限价。')).toBeInTheDocument()
    expect(mockIntradayRisk).not.toHaveBeenCalled()

    await user.type(screen.getByRole('spinbutton', { name: '限价（元）' }), '10.5')
    await user.click(screen.getByRole('button', { name: /计算风险与建议数量/ }))

    await waitFor(() =>
      expect(mockIntradayRisk).toHaveBeenCalledWith('run-1', {
        execution_mode: 'intraday_snapshot',
        targets: [
          {
            stock_code: 'sh.600000',
            target_weight: '0.1',
            stop_loss_pct: '0.0500',
            reason: '盘中目标仓位',
          },
        ],
        limit_prices: { 'sh.600000': '10.5' },
        risk_settings_version: 4,
      }),
    )
    expect(assessRunRisk).not.toHaveBeenCalled()

    expect((await screen.findAllByText('10.50')).length).toBeGreaterThanOrEqual(1)
    expect(screen.getAllByText('1000').length).toBeGreaterThanOrEqual(1)
    expect(
      screen.getAllByText(/批准时按服务端费用版本重新计算/).length,
    ).toBeGreaterThanOrEqual(1)
    expect(screen.getAllByText(/盘中快照限价单/).length).toBeGreaterThanOrEqual(1)
    expect(screen.getAllByText(/当日有效/).length).toBeGreaterThanOrEqual(1)
    expect(screen.getAllByText(/须由人工批准/).length).toBeGreaterThanOrEqual(1)

    await user.click(screen.getByRole('button', { name: '提议盘中委托' }))
    expect(mockPropose).toHaveBeenCalledWith(
      'run-1',
      {
        stock_code: 'sh.600000',
        side: 'buy',
        quantity: 1000,
        risk_artifact_id: 7,
      },
      {
        execution_mode: 'intraday_snapshot',
        limit_price: '10.5000',
        idempotency_key: expect.any(String),
        trigger_note: '盘中快照限价单，待人工批准',
      },
    )
    expect(await screen.findByRole('button', { name: '已提议，待审批' })).toBeDisabled()
    expect(onDecide).not.toHaveBeenCalled()

    expect(screen.getByText('Agent 提议')).toBeInTheDocument()
    expect(screen.getAllByText('盘中快照限价单').length).toBeGreaterThanOrEqual(1)
    expect(screen.getByText(/v4（提议绑定/)).toBeInTheDocument()
    // The intraday deadline appears once, in Beijing time only.
    expect(screen.queryByText('2026-11-17T07:00:00+00:00')).not.toBeInTheDocument()
    const deadlines = screen.getAllByText(/北京时间/)
    expect(deadlines).toHaveLength(1)
    expect(deadlines[0]).toHaveTextContent('15:00')

    await user.click(screen.getByRole('button', { name: /批准（仅模拟盘）/ }))
    expect(onDecide).toHaveBeenCalledWith(
      expect.objectContaining({ id: 11 }),
      'approved',
    )
  })

  it('test_intraday_buy_without_saved_stop_blocks_assessment', async () => {
    mockGetRiskSettings.mockResolvedValue({ version: 4, stops: {} })
    renderAgent(
      <RiskAssessmentPanel
        runId="run-1"
        stockCode="sh.600000"
        executionMode="intraday_snapshot"
      />,
    )
    const user = userEvent.setup()

    expect(await screen.findByText(/尚未保存该证券的止损距离/)).toBeInTheDocument()
    expect(
      screen.getByRole('link', { name: /前往模拟盘补充风险设置/ }),
    ).toHaveAttribute('href', '/paper?stock_code=sh.600000')

    await user.type(screen.getByRole('spinbutton', { name: '目标仓位（%）' }), '10')
    await user.type(screen.getByRole('spinbutton', { name: '限价（元）' }), '10.5')
    await user.type(
      screen.getByRole('textbox', { name: '调整理由' }),
      '补齐设置前不下单',
    )
    await user.click(screen.getByRole('button', { name: /计算风险与建议数量/ }))

    expect(
      await screen.findByText(/请先在模拟盘保存该证券的止损距离/),
    ).toBeInTheDocument()
    expect(mockIntradayRisk).not.toHaveBeenCalled()
  })
})

describe('RiskAssessmentPanel account-mode contract', () => {
  it('test_summary_failure_is_actionable_instead_of_permanent_loading', async () => {
    const retry = vi.fn()
    renderAgent(
      <RiskAssessmentPanel
        runId="run-1"
        stockCode="sh.600000"
        executionMode={null}
        modeError="模拟盘摘要 503"
        onRetryMode={retry}
      />,
    )

    expect(await screen.findByText('无法确认账户执行模式')).toBeInTheDocument()
    expect(screen.getByText(/模拟盘摘要 503/)).toBeInTheDocument()
    expect(screen.queryByText(/正在读取账户执行模式/)).not.toBeInTheDocument()
    await userEvent.setup().click(screen.getByRole('button', { name: '重试账户模式' }))
    expect(retry).toHaveBeenCalledTimes(1)
  })

  it('test_no_run_does_not_claim_mode_loading', () => {
    renderAgent(<RiskAssessmentPanel runId={null} executionMode={null} />)
    expect(screen.queryByText(/正在读取账户执行模式/)).not.toBeInTheDocument()
    expect(screen.queryByText('无法确认账户执行模式')).not.toBeInTheDocument()
  })
})
