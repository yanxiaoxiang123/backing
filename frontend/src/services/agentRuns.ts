import type { QueryClient } from '@tanstack/react-query'
import api from './api'
import { invalidatePaperState } from './paper'
import { agentKeys } from './queryKeys'
import type {
  AgentRunEvent,
  ApprovalDecisionResult,
  ApprovalRequest,
  ArtifactRecord,
  AttributionData,
  BacktestPanelData,
  Claim,
  IntradayRunRiskRequest,
  IntradayRunRiskView,
  ProposeRiskOrderOptions,
  RiskPanelData,
  RunDetail,
  RunRecord,
  PortfolioRiskIntent,
  PortfolioRiskAssessment,
} from '../types/agent'

export type StreamState = 'idle' | 'connecting' | 'active' | 'closed' | 'error'

/**
 * 日线 Run 风险：保持旧契约，请求体原样提交，不附加盘中字段。
 * 服务端未收到 `execution_mode` 时按 `daily_open` 解释。
 */
export async function assessRunRisk(
  runId: string,
  request: PortfolioRiskIntent,
): Promise<PortfolioRiskAssessment> {
  const response = await api.post<PortfolioRiskAssessment>(
    `/agent-runs/${runId}/risk`,
    request,
  )
  return response.data
}

/** 显式盘中风险：`execution_mode='intraday_snapshot'` 与十进制限价随请求发送。 */
export async function assessIntradayRunRisk(
  runId: string,
  request: IntradayRunRiskRequest,
): Promise<IntradayRunRiskView> {
  const response = await api.post<IntradayRunRiskView>(
    `/agent-runs/${runId}/risk`,
    request,
  )
  return response.data
}

export async function proposeRiskOrder(
  runId: string,
  order: {
    stock_code: string
    side: 'buy' | 'sell'
    quantity: number
    risk_artifact_id: number
  },
  options?: ProposeRiskOrderOptions,
): Promise<{ order_id: string; approval_id: number; status: string }> {
  // Daily proposals send exactly the legacy body.  Intraday fields are only
  // added when the caller explicitly opts in, so the old contract is intact.
  const body = options ? { ...order, ...options } : order
  const response = await api.post(`/agent-runs/${runId}/paper-orders`, body)
  return response.data
}

export interface CreateRunResult {
  run_id: string
  status: string
  events_url: string
}

// ---------------------------------------------------------------------------
// 结构化推导：run.steps（节点输出）→ 研究面板数据（纯函数，便于测试）
// ---------------------------------------------------------------------------

export function deriveResearchClaims(run: RunDetail | null): Claim[] {
  const step = run?.steps?.find((s) => s.node === 'research')
  const claims = step?.output_json?.['claims']
  return Array.isArray(claims) ? (claims as Claim[]) : []
}

export function deriveBacktestData(run: RunDetail | null): BacktestPanelData | null {
  const step = run?.steps?.find((s) => s.node === 'backtest_critic')
  return (step?.output_json as BacktestPanelData | undefined) ?? null
}

export function deriveRiskData(run: RunDetail | null): RiskPanelData | null {
  const step = run?.steps?.find((s) => s.node === 'portfolio_risk')
  return (step?.output_json as RiskPanelData | undefined) ?? null
}

// ---------------------------------------------------------------------------
// SSE 事件流客户端：Last-Event-ID 断线续传 + 自动重连 + done 收口
// ---------------------------------------------------------------------------
export class AgentRunStream {
  private abort?: AbortController
  private lastEventId = 0
  private reconnectTimer?: ReturnType<typeof setTimeout>
  private running = false
  private retryCount = 0

  onEvent?: (event: AgentRunEvent) => void
  onDone?: () => void
  onStateChange?: (state: StreamState, error?: unknown) => void

  constructor(private runId: string) {}

  start(lastEventId = 0): void {
    this.lastEventId = lastEventId
    this.running = true
    this.retryCount = 0
    void this.connect()
  }

  stop(): void {
    this.running = false
    this.retryCount = 0
    if (this.reconnectTimer) clearTimeout(this.reconnectTimer)
    this.abort?.abort()
    this.onStateChange?.('closed')
  }

  private async connect(): Promise<void> {
    if (!this.running) return
    this.onStateChange?.('connecting')
    this.abort = new AbortController()
    try {
      const headers: Record<string, string> = {}
      if (this.lastEventId > 0) headers['Last-Event-ID'] = String(this.lastEventId)
      const resp = await fetch(`/api/v1/agent-runs/${this.runId}/events`, {
        headers,
        signal: this.abort.signal,
      })

      // 遇到 4xx 客户端错误（如 401 未登录、404 不存在）直接终止重连
      if (resp.status >= 400 && resp.status < 500) {
        this.running = false
        const err = new Error(`客户端错误 ${resp.status}，已停止重连`)
        this.onStateChange?.('error', err)
        return
      }

      if (!resp.ok || !resp.body) throw new Error(`SSE 连接失败: ${resp.status}`)
      this.onStateChange?.('active')
      this.retryCount = 0

      const reader = resp.body.getReader()
      const decoder = new TextDecoder()
      let buffer = ''
      while (this.running) {
        const { done, value } = await reader.read()
        if (done) break
        buffer += decoder.decode(value, { stream: true })
        const frames = buffer.split('\n\n')
        buffer = frames.pop() ?? ''
        for (const frame of frames) this.handleFrame(frame)
      }
      if (this.running) this.scheduleReconnect() // 服务端断开但未 done → 续传重连
    } catch (err) {
      if (this.running && !this.abort?.signal.aborted) {
        this.onStateChange?.('error', err)
        this.scheduleReconnect()
      }
    }
  }

