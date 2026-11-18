import { beforeEach, describe, expect, it, vi } from 'vitest'
import { act, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

const mockPaper = vi.hoisted(() => ({
  getSummary: vi.fn(),
  getOrders: vi.fn(),
  getRiskSettings: vi.fn(),
}))

vi.mock('../../services/paper', () => ({
  paperApi: mockPaper,
  invalidatePaperState: vi.fn().mockResolvedValue(undefined),
}))

const mockRun = vi.hoisted(() => ({
  run: null as Record<string, unknown> | null,
  events: [] as unknown[],
  streamState: 'idle',
  artifacts: [] as unknown[],
  approvals: [] as Array<Record<string, unknown>>,
  researchClaims: [] as unknown[],
  backtestData: null as Record<string, unknown> | null,
  riskData: null as Record<string, unknown> | null,
  error: null as string | null,
  start: vi.fn(),
  attach: vi.fn(),
  detach: vi.fn(),
  cancel: vi.fn(),
  resume: vi.fn(),
  decide: vi.fn(),
}))

const mockChat = vi.hoisted(() => ({
  threads: [] as Array<Record<string, unknown>>,
  currentThread: null as Record<string, unknown> | null,
  messages: [] as Array<Record<string, unknown>>,
  stockCode: null as string | null,
  streamState: 'idle',
  running: false,
  error: null as string | null,
  selectThread: vi.fn(),
  newThread: vi.fn(),
  send: vi.fn(),
  stop: vi.fn(),
  archive: vi.fn(),
}))

vi.mock('../../hooks/useAgentRun', () => ({
  useAgentRun: () => ({
    run: mockRun.run,
    events: mockRun.events,
    streamState: mockRun.streamState,
    artifacts: mockRun.artifacts,
    approvals: mockRun.approvals,
    researchClaims: mockRun.researchClaims,
    backtestData: mockRun.backtestData,
    riskData: mockRun.riskData,
    error: mockRun.error,
    start: mockRun.start,
    attach: mockRun.attach,
    detach: mockRun.detach,
    cancel: mockRun.cancel,
    resume: mockRun.resume,
    decide: mockRun.decide,
  }),
}))

vi.mock('../../hooks/useAgentChat', () => ({
  useAgentChat: () => ({
    threads: mockChat.threads,
    currentThread: mockChat.currentThread,
    messages: mockChat.messages,
    stockCode: mockChat.stockCode,
    streamState: mockChat.streamState,
    running: mockChat.running,
    error: mockChat.error,
    selectThread: mockChat.selectThread,
    newThread: mockChat.newThread,
    send: mockChat.send,
    stop: mockChat.stop,
    archive: mockChat.archive,
  }),
}))

vi.mock('../../services/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../services/api')>()
  return { ...actual, getStockKline: vi.fn().mockResolvedValue([]) }
})

import AgentWorkspace from '../AgentWorkspace'
import { getStockKline } from '../../services/api'

vi.mock('../../components/charts/LazyECharts', () => ({
  LazyECharts: ({ option }: { option: { xAxis: Array<{ data: string[] }> } }) => (
    <div data-testid="workspace-candles">{option.xAxis[0].data.join(',')}</div>
  ),
}))

function workspaceNode(path = '/workspace') {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity } },
  })
  return (
    <QueryClientProvider client={client}>
      <MemoryRouter
        initialEntries={[path]}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <AgentWorkspace />
      </MemoryRouter>
    </QueryClientProvider>
  )
}

function renderWorkspace(path = '/workspace') {
  return render(workspaceNode(path))
}

