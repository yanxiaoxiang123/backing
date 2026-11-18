/**
 * 模拟盘稳定错误码本地化。
 *
 * 服务端错误体为 `{ error: { code, message } }`。已知的稳定错误码翻译成可执行
 * 的中文提示；未知错误码保留服务端原始消息，绝不吞掉具体原因。网络/超时/5xx
 * 没有服务端消息时复用全局 `getApiErrorMessage` 的友好兜底文案。
 */

import { getApiErrorMessage } from './api'

const LOCALIZED: Record<string, string> = {
  paper_ledger_busy: '账本正被占用，请稍后重试',
  open_order_conflict: '已有未完成委托，请先等待或撤单',
  approval_already_used: '该审批已被处理或失效',
  stale_account_facts: '账户数据已过期，请刷新后重试',
  sell_exceeds_available: '卖出数量超过可卖股份',
  insufficient_cash: '可用资金不足',
  sell_shares_frozen: '可卖股份已被冻结',
  historical_company_actions_required: '需要确认历史公司行为后才能启用盘中模式',
  paper_paused: '模拟盘已暂停新报单，请先恢复交易',
  order_state_conflict: '委托或审批状态已变化，请刷新后查看最新状态',
}

/** 风险原因后缀（`risk_blocked:<code>`）同样映射到同一套中文。 */
function normalizeCode(code: string): string {
  const prefix = 'risk_blocked:'
  return code.startsWith(prefix) ? code.slice(prefix.length) : code
}

/**
 * 从 axios 错误中提取稳定错误码；结构不合法时返回 `null`。
 */
export function getPaperErrorCode(error: unknown): string | null {
  const body = (
    error as {
      response?: { data?: { error?: { code?: unknown } } | null }
    } | null
  )?.response?.data
  const code = body?.error?.code
  return typeof code === 'string' && code !== '' ? code : null
}

/** 服务端原始消息（若有）。 */
function serverMessageOrNull(error: unknown): string | null {
  const body = (
    error as {
      response?: { data?: { error?: { message?: unknown } } | null }
    } | null
  )?.response?.data
  const message = body?.error?.message
  return typeof message === 'string' && message !== '' ? message : null
}

/**
 * 执行模式冲突来自服务端的具体阻碍（在途委托、账务不一致等）。保留原始
 * detail，让订单号/`ledger_inconsistent` 可见；“刷新后重试”无法解除这些阻碍。
 */
function describeModeConflict(error: unknown): string | null {
  const message = serverMessageOrNull(error)
  if (message == null) return null
  const prefix = 'mode_switch_blocked:'
  if (message.startsWith(prefix)) {
    return `无法切换执行模式：${message.slice(prefix.length)}。请先处理在途委托或未结事项后重试`
  }
  return `执行模式冲突：${message}`
}

/**
 * 把错误翻译成用户可执行的提示。已知稳定码使用本地中文；其余保留服务端
 * 给出的具体原因。
 */
export function describePaperError(error: unknown): string {
  const code = getPaperErrorCode(error)
  if (code) {
    const normalized = normalizeCode(code)
    if (normalized === 'paper_mode_conflict') {
      const described = describeModeConflict(error)
      if (described) return described
    }
    const localized = LOCALIZED[normalized]
    if (localized) return localized
  }
  return getApiErrorMessage(error)
}
