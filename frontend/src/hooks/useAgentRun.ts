import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import type {
  AgentRunEvent,
  ApprovalDecisionResult,
  ApprovalRequest,
  ArtifactRecord,
  BacktestPanelData,
  Claim,
  RiskPanelData,
  RunDetail,
  StepEvent,
} from '../types/agent'
import {
  AgentRunStream,
  cancelRun,
  createRun,
  decideApproval,
  deriveBacktestData,
  deriveResearchClaims,
  deriveRiskData,
  getRun,
  listApprovals,
  listArtifacts,
  resumeRun,
  type StreamState,
} from '../services/agentRuns'
import { getApiErrorMessage } from '../services/api'

export interface UseAgentRunResult {
  runId: string | null
  run: RunDetail | null
  events: AgentRunEvent[]
  streamState: StreamState
  artifacts: ArtifactRecord[]
  approvals: ApprovalRequest[]
  researchClaims: Claim[]
  backtestData: BacktestPanelData | null
  riskData: RiskPanelData | null
  error: string | null
  start: (
    objective: string,
    strategyParams?: Record<string, number> | null,
  ) => Promise<string>
  attach: (runId: string) => Promise<void>
  detach: () => void
  cancel: () => Promise<void>
  resume: () => Promise<void>
  decide: (
    approvalId: number | string,
    decision: 'approved' | 'rejected',
  ) => Promise<ApprovalDecisionResult>
}

/**
 * 一次 Agent run 的生命周期：创建 → SSE 事件流（断线续传）→ 取消/恢复。
 * 页面刷新后由 run_id 恢复（任务 06 端点 + Last-Event-ID）。
 */
