import { useEffect, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { api } from '../../api/client'
import type { Account, CustomerDetail } from '../../features/crm/types'
import type { Call, CallDetail, Employee, Ticket } from '../../types/operations'

export interface OperatorNote { id: number; call_id: string; text: string; created_at: string }
export interface OperatorCall extends CallDetail { notes: OperatorNote[] }
export interface OperatorCustomer extends CustomerDetail { tickets: Ticket[] }
export interface OperatorQueueEntry {
  call_id: string
  customer_name: string | null
  department: string
  category: string | null
  reason: string | null
  summary: string | null
  queued_at: string
  state: 'waiting' | 'offered'
}
export interface OfferPreview {
  summary: string | null
  customer_request: string | null
  customer_report: string | null
  verified_facts: string[]
  actions_taken: string[]
  assumptions: string[]
  open_question: string | null
  secondary_questions: string[]
}
export interface OperatorWorkspace {
  employee: Omit<Employee, 'is_current'> & { skills?: string[]; on_shift?: boolean }
  voice_available: boolean
  browser_audio_available?: boolean
  assignment: { id: string; call_id: string; state: string; offered_at: string; connected_at: string | null } | null
  call_id: string | null
  current_account: Account | null
  calls: Call[]
  queue: OperatorQueueEntry[]
  history: Call[]
  tickets: Ticket[]
  waiting_calls: number
  open_tickets: number
}
export interface PersonalAnalytics {
  from_date: string; to_date: string
  accepted_calls: number; resolved_tickets: number
  average_duration_seconds: number | null; line_seconds: number | null
  daily: { date: string; accepted_calls: number; resolved_tickets: number }[]
  outcomes: { outcome: Call['outcome'] | 'resolved'; count: number }[]
  topics: { title: string; count: number }[]
  recent_calls: { id: string; caller_phone_masked: string | null; ended_at: string; outcome: Call['outcome'] }[]
}
export const workspaceKey = ['operator', 'workspace']
export function historyCallerName(call: Call) {
  return call.caller_phone_masked || 'Номер недоступен'
}

export function useOperatorWorkspace(enabled = true) {
  return useQuery({ queryKey: workspaceKey, queryFn: ({ signal }) => api<OperatorWorkspace>('/api/v1/operator/workspace', { signal }), enabled, refetchInterval: 4000, staleTime: 2000 })
}
export function usePersonalAnalytics(from: string, to: string) {
  return useQuery({ queryKey: ['operator', 'analytics', from, to], queryFn: ({ signal }) => api<PersonalAnalytics>('/api/v1/operator/analytics?from_date=' + from + '&to_date=' + to, { signal }), enabled: Boolean(from && to && from <= to) })
}
export function moscowDay(daysAgo = 0) {
  return new Date(Date.now() + 3 * 3_600_000 - daysAgo * 86_400_000).toISOString().slice(0, 10)
}

export function useMoscowDay() {
  const [day, setDay] = useState(() => moscowDay())
  useEffect(() => {
    const update = () => setDay(moscowDay())
    const timer = window.setInterval(update, 30_000)
    window.addEventListener('focus', update)
    return () => {
      window.clearInterval(timer)
      window.removeEventListener('focus', update)
    }
  }, [])
  return day
}
