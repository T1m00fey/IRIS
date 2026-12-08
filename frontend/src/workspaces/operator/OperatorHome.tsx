import { useState } from 'react'
import { useQueries } from '@tanstack/react-query'
import { CalendarDays, Clock3, ListChecks, ListOrdered, PhoneIncoming, TicketCheck, Wifi, type LucideIcon } from 'lucide-react'
import { Link } from 'react-router'
import { api } from '../../api/client'
import { PageHeading } from '../../components/PageHeading'
import { PageState } from '../../components/PageState'
import { StatusBadge } from '../../components/StatusBadge'
import { formatMetricDifference, MetricChange, type MetricPreference } from '../../components/ui/MetricChange'
import { Button } from '../../components/ui/button'
import { departmentWithSpecializations, employeeStatuses, employeeTones, priorities, ticketStatuses, ticketTones } from '../../features/operations/labels'
import type { CustomerDetail, Incident } from '../../features/crm/types'
import { formatDate, formatDuration, formatNumber } from '../../lib/format'
import type { Call, Ticket } from '../../types/operations'
import { useMoscowDay, useOperatorWorkspace, usePersonalAnalytics, type OperatorWorkspace } from './data'
import styles from './OperatorHome.module.css'

type HomeTicket = Ticket & { queued_at?: string }

const dayFormat = new Intl.DateTimeFormat('ru-RU', { dateStyle: 'full', timeZone: 'Europe/Moscow' })
const ticketLimit = 4

function ticketUpdatedAt(ticket: HomeTicket) {
  return ticket.closed_at ?? ticket.started_at ?? ticket.queued_at ?? ticket.created_at
}

function Metric({ label, value, icon: Icon, change, duration = false, preference }: {
  label: string; value?: string; icon: LucideIcon; change?: number; duration?: boolean; preference?: MetricPreference
}) {
  return <div className="panel v3-metric">
    <span className="icon-chip" aria-hidden="true"><Icon size={22} /></span>
    <div className="metric-copy">
      <div className="metric-caption">{label}</div>
      <strong>{value ?? '—'}</strong>
      {change !== undefined && <div className={styles.metricChange}>
        <MetricChange direction={change} preference={preference}>{formatMetricDifference(change, duration)}</MetricChange> к вчерашнему дню
      </div>}
    </div>
  </div>
}

function dailyChange(current?: number | null, previous?: number | null) {
  return current != null && previous != null ? current - previous : undefined
}

function WorkStatus({ employee }: { employee: OperatorWorkspace['employee'] }) {
  return <StatusBadge tone={employeeTones[employee.status]}>{employeeStatuses[employee.status]}</StatusBadge>
}

function Empty({ icon: Icon, children }: { icon: LucideIcon; children: string }) {
  return <p className={styles.empty}><Icon size={18} aria-hidden="true" />{children}</p>
}