export function useAgentRun(): UseAgentRunResult {
  const queryClient = useQueryClient()
  const initialRunId = useRef<string | null>(
    typeof window === 'undefined'
      ? null
      : new URLSearchParams(window.location.search).get('run_id'),
  )
  const [runId, setRunId] = useState<string | null>(() => initialRunId.current)
  const [run, setRun] = useState<RunDetail | null>(null)
  const [events, setEvents] = useState<AgentRunEvent[]>([])
  const [streamState, setStreamState] = useState<StreamState>('idle')
  const [artifacts, setArtifacts] = useState<ArtifactRecord[]>([])
  const [approvals, setApprovals] = useState<ApprovalRequest[]>([])
  const [error, setError] = useState<string | null>(null)
  const streamRef = useRef<AgentRunStream | null>(null)
  // Switching sessions/run must make every in-flight request and stream
  // callback inert, so a late response cannot repaint the wrong thread.
  const runVersionRef = useRef(0)
  const activeRunIdRef = useRef<string | null>(initialRunId.current)

  const persistRunId = useCallback((id: string | null) => {
    if (typeof window === 'undefined') return
    const url = new URL(window.location.href)
    if (id) url.searchParams.set('run_id', id)
    else url.searchParams.delete('run_id')
    window.history.replaceState(
      window.history.state,
      '',
      `${url.pathname}${url.search}${url.hash}`,
    )
  }, [])

  const refresh = useCallback(async (id: string) => {
    const version = runVersionRef.current
    try {
      const record = await getRun(id)
      if (runVersionRef.current !== version || activeRunIdRef.current !== id) return
      setRun(record)
    } catch {
      // 状态刷新失败不阻塞事件流
    }
  }, [])

  const connectStream = useCallback(
    (id: string, lastEventId: number) => {
      streamRef.current?.stop()
      const version = runVersionRef.current
      const stream = new AgentRunStream(id)
      streamRef.current = stream
      const active = () =>
        runVersionRef.current === version &&
        activeRunIdRef.current === id &&
        streamRef.current === stream
      stream.onEvent = (event) => {
        if (!active()) return
        setEvents((prev) => [...prev, event])
      }
      stream.onDone = () => {
        if (active()) void refresh(id)
      }
      stream.onStateChange = (state, err) => {
        if (!active()) return
        setStreamState(state)
        if (state === 'error')
          setError(err instanceof Error ? err.message : String(err))
      }
      stream.start(lastEventId)
    },
    [refresh],
  )

  const start = useCallback(
    async (
      objective: string,
      strategyParams?: Record<string, number> | null,
    ): Promise<string> => {
      const version = ++runVersionRef.current
      const result = await createRun(objective, strategyParams)
      if (runVersionRef.current !== version) return result.run_id
      activeRunIdRef.current = result.run_id
      setRunId(result.run_id)
      persistRunId(result.run_id)
      setEvents([])
      setArtifacts([])
      setApprovals([])
      setError(null)

      connectStream(result.run_id, 0)
      void refresh(result.run_id)
      return result.run_id
    },
    [connectStream, persistRunId, refresh],
  )

  const attach = useCallback(
    async (id: string): Promise<void> => {
      runVersionRef.current += 1
      activeRunIdRef.current = id
      setRunId(id)
      persistRunId(id)
      setRun(null)
      setEvents([])
      setArtifacts([])
      setApprovals([])
      setError(null)
      setStreamState('idle')

      connectStream(id, 0)
      void refresh(id)
    },
    [connectStream, persistRunId, refresh],
  )

  const detach = useCallback(() => {
    runVersionRef.current += 1
    activeRunIdRef.current = null
    const stream = streamRef.current
    streamRef.current = null
    stream?.stop()
    setRunId(null)
    setRun(null)
    setEvents([])
    setArtifacts([])
    setApprovals([])
    setError(null)
    setStreamState('idle')
    persistRunId(null)
  }, [persistRunId])

  const cancel = useCallback(async () => {
    if (!runId) return
    await cancelRun(runId)
    void refresh(runId)
  }, [runId, refresh])

  const resume = useCallback(async () => {
    if (!runId) return
    const version = runVersionRef.current
    const record = await resumeRun(runId)
    if (runVersionRef.current !== version || activeRunIdRef.current !== runId) return
    setRun(record)
    connectStream(runId, events.length)
  }, [connectStream, events.length, runId])

  // 刷新页面后从 URL 中的 run_id 恢复状态与 SSE；只消费一次，避免 start 后重复建流。
  useEffect(() => {
    const id = initialRunId.current
    if (!id) return
    initialRunId.current = null
    activeRunIdRef.current = id
    void refresh(id)
    connectStream(id, 0)
  }, [connectStream, refresh])

  useEffect(() => {
    if (!runId) return
    const version = runVersionRef.current
    const current = () =>
      runVersionRef.current === version && activeRunIdRef.current === runId
    void listArtifacts(runId)
      .then((rows) => {
        if (current()) setArtifacts(rows)
      })
      .catch(() => undefined)
    void listApprovals(runId)
      .then((rows) => {
        if (current()) setApprovals(rows)
      })
      .catch(() => undefined)
  }, [runId, run?.status])

  const decide = useCallback(
    async (
      approvalId: number | string,
      decision: 'approved' | 'rejected',
    ): Promise<ApprovalDecisionResult> => {
      if (!runId) throw new Error('没有可审批的研究 Run')
      const version = runVersionRef.current
      let result: ApprovalDecisionResult
      try {
        // Explicit QueryClient: the approval mutation must refresh both the
        // Run's approvals and every paper read model after a real server hit.
        result = await decideApproval(runId, approvalId, decision, queryClient)
      } catch (exc) {
        if (runVersionRef.current === version) setError(getApiErrorMessage(exc))
        // Callers render the real failure; never report an unconfirmed success.
        throw exc
      }
      if (runVersionRef.current !== version || activeRunIdRef.current !== runId)
        return result
      const [fresh] = await Promise.all([
        listApprovals(runId).catch(() => []),
        refresh(runId),
      ])
      if (runVersionRef.current === version && activeRunIdRef.current === runId)
        setApprovals(fresh)
      return result
    },
    [queryClient, refresh, runId],
  )

  useEffect(() => {
    return () => streamRef.current?.stop()
  }, [])

  const researchClaims = useMemo(() => deriveResearchClaims(run), [run])
  const backtestData = useMemo(() => deriveBacktestData(run), [run])
  const riskData = useMemo(() => deriveRiskData(run), [run])

  // run 终态时用 run.steps（权威事实）收敛事件列表：step 事件按 seq 替换为终态，
  // 保证即使 SSE 丢失部分事件，时间线也不会停留在瞬态"执行中"。
  useEffect(() => {
    if (!run?.steps || run.status === 'running' || run.status === 'planned') return
    setEvents((prev) => {
      const next = [...prev]
      for (const step of run.steps ?? []) {
        const final: StepEvent = {
          type: 'step',
          seq: step.seq,
          node: step.node,
          status: step.status,
          output_schema: step.output_schema,
          tokens_used: step.tokens_used,
          duration_s: step.duration_s,
          error: step.error,
          started_at: step.started_at,
          finished_at: step.finished_at,
        }
        const index = next.findIndex((e) => e.type === 'step' && e.seq === step.seq)
        if (index >= 0) next[index] = final
        else next.push(final)
      }
      return next
    })
  }, [run])

  // SSE 断开/出错时兜底拉取终态，避免界面卡在中间状态
  useEffect(() => {
    if (runId && (streamState === 'closed' || streamState === 'error')) {
      void refresh(runId)
    }
  }, [streamState, runId, refresh])

  return {
    runId,
    run,
    events,
    streamState,
    artifacts,
    approvals,
    researchClaims,
    backtestData,
    riskData,
    error,
    start,
    attach,
    detach,
    cancel,
    resume,
    decide,
  }
}