  private handleFrame(frame: string): void {
    let id = this.lastEventId
    let eventName = ''
    const dataLines: string[] = []
    for (const line of frame.split('\n')) {
      if (line.startsWith('id:')) id = Number(line.slice(3).trim()) || id
      else if (line.startsWith('event:')) eventName = line.slice(6).trim()
      else if (line.startsWith('data:')) dataLines.push(line.slice(5).trim())
    }
    if (dataLines.length === 0) return
    const data = dataLines.join('\n')
    if (eventName === 'done') {
      this.lastEventId = id
      this.running = false
      this.onStateChange?.('closed')
      this.onDone?.()
      return
    }
    this.lastEventId = id
    try {
      this.onEvent?.(JSON.parse(data) as AgentRunEvent)
    } catch {
      // 忽略畸形帧
    }
  }

  private scheduleReconnect(): void {
    if (!this.running) return
    const delay = Math.min(15000, 1000 * Math.pow(1.5, this.retryCount++))
    this.reconnectTimer = setTimeout(() => void this.connect(), delay)
  }
}

// ---------------------------------------------------------------------------
// REST 辅助
// ---------------------------------------------------------------------------
export async function createRun(
  objective: string,
  strategyParams?: Record<string, number> | null,
): Promise<CreateRunResult> {
  const resp = await api.post<CreateRunResult>('/agent-runs', {
    objective,
    strategy_params: strategyParams ?? undefined,
  })
  return resp.data
}

export async function getRun(runId: string): Promise<RunDetail> {
  const resp = await api.get<RunDetail>(`/agent-runs/${runId}`)
  return resp.data
}

export async function cancelRun(runId: string): Promise<RunRecord> {
  const resp = await api.post<RunRecord>(`/agent-runs/${runId}/cancel`)
  return resp.data
}

export async function resumeRun(runId: string, wait = false): Promise<RunRecord> {
  const resp = await api.post<RunRecord>(`/agent-runs/${runId}/resume`, null, {
    params: { wait },
  })
  return resp.data
}

export async function listArtifacts(runId: string): Promise<ArtifactRecord[]> {
  const resp = await api.get<{ artifacts: ArtifactRecord[] }>(
    `/agent-runs/${runId}/artifacts`,
  )
  return resp.data.artifacts
}

export async function getArtifact(
  runId: string,
  artifactId: number,
): Promise<Record<string, unknown>> {
  const resp = await api.get<Record<string, unknown>>(
    `/agent-runs/${runId}/artifacts/${artifactId}/download`,
  )
  return resp.data
}

export async function getAttribution(runId: string): Promise<AttributionData> {
  const resp = await api.get<AttributionData>('/paper/attribution', {
    params: { run_id: runId },
  })
  return resp.data
}

export interface AlertItem {
  id: number
  alert_type: string
  severity: string
  message: string
  is_read: boolean
  created_at?: string | null
}

export async function getAlerts(): Promise<{ alerts: AlertItem[] }> {
  const resp = await api.get<{ alerts: AlertItem[] }>('/paper/alerts')
  return resp.data
}

export async function checkPaperAlerts(): Promise<number> {
  const response = await api.post<{ created: { id: number }[] }>('/paper/alerts/check')
  return response.data.created.length
}

export async function markAlertRead(alertId: number): Promise<void> {
  await api.post(`/paper/alerts/${alertId}/read`)
}

export async function listApprovals(runId: string): Promise<ApprovalRequest[]> {
  const resp = await api.get<{ approvals: ApprovalRequest[] }>(
    `/agent-runs/${runId}/approvals`,
  )
  return resp.data.approvals
}

/**
 * 审批决策。传入 QueryClient 时，成功后同时失效该 Run 的审批缓存与模拟盘
 * 读模型（账户、订单、风险设置等），保证工作台与模拟盘看到同一份事实。
 */
export async function decideApproval(
  runId: string,
  approvalId: number | string,
  decision: 'approved' | 'rejected',
  queryClient?: QueryClient,
): Promise<ApprovalDecisionResult> {
  const response = await api.post<ApprovalDecisionResult>(
    `/agent-runs/${runId}/approvals/${approvalId}/decide`,
    {
      decision,
      decided_by: 'workspace',
    },
  )
  if (queryClient) {
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: agentKeys.approvals(runId) }),
      invalidatePaperState(queryClient),
    ])
  }
  return response.data
}