function TicketList({ tickets }: { tickets: HomeTicket[] }) {
  const [expanded, setExpanded] = useState(false)
  const visible = expanded ? tickets : tickets.slice(0, ticketLimit)
  return <section className={styles.tablePanel + ' panel'} aria-labelledby="home-tickets">
    <div className="panel-heading"><h2 id="home-tickets">Мои обращения</h2></div>
    {tickets.length === 0 ? <Empty icon={ListChecks}>Незавершённых обращений нет.</Empty> : <div className={styles.tableScroll + ' table-scroll'}>
      <table className={styles.tickets + ' data-table'} aria-labelledby="home-tickets" role="table">
        <thead role="rowgroup"><tr role="row">
          <th scope="col" role="columnheader">Тема</th>
          <th scope="col" role="columnheader">Клиент</th>
          <th scope="col" role="columnheader">Статус</th>
          <th scope="col" role="columnheader">Приоритет</th>
          <th scope="col" role="columnheader">Обновлено</th>
        </tr></thead>
        <tbody id="home-ticket-rows" role="rowgroup">{visible.map(ticket => {
          const updated = ticketUpdatedAt(ticket)
          return <tr key={ticket.id} role="row">
            <th scope="row" role="rowheader">
              <Link to={'/operator/tickets/' + encodeURIComponent(ticket.id)}>
                <span title={ticket.title}>{ticket.title}</span>
              </Link>
              <small>{ticket.id}</small>
            </th>
            <td role="cell"><span className={styles.mobileLabel} aria-hidden="true">Клиент</span>{ticket.customer_name ?? '—'}</td>
            <td role="cell"><span className={styles.mobileLabel} aria-hidden="true">Статус</span><StatusBadge tone={ticketTones[ticket.status]}>{ticketStatuses[ticket.status]}</StatusBadge></td>
            <td role="cell"><span className={styles.mobileLabel} aria-hidden="true">Приоритет</span><span className={ticket.priority === 'high' ? styles.highPriority : undefined}>{priorities[ticket.priority]}</span></td>
            <td role="cell"><span className={styles.mobileLabel} aria-hidden="true">Обновлено</span><time dateTime={updated}>{formatDate(updated)}</time></td>
          </tr>
        })}</tbody>
      </table>
    </div>}
    {tickets.length > ticketLimit && <div className={styles.tableFooter}>
      <Button aria-expanded={expanded} aria-controls="home-ticket-rows" onClick={() => setExpanded(!expanded)}>
        {expanded ? 'Свернуть список' : 'Показать все незавершённые'}
      </Button>
    </div>}
  </section>
}

function Queue({ data }: { data: OperatorWorkspace }) {
  if (!data.waiting_calls) return null
  return <section className="panel content-panel" aria-labelledby="home-queue">
    <h2 id="home-queue"><ListOrdered size={18} aria-hidden="true" />Очередь моего отдела</h2>
    <dl className={styles.details}>
      <div><dt>Ожидающие звонки</dt><dd className={styles.queueCount}>{formatNumber(data.waiting_calls)}</dd></div>
    </dl>
  </section>
}

function NetworkIncidents({ records }: { records: (Call | Ticket)[] }) {
  const accountsByCustomer = new Map<string, Set<string>>()
  for (const record of records) {
    if (!record.customer_id || !record.account_number) continue
    const accounts = accountsByCustomer.get(record.customer_id) ?? new Set<string>()
    accounts.add(record.account_number)
    accountsByCustomer.set(record.customer_id, accounts)
  }
  const customers = [...accountsByCustomer.keys()]
  const queries = useQueries({ queries: customers.map(customerId => ({
    queryKey: ['operator', 'customers', customerId],
    queryFn: ({ signal }: { signal: AbortSignal }) => api<CustomerDetail>('/api/v1/operator/customers/' + encodeURIComponent(customerId), { signal }),
  })) })
  const incidentsById = new Map<string, Incident & { addresses: Set<string> }>()
  queries.forEach(({ data }, index) => {
    const numbers = accountsByCustomer.get(customers[index])
    for (const account of data?.accounts ?? []) {
      if (!numbers?.has(account.number)) continue
      for (const incident of account.active_incidents) {
        if (incident.status === 'resolved') continue
        const item = incidentsById.get(incident.id) ?? { ...incident, addresses: new Set<string>() }
        item.addresses.add(account.address)
        incidentsById.set(incident.id, item)
      }
    }
  })
  const incidents = [...incidentsById.values()].sort((a, b) => Date.parse(b.started_at) - Date.parse(a.started_at))
  const loading = queries.some(query => query.isPending)
  const failed = queries.filter(query => query.isError)
  if (!incidents.length && !failed.length) return null
  return <section className="panel content-panel" aria-labelledby="home-incidents">
    <h2 id="home-incidents"><Wifi size={18} aria-hidden="true" />Сетевые инциденты</h2>
    {incidents.length > 0 && <ul className={styles.incidents + ' work-items'}>
      {incidents.slice(0, 3).map(incident => <li key={incident.id}>
        <div>
          <strong>{incident.title}</strong>
          <small>{[...incident.addresses].join(' · ')}</small>
          {incident.estimated_resolution_at && <small>Плановое восстановление {formatDate(incident.estimated_resolution_at)}</small>}
        </div>
        <StatusBadge tone={incident.status === 'open' ? 'warning' : 'info'}>{incident.status === 'open' ? 'Открыт' : 'Диагностика'}</StatusBadge>
      </li>)}
    </ul>}
    {failed.length > 0 ? <div className={styles.feedback} role="status">
      <span>{incidents.length > 0 ? 'Часть данных об инцидентах недоступна.' : 'Не удалось проверить сетевые инциденты.'}</span>
      <Button onClick={() => failed.forEach(query => void query.refetch())}>Повторить</Button>
    </div> : loading && <p className={styles.feedback} role="status">Обновляем инциденты…</p>}
  </section>
}

