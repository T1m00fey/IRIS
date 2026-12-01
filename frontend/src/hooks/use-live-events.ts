import { useEffect, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'

export type Connection = 'connecting' | 'live' | 'polling' | 'offline'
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
    let lastActivity = Date.now()
    let retryAt = 0
    let cursor = ''
    const markLive = () => {
      lastActivity = Date.now()
      if (!live) invalidate(resources)
      live = true
      setConnection('live')
    }
    const close = () => {
      live = false
      stream?.close()
      stream = undefined
    }
    const connect = () => {
      if (typeof EventSource === 'undefined') {
        setConnection('polling')
        return
      }
      lastActivity = Date.now()
      const path = role === 'manager' ? '/api/v1/events' : '/api/v1/operator/events'
      const source = new EventSource(cursor ? path + '?cursor=' + encodeURIComponent(cursor) : path)
      stream = source
      source.onopen = () => { if (stream === source) markLive() }
      source.onerror = () => {
        if (stream !== source) return
        live = false
        setConnection('polling')
      }
      source.addEventListener('heartbeat', () => { if (stream === source) markLive() })
      source.addEventListener('change', (event) => {
        if (stream !== source) return
        markLive()
        cursor = event.lastEventId || cursor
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
    }
    const offline = () => {
      close()
      setConnection('offline')
    }
    const online = () => {
      close()
      invalidate(resources)
      setConnection('connecting')
      connect()
    }
    window.addEventListener('offline', offline)
    window.addEventListener('online', online)
    if (navigator.onLine) connect()
    else offline()
    const timer = window.setInterval(() => {
      if (!navigator.onLine) return
      const now = Date.now()
      if (stream && (stream.readyState === EventSource.CLOSED || now - lastActivity >= 35000)) {
        close()
        setConnection('polling')
        retryAt = now + 2000
      }
      if (!stream && now >= retryAt) connect()
      if (!live) invalidate(resources)
    }, 5000)
    return () => {
      close()
      window.removeEventListener('online', online)
      window.removeEventListener('offline', offline)
      window.clearInterval(timer)
      window.clearTimeout(refreshTimer)
    }
  }, [client, role])
  return connection
}
