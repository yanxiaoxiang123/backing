import { useQuery } from '@tanstack/react-query'
import { paperApi } from '../services/paper'
import { paperKeys } from '../services/queryKeys'
import type { PaperOrderFilters } from '../types/paper'
import { PAPER_POLL_INTERVAL_MS, usePaperVisibilityRefetch } from './usePaperAccount'

/**
 * 委托列表。调用方只在“活动委托”标签页可见时传 `enabled: true`，此时每 3 秒
 * 轮询；成交/资金/公司行为等其他标签页按需加载，不继承高频轮询。
 *
 * 不同筛选条件使用不同缓存键：切换筛选后，旧请求即使晚到也不会覆盖当前列表。
 */
export function usePaperOrders(
  filters: PaperOrderFilters,
  { enabled }: { enabled: boolean },
) {
  const queryKey = paperKeys.orders(filters)
  const query = useQuery({
    queryKey,
    queryFn: () => paperApi.getOrders(filters),
    enabled,
    refetchInterval: enabled ? PAPER_POLL_INTERVAL_MS : false,
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: false,
  })
  usePaperVisibilityRefetch(queryKey, enabled)
  return query
}
