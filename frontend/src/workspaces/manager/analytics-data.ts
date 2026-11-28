import { useQuery } from '@tanstack/react-query'
import { api, downloadFile } from '../../api/client'
import type { Call } from '../../types/operations'

interface Activity {
  total_calls: number
  accepted_calls: number
  abandoned_calls: number
  total_tickets: number
  resolved_tickets: number
}

interface ActivityMetrics extends Activity {
  average_answer_seconds: number | null
  average_duration_seconds: number | null
  average_wait_seconds: number | null
}

export interface DailyActivity extends Activity {
  date: string
}

export interface CompanyReport extends ActivityMetrics {
  daily: DailyActivity[]
  by_department: (ActivityMetrics & { department: string | null; name: string })[]
  departments: { code: string; name: string }[]
  outcomes: { outcome: Call['outcome']; count: number }[]
  ticket_processing: { queued: number; in_progress: number; closed: number; average_processing_seconds: number | null }
  employees: EmployeeActivity[]
  comparison: { from_date: string; to_date: string; change: Record<string, number | null> } | null
}

export interface ReportFilters {
  from: string
  to: string
  department: string
  employee: string
}

const dayMs = 86400000
const dayFormat = new Intl.DateTimeFormat('ru-RU', { day: 'numeric', month: 'short', timeZone: 'UTC' })
const dateFormat = new Intl.DateTimeFormat('ru-RU', { dateStyle: 'long', timeZone: 'UTC' })

function dateMs(day: string) {
  return Date.parse(day + 'T00:00:00Z')
}

export function validRange({ from, to }: ReportFilters) {
  const days = (dateMs(to) - dateMs(from)) / dayMs + 1
  return days >= 1 && days <= 366 && from > '0001-01-01' && to > '0001-01-07' && to < '9999-12-31'
}

export function formatReportDay(day: string, full = false) {
  return (full ? dateFormat : dayFormat).format(dateMs(day)).replace(/.$/, '')
}

function params({ from, to, department, employee }: ReportFilters) {
  const query = new URLSearchParams({ from_date: from, to_date: to })
  if (department) query.set('department', department)
  if (employee) query.set('employee_id', employee)
  return query.toString()
}

function getReport(filters: ReportFilters, signal: AbortSignal) {
  return api<CompanyReport>('/api/v1/manager/analytics?' + params(filters) + '&compare=true', { signal })
}

export function useCompanyReport(filters: ReportFilters) {
  return useQuery({
    queryKey: ['analytics', 'report', params(filters)],
    queryFn: ({ signal }) => getReport(filters, signal),
    enabled: validRange(filters),
  })
}

export interface EmployeeActivity {
  id: string
  full_name: string
  department: string
  accepted_calls: number
  average_duration_seconds: number | null
  resolved_tickets: number
}

export const exportFormats = { xlsx: 'Excel', pdf: 'PDF', csv: 'CSV' } as const
export type ExportFormat = keyof typeof exportFormats

export function exportAnalytics(filters: ReportFilters, format: ExportFormat) {
  return downloadFile('/api/v1/manager/analytics/export/' + format + '?' + params(filters),
    'iris-analytics-' + filters.from + '-' + filters.to + '.' + format)
}
