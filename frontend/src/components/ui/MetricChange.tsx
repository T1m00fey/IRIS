import type { ReactNode } from 'react'
import { formatDuration } from '../../lib/format'

export type MetricPreference = 'increase' | 'decrease'

const signedCount = new Intl.NumberFormat('ru-RU', { signDisplay: 'exceptZero' })

export function formatMetricDifference(difference: number, duration = false) {
  if (!duration) return signedCount.format(difference)
  const sign = difference > 0 ? '+' : difference < 0 ? '−' : ''
  return sign + formatDuration(Math.abs(difference))
}

export function MetricChange({ direction, preference, comparison, children }: {
  direction: number
  preference?: MetricPreference
  comparison?: string
  children: ReactNode
}) {
  const tone = direction && preference
    ? (direction > 0) === (preference === 'increase') ? 'success' : 'warning'
    : 'neutral'
  return <span className={'badge badge-' + tone} title={comparison}>{children}
    {comparison && <span className="sr-only"> {comparison}</span>}
  </span>
}
