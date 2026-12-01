import { useEffect, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'

export type Connection = 'connecting' | 'live' | 'polling'
const managerResources = ['calls', 'tickets', 'dashboard', 'employees', 'customers', 'analytics']

export function useLiveEvents(role: 'operator' | 'manager') {
  const client = useQueryClient()
  const [connection, setConnection] = useState<Connection>('connecting')
  useEffect(() => {
    const resources = role === 'manager' ? managerResources : ['operator']
    const pendingResources = new Set<string>()
    let refreshTimer: number | undefined
    const invalidate = (keys: string[]) => {
      keys.forEach(key => pendingResources.add(key))
      if (refreshTimer !== undefined) return
      // A single call transition can emit several events in the same SSE poll.
      refreshTimer = window.setTimeout(() => {
        refreshTimer = undefined
        for (const resource of pendingResources) void client.invalidateQueries({ queryKey: [resource] })
        pendingResources.clear()
      }, 40)
    }
    let stream: EventSource | undefined
    let live = false
    if (typeof EventSource !== 'undefined') {
      stream = new EventSource(role === 'manager' ? '/api/v1/events' : '/api/v1/operator/events')
      stream.onopen = () => {
        live = true
        setConnection('live')
        invalidate(resources)
      }
      stream.onerror = () => {
        live = false
        setConnection('polling')
      }
      stream.addEventListener('change', (event) => {
        if (role === 'operator') { invalidate(resources); return }
        try {
          const data = JSON.parse(event.data) as { resources?: unknown }
          const keys = data.resources
          const changed = Array.isArray(keys) ? resources.filter(key => keys.includes(key)) : resources
          if (changed.includes('tickets') || changed.includes('calls')) changed.push('customers')
          if (changed.includes('calls') || changed.includes('tickets') || changed.includes('employees')) changed.push('analytics')
          invalidate([...new Set(changed)])
        } catch {
          invalidate(resources)
        }
      })
    } else {
      setConnection('polling')
    }
    const timer = window.setInterval(() => { if (!live) invalidate(resources) }, 5000)
    return () => {
      stream?.close()
      window.clearInterval(timer)
      window.clearTimeout(refreshTimer)
    }
  }, [client, role])
  return connection
}