export function OperatorHome() {
  const today = useMoscowDay()
  const date = new Date(today + 'T00:00:00+03:00')
  const yesterday = new Date(Date.parse(today) - 86_400_000).toISOString().slice(0, 10)
  const workspace = useOperatorWorkspace()
  const analytics = usePersonalAnalytics(today, today)
  const previous = usePersonalAnalytics(yesterday, yesterday).data
  const data = workspace.data
  const employee = data?.employee
  const department = employee ? departmentWithSpecializations(employee.department, employee.skills) : undefined
  const dateLabel = dayFormat.format(date)
  const activeTickets = (data?.tickets ?? []).filter(ticket => ticket.status !== 'closed')
    .sort((a, b) => Number(b.priority === 'high') - Number(a.priority === 'high') || Date.parse(ticketUpdatedAt(b)) - Date.parse(ticketUpdatedAt(a)))
  const unresolved = data?.open_tickets == null ? undefined : formatNumber(data.open_tickets)
  const { accepted_calls, resolved_tickets, line_seconds } = analytics.data ?? {}

  return <>
    <PageHeading title="Главная" />
    <div className={styles.home}>
      <div className="layout-stack">
        <div className={styles.profile}>
          <time dateTime={today}><CalendarDays size={17} aria-hidden="true" />{dateLabel}</time>
          {employee && <dl>
            <div><dt>Отдел</dt><dd>{department}</dd></div>
            <div><dt>Рабочий статус</dt><dd><WorkStatus employee={employee} /></dd></div>
          </dl>}
        </div>
        <section className={styles.metrics + ' metrics'} aria-label="Личные показатели">
          <Metric label="Принятые сегодня звонки" value={accepted_calls === undefined ? undefined : formatNumber(accepted_calls)} icon={PhoneIncoming} change={dailyChange(accepted_calls, previous?.accepted_calls)} preference="increase" />
          <Metric label="Решённые сегодня обращения" value={resolved_tickets === undefined ? undefined : formatNumber(resolved_tickets)} icon={TicketCheck} change={dailyChange(resolved_tickets, previous?.resolved_tickets)} preference="increase" />
          <Metric label="Незавершённые обращения" value={unresolved} icon={ListChecks} />
          <Metric label="Время в соединении сегодня" value={line_seconds == null ? undefined : formatDuration(line_seconds)} icon={Clock3} change={dailyChange(line_seconds, previous?.line_seconds)} duration />
        </section>
        {analytics.isError && !analytics.data && <div className={styles.feedback + ' panel'} role="status">
          <span>Не удалось загрузить личную статистику.</span>
          <Button onClick={() => void analytics.refetch()}>Повторить</Button>
        </div>}
        {data && department ? <>
          <div className={styles.columns}>
            <div className="layout-stack">
              <TicketList tickets={activeTickets} />
            </div>
            <div className="layout-stack">
              <Queue data={data} />
              <NetworkIncidents records={[...activeTickets, ...data.calls.filter(call => call.id === data.call_id && data.assignment?.state !== 'offered')]} />
            </div>
          </div>
        </> : <PageState loading={workspace.isPending} error={workspace.error} retry={() => void workspace.refetch()} />}
      </div>
    </div>
  </>
}
