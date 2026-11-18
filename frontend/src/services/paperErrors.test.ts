import { AxiosError, type AxiosResponse } from 'axios'
import { describe, expect, it } from 'vitest'
import { describePaperError, getPaperErrorCode } from './paperErrors'

function coded(code: string, message: string, status = 409): unknown {
  return Object.assign(new Error(message), {
    response: { status, data: { error: { code, message } } },
  })
}

describe('paperErrors', () => {
  it('test_stable_stage_codes_map_to_actionable_chinese', () => {
    const cases: Array<[string, RegExp]> = [
      ['paper_mode_conflict', /执行模式/],
      ['paper_ledger_busy', /账本.*占用|稍后重试/],
      ['open_order_conflict', /已有未完成委托/],
      ['approval_already_used', /审批已被处理或失效/],
      ['stale_account_facts', /已过期/],
      ['sell_exceeds_available', /超过可卖股份/],
      ['insufficient_cash', /可用资金不足/],
      ['sell_shares_frozen', /冻结/],
    ]
    for (const [code, pattern] of cases) {
      expect(describePaperError(coded(code, code))).toMatch(pattern)
    }
  })

  it('test_risk_reason_suffix_is_localized', () => {
    expect(
      describePaperError(
        coded(
          'risk_blocked:sell_exceeds_available',
          'risk_blocked:sell_exceeds_available',
        ),
      ),
    ).toMatch(/超过可卖股份/)
  })

  it('test_mode_conflict_keeps_the_in_flight_blocker', () => {
    const text = describePaperError(
      coded('paper_mode_conflict', 'mode_switch_blocked:in_flight_orders:po-1:open'),
    )
    expect(text).toContain('po-1')
    expect(text).toMatch(/撤单|在途/)
    expect(text).not.toMatch(/刷新后重试/)
  })

  it('test_mode_conflict_keeps_the_ledger_blocker', () => {
    expect(
      describePaperError(
        coded('paper_mode_conflict', 'mode_switch_blocked:ledger_inconsistent'),
      ),
    ).toContain('ledger_inconsistent')
  })

  it('test_mode_conflict_plain_message_keeps_its_text', () => {
    const message = 'daily_open proposal cannot be made on an intraday account'
    const text = describePaperError(coded('paper_mode_conflict', message))
    expect(text).toContain(message)
    expect(text).not.toMatch(/刷新后重试/)
  })

  it('test_paused_and_state_conflict_codes_are_localized', () => {
    expect(describePaperError(coded('paper_paused', 'Paper account is paused'))).toBe(
      '模拟盘已暂停新报单，请先恢复交易',
    )
    expect(
      describePaperError(coded('order_state_conflict', 'approval_state:approved')),
    ).toBe('委托或审批状态已变化，请刷新后查看最新状态')
  })

  it('test_network_and_server_failures_use_friendly_fallbacks', () => {
    const network = new AxiosError('Network Error', 'ERR_NETWORK')
    expect(describePaperError(network)).toBe('网络异常，请检查网络后重试')

    const server = new AxiosError(
      'Request failed with status code 500',
      'ERR_BAD_RESPONSE',
      undefined,
      undefined,
      { status: 500 } as unknown as AxiosResponse,
    )
    expect(describePaperError(server)).toBe('服务器开小差了，请稍后重试')
  })

  it('test_rejects_unknown_codes_to_the_server_message', () => {
    expect(describePaperError(coded('some_new_code', '服务端给出的具体原因'))).toBe(
      '服务端给出的具体原因',
    )
  })

  it('test_plain_errors_keep_their_message', () => {
    expect(describePaperError(new Error('网络异常'))).toBe('网络异常')
  })

  it('test_error_code_extraction_ignores_malformed_payloads', () => {
    expect(getPaperErrorCode(coded('paper_ledger_busy', 'busy'))).toBe(
      'paper_ledger_busy',
    )
    expect(getPaperErrorCode(new Error('plain'))).toBeNull()
    expect(
      getPaperErrorCode({ response: { data: { error: { code: 42 } } } }),
    ).toBeNull()
  })
})
