import { describe, expect, it } from 'vitest'
import { formatPaperMoney } from './formatMoney'

describe('formatPaperMoney', () => {
  it('test_decimal_strings_keep_two_places_and_round_half_up', () => {
    expect(formatPaperMoney('12.3456')).toBe('12.35')
    expect(formatPaperMoney('12.3449')).toBe('12.34')
    expect(formatPaperMoney('1.005')).toBe('1.01')
    expect(formatPaperMoney('0.004')).toBe('0.00')
  })

  it('test_large_amounts_do_not_lose_integer_precision', () => {
    expect(formatPaperMoney('12345678901234567890.125')).toBe('12345678901234567890.13')
  })

  it('test_zero_null_and_invalid_are_display_only', () => {
    expect(formatPaperMoney('0.0000')).toBe('0.00')
    expect(formatPaperMoney(null)).toBe('—')
    expect(formatPaperMoney('not-a-number')).toBe('—')
    expect(formatPaperMoney('NaN')).toBe('—')
    expect(formatPaperMoney('Infinity')).toBe('—')
  })
})