beforeEach(() => {
  localStorage.clear()
  sessionStorage.clear()
  mockRun.run = null
  mockRun.events = []
  mockRun.researchClaims = []
  mockRun.backtestData = null
  mockRun.riskData = null
  mockRun.error = null
  mockRun.approvals = []
  mockRun.start.mockClear()
  mockRun.attach.mockClear()
  mockRun.detach.mockClear()
  vi.mocked(getStockKline).mockReset().mockResolvedValue([])
  mockRun.decide.mockClear()
  mockChat.threads = []
  mockChat.currentThread = null
  mockChat.messages = []
  mockChat.stockCode = null
  mockChat.running = false
  mockChat.error = null
  mockChat.selectThread.mockClear()
  mockChat.newThread.mockClear()
  mockChat.send.mockReset().mockResolvedValue({ accepted: true, threadId: null })
  mockChat.stop.mockClear()
  mockChat.archive.mockClear()
  mockPaper.getSummary.mockReset().mockResolvedValue({
    account_id: 'default',
    execution_mode: 'daily_open',
    paused: false,
    blockers: [],
    settings_version: 4,
    cash: '1000000.0000',
    available_cash: '1000000.0000',
    reserved_cash: '0.0000',
    initial_cash: '1000000.0000',
    receivable: '0.0000',
    cumulative_fees: '0.0000',
    dividend_income: '0.0000',
    positions: [],
    complete: true,
    benchmark_available: true,
    engine: {},
  })
  mockPaper.getOrders.mockReset().mockResolvedValue({
    orders: [
      {
        order_id: 'paper-9',
        source: 'agent',
        execution_mode: 'intraday_snapshot',
        status: 'pending_approval',
        stock_code: 'sh.600000',
        side: 'buy',
        quantity: 1000,
        limit_price: '10.5000',
        valid_until: '2026-11-17T07:00:00+00:00',
        approval_id: 11,
        run_id: 'run-1',
      },
    ],
    next_cursor: null,
  })
  mockPaper.getRiskSettings
    .mockReset()
    .mockResolvedValue({ version: 4, stops: { 'sh.600000': '0.0500' } })
})

