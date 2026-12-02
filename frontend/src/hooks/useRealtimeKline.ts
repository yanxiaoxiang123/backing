import { useEffect, useRef, useState } from 'react'
import { getRealtimeBars } from '../services/api'
import type { RealtimeFreshness } from '../services/api'
import type { KlineIndicator } from '../types'
import type { KlinePeriod } from '../utils/klinePeriods'

interface RealtimeBar {
  date: string
  open: number
  high: number
  low: number
  close: number
  volume: number
  amount: number
}

interface RealtimeMessage {
  type: 'init' | 'update'
  data?: RealtimeBar[]
  status?: RealtimeFreshness['status']
  stale?: boolean
  cache_age_ms?: number
  fetched_at?: number
  market_at?: string
  reason?: string | null
}

function normalizeBar(bar: RealtimeBar): KlineIndicator {
  return {
    date: bar.date,
    open: bar.open,
    high: bar.high,
    low: bar.low,
    close: bar.close,
    volume: bar.volume,
    amount: bar.amount,
  }
}

export function mergeRealtimeBars(current: KlineIndicator[], updates: RealtimeBar[]) {
  const byDate = new Map(current.map((bar) => [bar.date, bar]))
  updates.forEach((bar) =>
    byDate.set(bar.date, { ...byDate.get(bar.date), ...normalizeBar(bar) }),
  )
  return [...byDate.values()].sort((a, b) => a.date.localeCompare(b.date))
}

export function useRealtimeKline(code: string | undefined, period: KlinePeriod) {
  const [data, setData] = useState<KlineIndicator[]>([])
  const [loading, setLoading] = useState(Boolean(code))
  const [error, setError] = useState<string | null>(null)
  const [connected, setConnected] = useState(false)
  const [fallback, setFallback] = useState(false)
  const [freshness, setFreshness] = useState<RealtimeFreshness>({})
  const socketRef = useRef<WebSocket | null>(null)
  const reconnectRef = useRef<ReturnType<typeof setTimeout>>()
  const retryCountRef = useRef(0)

  useEffect(() => {
    if (!code) {
      setData([])
      setLoading(false)
      setConnected(false)
      setFallback(false)
      setFreshness({})
      return
    }

    let cancelled = false
    let snapshotRequest: Promise<void> | null = null
    const loadFallback = async () => {
      if (snapshotRequest) return snapshotRequest
      setFallback(true)
      setLoading(true)
      snapshotRequest = (async () => {
        try {
          const response = await getRealtimeBars(code, period)
          if (!cancelled) {
            setData((current) => mergeRealtimeBars(current, response.data))
            setError(null)
            setFreshness(response)
          }
        } catch {
          if (!cancelled) setError('加载 K 线数据失败')
        } finally {
          snapshotRequest = null
          if (!cancelled) setLoading(false)
        }
      })()
      return snapshotRequest
    }
    const connect = () => {
      if (cancelled) return
      const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
      const socket = new WebSocket(
        `${protocol}//${window.location.host}/api/v1/ws/realtime/${code}?period=${period}`,
      )
      socketRef.current = socket
      socket.onopen = () => {
        retryCountRef.current = 0
        setConnected(true)
        setFallback(false)
      }
      socket.onmessage = (event) => {
        try {
          const message = JSON.parse(event.data) as RealtimeMessage
          const bars = message.data ?? []
          if (message.type === 'init') {
            if (bars.length) {
              setData((current) => mergeRealtimeBars(current, bars))
            }
            setLoading(false)
            setError(null)
            setFreshness((current) => ({
              ...current,
              status: message.status,
              stale: message.stale,
              cache_age_ms: message.cache_age_ms,
              fetched_at: message.fetched_at,
              market_at: message.market_at,
              reason: message.reason,
            }))
          } else if (message.type === 'update' && bars.length) {
            setData((current) => mergeRealtimeBars(current, bars))
            setFreshness((current) => ({
              ...current,
              status: message.status,
              stale: message.stale,
              cache_age_ms: message.cache_age_ms,
              fetched_at: message.fetched_at,
              market_at: message.market_at,
              reason: message.reason,
            }))
          }
        } catch {
          setError('实时行情消息格式异常')
        }
      }
      socket.onerror = () => {
        setConnected(false)
        void loadFallback()
      }
      socket.onclose = () => {
        if (socketRef.current !== socket) return
        socketRef.current = null
        setConnected(false)
        if (!cancelled) {
          if (retryCountRef.current < 10) {
            const delay = Math.min(30_000, 2_000 * 2 ** retryCountRef.current)
            retryCountRef.current += 1
            reconnectRef.current = setTimeout(connect, delay)
          } else {
            setError('实时连接已断开，已停止自动重试（可在页面刷新以重连）')
          }
        }
      }
    }
    setData([])
    setLoading(true)
    setConnected(false)
    setFallback(false)
    setFreshness({})
    setError(null)
    retryCountRef.current = 0
    void loadFallback()
    connect()
    return () => {
      cancelled = true
      if (reconnectRef.current) clearTimeout(reconnectRef.current)
      socketRef.current?.close()
      socketRef.current = null
    }
  }, [code, period])

  return { data, loading, error, connected, fallback, freshness }
}
