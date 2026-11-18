import { useEffect } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { paperApi } from '../services/paper'
import { paperKeys } from '../services/queryKeys'

/** 模拟盘摘要/活动委托的轮询目标（服务端每 3 秒检查一轮行情）。 */
export const PAPER_POLL_INTERVAL_MS = 3000

/**
 * 标签页恢复可见时立即重新获取当前查询，而不是等下一个 3 秒周期。
 *
 * 轮询本身依赖 `refetchIntervalInBackground: false`：隐藏期间计时器虽在走，
 * 但不会发起请求；这里只负责恢复可见后的即时 refetch。
 */
export function usePaperVisibilityRefetch(
  queryKey: readonly unknown[],
  enabled: boolean,
): void {
  const queryClient = useQueryClient()

  useEffect(() => {
    if (!enabled || typeof document === 'undefined') return undefined
    const onVisibilityChange = () => {
      if (document.visibilityState === 'visible') {
        void queryClient.refetchQueries({ queryKey, type: 'active' })
      }
    }
    document.addEventListener('visibilitychange', onVisibilityChange)
    return () => document.removeEventListener('visibilitychange', onVisibilityChange)
  }, [enabled, queryClient, queryKey])
}

/**
 * 账户摘要（含持仓投影、权益完整性与引擎状态）。
 *
 * 仅当页面可见且调用方传入 `enabled: true` 时每 3 秒轮询；隐藏标签页停止
 * 发起请求，恢复可见立即刷新，卸载后不再请求。
 */
export function usePaperAccount({ enabled }: { enabled: boolean }) {
  const queryKey = paperKeys.summary()
  const query = useQuery({
    queryKey,
    queryFn: () => paperApi.getSummary(),
    enabled,
    refetchInterval: enabled ? PAPER_POLL_INTERVAL_MS : false,
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: false,
  })
  usePaperVisibilityRefetch(queryKey, enabled)
  return query
}
