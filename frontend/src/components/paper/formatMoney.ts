import type { DecimalString } from '../../types/paper'

const DECIMAL_TEXT = /^[+-]?\d+(?:\.\d+)?$/

/**
 * Display-only formatting: the server sends exact decimal strings and the
 * browser must never turn them into binary floats for accounting.  We round
 * the decimal text half-up to two places with integer arithmetic so large
 * values keep every integer digit.
 *
 * A null/blank/non-numeric value is shown as an em dash (never "NaN").
 */
export function formatPaperMoney(value: DecimalString | null): string {
  if (value == null) return '—'
  const raw = String(value).trim()
  if (!DECIMAL_TEXT.test(raw)) return '—'

  const negative = raw.startsWith('-')
  const unsigned = raw.replace(/^[+-]/, '')
  const [whole, fraction = ''] = unsigned.split('.')
  const hundredths = BigInt(fraction.slice(0, 2).padEnd(2, '0'))
  let cents = BigInt(whole) * 100n + hundredths
  if (fraction.length > 2 && Number(fraction[2]) >= 5) cents += 1n

  const sign = negative && cents !== 0n ? '-' : ''
  return `${sign}${cents / 100n}.${String(cents % 100n).padStart(2, '0')}`
}
