import { Navigate, useSearchParams } from 'react-router'
import { TicketManagement } from '../features/tickets/TicketManagement'

export { TicketManagement as TicketsPage }

export function QueueRedirect() {
  const [filters] = useSearchParams()
  const next = new URLSearchParams(filters)
  if (!next.has('status')) next.set('status', 'queued')
  if (!next.has('sort')) next.set('sort', 'queue')
  return <Navigate to={{ pathname: '/tickets', search: next.toString() }} replace />
}
