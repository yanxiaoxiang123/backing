import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import type { ReactNode } from 'react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { RiskSettingsEditor } from './RiskSettingsEditor'
import { invalidatePaperState, paperApi } from '../../services/paper'
import type { RiskSettingsSnapshot } from '../../types/paper'

vi.mock('../../services/paper', () => ({
  paperApi: {
    getRiskSettings: vi.fn(),
    saveRiskSetting: vi.fn(),
    previewOrder: vi.fn(),
    confirmOrder: vi.fn(),
  },
  invalidatePaperState: vi.fn(),
}))

const mockedSettings = vi.mocked(paperApi.getRiskSettings)
const mockedSave = vi.mocked(paperApi.saveRiskSetting)
const mockedInvalidate = vi.mocked(invalidatePaperState)
const mockedPreview = vi.mocked(paperApi.previewOrder)
const mockedConfirm = vi.mocked(paperApi.confirmOrder)

const snapshot: RiskSettingsSnapshot = {
  version: 3,
  stops: { 'sh.600000': '0.0500' },
}

function apiError(code: string, message: string, status = 409): unknown {
  return Object.assign(new Error(message), {
    isAxiosError: true,
    response: { status, data: { error: { code, message } } },
  })
}

function renderEditor(onSaved = vi.fn()) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity } },
  })
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>
  }
  render(<RiskSettingsEditor stockCode="sh.600000" onSaved={onSaved} />, {
    wrapper: Wrapper,
  })
  return { onSaved }
}

beforeEach(() => {
  mockedSettings.mockReset()
  mockedSave.mockReset()
  mockedInvalidate.mockReset()
  mockedPreview.mockReset()
  mockedConfirm.mockReset()
})

describe('RiskSettingsEditor', () => {
  it('test_risk_setting_save_is_explicit_and_full_position', async () => {
    mockedSettings.mockResolvedValue(snapshot)
    mockedSave.mockResolvedValue({ version: 4, stops: { 'sh.600000': '0.0700' } })
    mockedInvalidate.mockResolvedValue(undefined)
    const { onSaved } = renderEditor()

    const input = await screen.findByLabelText('止损距离（%）')
    await waitFor(() => expect(input).toHaveValue('5'))
    expect(screen.getByText(/对全仓生效/)).toBeInTheDocument()
    expect(screen.getByText(/已激活委托.*先撤单/)).toBeInTheDocument()
    expect(
      screen.getByText(
        /保存后本证券现有预检和待审批提议将失效，需要重新预检\/重新提议/,
      ),
    ).toBeInTheDocument()

    const user = userEvent.setup()
    await user.clear(input)
    await user.type(input, '7')

    // Editing is local: no save, no preview, no order.
    expect(mockedSave).not.toHaveBeenCalled()
    expect(mockedPreview).not.toHaveBeenCalled()
    expect(mockedConfirm).not.toHaveBeenCalled()

    await user.click(screen.getByRole('button', { name: '保存风险设置' }))

    await waitFor(() =>
      expect(mockedSave).toHaveBeenCalledWith({
        stock_code: 'sh.600000',
        stop_loss_pct: '0.07',
        expected_version: 3,
      }),
    )
    expect(mockedInvalidate).toHaveBeenCalledTimes(1)
    expect(onSaved).toHaveBeenCalledTimes(1)
    expect(await screen.findByText(/已保存，对全仓生效/)).toBeInTheDocument()
  })

  it('test_setting_cas_conflict_refreshes_instead_of_overwriting', async () => {
    mockedSettings
      .mockResolvedValueOnce(snapshot)
      .mockResolvedValue({ version: 4, stops: { 'sh.600000': '0.0600' } })
    mockedSave.mockRejectedValueOnce(
      apiError(
        'risk_settings_version_conflict',
        'expected settings version does not match the current account version',
      ),
    )
    mockedSave.mockResolvedValue({ version: 5, stops: { 'sh.600000': '0.0700' } })
    mockedInvalidate.mockResolvedValue(undefined)
    renderEditor()

    const input = await screen.findByLabelText('止损距离（%）')
    await waitFor(() => expect(input).toHaveValue('5'))
    const user = userEvent.setup()
    await user.clear(input)
    await user.type(input, '7')
    await user.click(screen.getByRole('button', { name: '保存风险设置' }))

    expect(await screen.findByText(/已被其他操作更新.*最新版本/)).toBeInTheDocument()
    await waitFor(() => expect(mockedSettings).toHaveBeenCalledTimes(2))
    // The conflict must not be auto-retried with the stale version.
    expect(mockedSave).toHaveBeenCalledTimes(1)
    expect(await screen.findByText(/当前全账户设置版本：v4/)).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: '保存风险设置' }))
    await waitFor(() =>
      expect(mockedSave).toHaveBeenLastCalledWith({
        stock_code: 'sh.600000',
        stop_loss_pct: '0.07',
        expected_version: 4,
      }),
    )
  })
})