describe('AgentWorkspace', () => {
  it('渲染三栏布局：会话列表 / 聊天 / 研究区', () => {
    renderWorkspace()
    expect(
      screen.getByRole('heading', { level: 1, name: 'Agent 工作台' }),
    ).toBeInTheDocument()
    expect(screen.getByRole('complementary', { name: /会话列表/ })).toBeInTheDocument()
    expect(screen.getByLabelText('聊天输入')).toBeInTheDocument()
    expect(screen.getByRole('region', { name: /股票研究区/ })).toBeInTheDocument()
    expect(screen.getByText('等待研究标的').closest('[role="status"]')).not.toBeNull()
  })

  it('桌面侧栏可以折叠并恢复', async () => {
    const user = userEvent.setup()
    renderWorkspace()

    await user.click(screen.getByRole('button', { name: '收起会话列表' }))
    expect(screen.getByRole('button', { name: '展开会话列表' })).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: '收起研究区' }))
    expect(screen.getByRole('button', { name: '展开研究区' })).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: '展开会话列表' }))
    await user.click(screen.getByRole('button', { name: '展开研究区' }))
    expect(screen.getByRole('button', { name: '收起会话列表' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '收起研究区' })).toBeInTheDocument()
  })

  it('发送消息调用 chat.send', async () => {
    const user = userEvent.setup()
    renderWorkspace()
    await user.type(screen.getByLabelText('聊天输入'), '分析 sh.600000')
    await user.click(screen.getByRole('button', { name: /发送/ }))
    expect(mockChat.send).toHaveBeenCalledWith(
      '分析 sh.600000',
      undefined,
      expect.any(Function),
    )
  })

  it('研究示例填入草稿并聚焦，等待用户确认后才发送', async () => {
    const user = userEvent.setup()
    renderWorkspace()
    await user.click(screen.getByRole('button', { name: /验证一个策略/ }))
    const input = screen.getByLabelText('聊天输入')
    expect((input as HTMLTextAreaElement).value).toContain('5 日与 20 日均线交叉策略')
    expect(input).toHaveFocus()
    expect(mockChat.send).not.toHaveBeenCalled()
    await user.click(screen.getByRole('button', { name: '发送消息' }))
    expect(mockChat.send).toHaveBeenCalledWith(
      expect.stringContaining('交易成本'),
      undefined,
      expect.any(Function),
    )
    await user.click(screen.getByRole('button', { name: /验证一个策略/ }))
    expect((input as HTMLTextAreaElement).value).toContain('5 日与 20 日均线交叉策略')
  })

  it('研究区页签可切换且不跳页', async () => {
    const user = userEvent.setup()
    renderWorkspace()
    expect(screen.getByText('等待研究标的')).toBeInTheDocument()

    await user.click(screen.getByRole('tab', { name: /证据/ }))
    expect(screen.getByText('暂无证据条目')).toBeInTheDocument()

    await user.click(screen.getByRole('tab', { name: /回测/ }))
    expect(screen.getByText('尚无回测结果')).toBeInTheDocument()

    await user.click(screen.getByRole('tab', { name: /风险/ }))
    expect(screen.getByText('暂无待审批事项')).toBeInTheDocument()
  })

  it('run 完成后研究面板展示结构化数据（证据/回测/风险）', async () => {
    const user = userEvent.setup()
    mockRun.run = {
      run_id: 'run-1',
      objective: '生成策略并回测验证 sh.600000',
      status: 'completed',
      steps: [],
    }
    mockRun.researchClaims = [
      {
        claim: 'K线收盘上穿MA5',
        category: 'technical',
        direction: 'bullish',
        confidence: 0.6,
        evidence: [],
        hypothesis: false,
      },
    ]
    mockRun.backtestData = {
      strategy_name: 'ma_cross_demo',
      total_return: 0.0143,
      annual_return: 0.0143,
      max_drawdown_pct: -0.9955,
      sharpe_out_of_sample: 0,
      passed: false,
      reasons: ['收益非正或回撤过大'],
    }
    mockRun.riskData = {
      positions: [{ code: 'sh.600000', action: 'buy', weight: 0.1, confidence: 0.5 }],
      constraints: [{ rule: 'lot_size', passed: true, detail: '整手' }],
      rejected: false,
    }
    renderWorkspace()

    await user.click(screen.getByRole('tab', { name: /证据/ }))
    expect(screen.getByText('K线收盘上穿MA5')).toBeInTheDocument()

    await user.click(screen.getByRole('tab', { name: /回测/ }))
    expect(screen.getByText('回测审计拒绝')).toBeInTheDocument()
    expect(screen.getAllByText('收益非正或回撤过大').length).toBeGreaterThanOrEqual(1)

    await user.click(screen.getByRole('tab', { name: /风险/ }))
    expect(screen.getByText('sh.600000')).toBeInTheDocument()
    expect(screen.getByText('整手')).toBeInTheDocument()
  })

  it('研究 run 未包含回测时给出补充策略提示', async () => {
    const user = userEvent.setup()
    mockRun.run = {
      run_id: 'run-research-only',
      objective: '分析 sz.000001',
      status: 'completed',
      steps: [],
    }
    mockRun.backtestData = null
    renderWorkspace()

    await user.click(screen.getByRole('tab', { name: /回测/ }))
    expect(
      screen.getByText('本次研究未执行回测；请在对话中指定策略和回测目标'),
    ).toBeInTheDocument()
  })

  it('审批卡批准调用 decide（真实审批 API 由 hook 封装）', async () => {
    const user = userEvent.setup()
    mockRun.approvals = [
      {
        id: 1,
        action: 'paper.order',
        summary: '买入 100 股 sh.600000',
        direction: 'buy',
        status: 'pending',
      },
    ]
    renderWorkspace()
    await user.click(screen.getByRole('tab', { name: /风险/ }))
    await user.click(screen.getByRole('button', { name: /批准（仅模拟盘）/ }))
    expect(mockRun.decide).toHaveBeenCalledWith(1, 'approved')
  })

  it('参数修改 → 新 run：提交编辑后的策略参数（US-2.8）', async () => {
    const user = userEvent.setup()
    mockRun.run = {
      run_id: 'run-1',
      objective: '生成策略并回测验证 sh.600000',
      status: 'completed',
      steps: [],
    }
    mockRun.backtestData = {
      strategy_name: 'ma_cross_demo',
      total_return: 0.0143,
      annual_return: 0.0143,
      max_drawdown_pct: -0.9955,
      sharpe_out_of_sample: 0,
      passed: false,
      reasons: ['收益非正或回撤过大'],
    }
    renderWorkspace()
    await user.click(screen.getByRole('tab', { name: /回测/ }))
    const inputs = screen.getAllByRole('spinbutton')
    await user.clear(inputs[1])
    await user.type(inputs[1], '30')
    await user.click(screen.getByRole('button', { name: /参数修改 → 新 run/ }))
    expect(mockRun.start).toHaveBeenCalledWith('生成策略并回测验证 sh.600000', {
      short_period: 5,
      long_period: 30,
    })
  })

  it('confirmed chat stock drives candles while older research keeps its identity', () => {
    mockChat.currentThread = { thread_id: 't-1', last_run_id: 'run-1' }
    mockChat.stockCode = 'sz.000001'
    mockRun.run = {
      run_id: 'run-1',
      objective: '分析 sh.600000',
      status: 'completed',
      steps: [],
    }
    renderWorkspace()
    expect(getStockKline).toHaveBeenLastCalledWith('sz.000001')
    expect(screen.getByText('股票：sz.000001')).toBeInTheDocument()
    expect(screen.getByText('研究股票：sh.600000')).toBeInTheDocument()
  })

  it('URL suffix stock remains a fallback before selecting a thread', () => {
    renderWorkspace('/workspace?stock=000001.sz')
    expect(getStockKline).toHaveBeenCalledWith('sz.000001')
  })

  it('new thread detaches current research immediately', async () => {
    const user = userEvent.setup()
    mockChat.currentThread = { thread_id: 't-1', last_run_id: 'run-1' }
    renderWorkspace()
    mockRun.detach.mockClear()
    await user.click(screen.getByRole('button', { name: /新对话/ }))
    expect(mockRun.detach).toHaveBeenCalledTimes(1)
    expect(mockChat.newThread).toHaveBeenCalledTimes(1)
  })

  it('clears loaded candles immediately when the target changes', async () => {
    let resolveNew!: (value: Awaited<ReturnType<typeof getStockKline>>) => void
    const row = (date: string) => ({
      date,
      open: 1,
      close: 2,
      low: 1,
      high: 2,
      volume: 100,
    })
    vi.mocked(getStockKline)
      .mockResolvedValueOnce([row('old-date')] as Awaited<
        ReturnType<typeof getStockKline>
      >)
      .mockReturnValueOnce(
        new Promise((resolve) => {
          resolveNew = resolve
        }),
      )
    mockChat.stockCode = 'sz.000001'
    const { rerender } = renderWorkspace()
    await act(async () => {})
    expect(screen.getByTestId('workspace-candles')).toHaveTextContent('old-date')
    mockChat.stockCode = 'sh.600000'
    rerender(workspaceNode())
    expect(screen.queryByTestId('workspace-candles')).toBeNull()
    expect(screen.getByText('暂无 sh.600000 的 K 线数据')).toBeInTheDocument()
    await act(async () => {
      resolveNew([row('new-date')] as Awaited<ReturnType<typeof getStockKline>>)
    })
    expect(screen.getByTestId('workspace-candles')).toHaveTextContent('new-date')
  })

  it('ignores the obsolete candle response after a target switch', async () => {
    let resolveOld!: (value: Awaited<ReturnType<typeof getStockKline>>) => void
    let resolveNew!: (value: Awaited<ReturnType<typeof getStockKline>>) => void
    vi.mocked(getStockKline)
      .mockReturnValueOnce(
        new Promise((resolve) => {
          resolveOld = resolve
        }),
      )
      .mockReturnValueOnce(
        new Promise((resolve) => {
          resolveNew = resolve
        }),
      )
    mockChat.stockCode = 'sz.000001'
    const { rerender } = renderWorkspace()
    mockChat.stockCode = 'sh.600000'
    rerender(workspaceNode())
    const row = (date: string) => ({
      date,
      open: 1,
      close: 2,
      low: 1,
      high: 2,
      volume: 100,
    })
    await act(async () => {
      resolveNew([row('new-date')] as Awaited<ReturnType<typeof getStockKline>>)
    })
    await act(async () => {
      resolveOld([row('old-date')] as Awaited<ReturnType<typeof getStockKline>>)
    })
    expect(screen.getByTestId('workspace-candles')).toHaveTextContent('new-date')
    expect(screen.getByTestId('workspace-candles')).not.toHaveTextContent('old-date')
  })

  it('test_workspace_uses_account_mode_and_links_approval_order', async () => {
    const user = userEvent.setup()
    mockRun.run = {
      run_id: 'run-1',
      objective: '研究 sh.600000',
      status: 'completed',
      steps: [],
    }
    mockRun.approvals = [
      {
        id: 11,
        action: 'paper.order',
        summary: 'buy 1000 股 sh.600000 限价 10.5000',
        direction: 'buy',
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
      },
    ]
    mockPaper.getSummary.mockResolvedValue({
      account_id: 'default',
      execution_mode: 'intraday_snapshot',
      paused: false,
      blockers: [],
      settings_version: 4,
      complete: true,
      positions: [],
      benchmark_available: true,
      engine: {},
    })
    mockRun.decide.mockResolvedValue({
      approval_id: 11,
      status: 'approved',
      order_id: 'paper-9',
    })
    renderWorkspace()

    await user.click(screen.getByRole('tab', { name: /风险/ }))

    expect(await screen.findByText(/风险模式：盘中快照/)).toBeInTheDocument()
    expect(await screen.findByText('Agent 提议')).toBeInTheDocument()
    expect(screen.getByText(/v4（提议绑定/)).toBeInTheDocument()
    // The card is built from the approval payload; the workspace no longer
    // scans a recent-order page to reconstruct order facts.
    expect(mockPaper.getOrders).not.toHaveBeenCalled()

    await user.click(screen.getByRole('button', { name: /批准（仅模拟盘）/ }))

    expect(mockRun.decide).toHaveBeenCalledWith(11, 'approved')
    expect(
      await screen.findByRole('link', { name: /查看订单 paper-9/ }),
    ).toHaveAttribute('href', '/paper?order_id=paper-9')
  })

  it('test_unlinked_approval_says_order_missing_and_does_not_scan_orders', async () => {
    const user = userEvent.setup()
    mockRun.run = {
      run_id: 'run-1',
      objective: '研究 sh.600000',
      status: 'completed',
      steps: [],
    }
    mockRun.approvals = [
      {
        id: 12,
        action: 'paper.order',
        summary: 'buy 1000 股 sh.600000 限价 10.5000',
        direction: 'buy',
        status: 'pending',
        order_id: null,
        execution_mode: 'intraday_snapshot',
        source: null,
        risk_settings_version: null,
        valid_until: null,
        order_status: null,
      },
    ]
    mockPaper.getSummary.mockResolvedValue({
      account_id: 'default',
      execution_mode: 'intraday_snapshot',
      paused: false,
      blockers: [],
      settings_version: 4,
      complete: true,
      positions: [],
      benchmark_available: true,
      engine: {},
    })
    renderWorkspace()

    await user.click(screen.getByRole('tab', { name: /风险/ }))

    expect(await screen.findByText(/关联订单不存在\/已清理/)).toBeInTheDocument()
    expect(mockPaper.getOrders).not.toHaveBeenCalled()
    // No amount/quantity is reconstructed from the free-text summary.
    expect(screen.queryByRole('link', { name: /paper-/ })).not.toBeInTheDocument()
  })

  it('test_mode_form_follows_a_refreshed_account_mode', async () => {
    const user = userEvent.setup()
    mockRun.run = {
      run_id: 'run-1',
      objective: '研究 sh.600000',
      status: 'completed',
      steps: [],
    }
    renderWorkspace()

    await user.click(screen.getByRole('tab', { name: /风险/ }))
    expect(await screen.findByText(/风险模式：日线/)).toBeInTheDocument()
    expect(
      screen.getByRole('spinbutton', { name: '止损距离（%）' }),
    ).toBeInTheDocument()

    mockPaper.getSummary.mockResolvedValue({
      account_id: 'default',
      execution_mode: 'intraday_snapshot',
      paused: false,
      blockers: [],
      settings_version: 4,
      complete: true,
      positions: [],
      benchmark_available: true,
      engine: {},
    })
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'))
    })

    expect(await screen.findByText(/风险模式：盘中快照/)).toBeInTheDocument()
    expect(screen.getByRole('spinbutton', { name: '限价（元）' })).toBeInTheDocument()
    expect(
      screen.queryByRole('spinbutton', { name: '止损距离（%）' }),
    ).not.toBeInTheDocument()
  })

  it('当前会话带 last_run_id 时右栏自动 attach', () => {
    mockChat.currentThread = {
      thread_id: 't-1',
      title: '会话',
      last_run_id: 'run-99',
      status: 'active',
      archived: false,
    }
    renderWorkspace()
    expect(mockRun.attach).toHaveBeenCalledWith('run-99')
  })
})

it('test_risk_tab_recovers_after_account_mode_read_failure', async () => {
  const user = userEvent.setup()
  mockRun.run = {
    run_id: 'run-1',
    objective: '研究 sh.600000',
    status: 'completed',
    steps: [],
  }
  mockPaper.getSummary
    .mockRejectedValueOnce(new Error('模拟盘摘要 503'))
    .mockResolvedValue({
      account_id: 'default',
      execution_mode: 'daily_open',
      paused: false,
      blockers: [],
      settings_version: 4,
      complete: true,
      positions: [],
      benchmark_available: true,
      engine: {},
    })
  renderWorkspace()

  await user.click(screen.getByRole('tab', { name: /风险/ }))
  expect(await screen.findByText('无法确认账户执行模式')).toBeInTheDocument()
  expect(screen.queryByText(/正在读取账户执行模式/)).not.toBeInTheDocument()

  await user.click(screen.getByRole('button', { name: '重试账户模式' }))
  expect(await screen.findByText(/风险模式：日线/)).toBeInTheDocument()
})
