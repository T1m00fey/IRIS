import { useQuery } from '@tanstack/react-query'
import { api } from '../../api/client'
import type { Collection, Dashboard, Employee, Ticket } from '../../types/operations'
import { useMoscowDay } from '../operator/data'
import { availableOperators, matchesQueueDepartment, useContactCenterQueue, type QueueEntry } from './contact-center-data'

interface DailyActivity {
  date: string
  total_calls: number
  total_tickets: number
  accepted_calls: number
  hourly_calls: number[]
}

export function useManagerDashboard() {
  const day = useMoscowDay()

  const previousDay = new Date(Date.parse(day) - 86_400_000).toISOString().slice(0, 10)
  const params = new URLSearchParams({ from_date: previousDay, to_date: day, hourly: 'true' })
  const activity = useQuery({
    queryKey: ['analytics', 'manager-home', day],
    queryFn: ({ signal }) => api<{ daily: DailyActivity[] }>('/api/v1/manager/analytics?' + params, { signal }),
    refetchInterval: 30_000,
  })
  const dashboard = useQuery({
    queryKey: ['dashboard'],
    queryFn: ({ signal }) => api<Dashboard>('/api/v1/dashboard', { signal }),
  })
  const tickets = useQuery({
    queryKey: ['tickets', 'manager-home'],
    queryFn: ({ signal }) => api<Collection<Ticket>>('/api/v1/tickets?limit=5', { signal }),
  })
  const employees = useQuery({
    queryKey: ['employees'],
    queryFn: ({ signal }) => api<Employee[]>('/api/v1/employees', { signal }),
  })
  const queue = useContactCenterQueue()

  return {
    activity, dashboard, tickets, employees, queue,
    today: activity.data?.daily.find(item => item.date === day),
    yesterday: activity.data?.daily.find(item => item.date === previousDay),
  }
}

export function summarizeVoiceQueue(snapshot: { items: QueueEntry[]; departments: { code: string; name: string }[] }, employees: Employee[] | undefined) {
  const free = availableOperators(employees, snapshot.items)
  const waiting = snapshot.items.filter(item => item.state !== 'connected')

  return snapshot.departments.map(department => {
    const calls = waiting.filter(item => item.department === department.code)
    const available = free?.filter(person => matchesQueueDepartment(person, department.code)).length
    const averageWait = calls.length ? calls.reduce((sum, call) => sum + call.waiting_seconds, 0) / calls.length : null
    return { ...department, waiting: calls.length, available, averageWait }
  })
}
