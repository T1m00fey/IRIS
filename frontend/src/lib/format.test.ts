import { describe, expect, it } from 'vitest'

import { formatDate, formatDuration, formatNumber } from './format'

describe('format helpers', () => {
  it('formats nullish dates as em dash and valid ISO dates in ru-RU', () => {
    expect(formatDate(null)).toBe('—')
    expect(formatDate(undefined)).toBe('—')
    expect(formatDate('2026-12-01T12:00:00Z')).toContain('01.12')
  })

  it('formats numbers with locale grouping', () => {
    expect(formatNumber(12500)).toMatch(/12[\s\u00a0]500/)
  })

  it('formats durations across seconds, minutes, hours, and days', () => {
    expect(formatDuration(null)).toBe('—')
    expect(formatDuration(-5)).toBe('0 с')
    expect(formatDuration(45)).toBe('45 с')
    expect(formatDuration(125)).toBe('2 мин 5 с')
    expect(formatDuration(3720)).toBe('1 ч 2 мин')
    expect(formatDuration(90000)).toBe('1 д 1 ч')
  })
})
