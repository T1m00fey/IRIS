import { lazy, Suspense, useState } from 'react'
import { CalendarDays, Clock3, Headset, PhoneIncoming, TicketCheck, type LucideIcon } from 'lucide-react'
import { PageHeading } from '../../components/PageHeading'
import { PageState } from '../../components/PageState'
import { MetricBar } from '../../components/ui/MetricBar'
import { formatMetricDifference, MetricChange, type MetricPreference } from '../../components/ui/MetricChange'
import { formatDuration, formatNumber } from '../../lib/format'
import { moscowDay, useMoscowDay, usePersonalAnalytics, type PersonalAnalytics } from './data'
import type { Outcome } from './PersonalAnalyticsCharts'
import styles from './PersonalAnalytics.module.css'

const ActivityChart = lazy(() => import('./PersonalAnalyticsCharts').then(charts => ({ default: charts.ActivityChart })))
const OutcomeChart = lazy(() => import('./PersonalAnalyticsCharts').then(charts => ({ default: charts.OutcomeChart })))

const missing = 'Недостаточно данных'
const dayMs = 86_400_000
const periodFormat = new Intl.DateTimeFormat('ru-RU', { dateStyle: 'long', timeZone: 'UTC' })

function shiftDate(day: string, offset: number) {
  return new Date(Date.parse(day) + offset * dayMs).toISOString().slice(0, 10)
}

function periodChange(value: number | null, previous?: number | null) {
  return value != null && previous != null && value !== previous ? value - previous : undefined
}

function Metric({ name, value, change, duration = false, preference, icon: Icon }: {
  name: string; value?: string; change?: number; duration?: boolean; preference?: MetricPreference; icon: LucideIcon
}) {
  return <div className={'panel v3-metric ' + styles.metric}>
    <span className="icon-chip" aria-hidden="true"><Icon size={22} /></span>
    <div className="metric-copy">
      <div className="metric-caption">{name}</div>
      <strong className={value === undefined ? styles.unavailable : undefined}>{value ?? missing}</strong>
      {change !== undefined && <small className={styles.change}>
        <MetricChange direction={change} preference={preference}>{formatMetricDifference(change, duration)}</MetricChange> к предыдущему периоду
      </small>}
    </div>
  </div>
}

function Activity({ days }: { days: PersonalAnalytics['daily'] }) {
  return <section className="panel content-panel" aria-labelledby="personal-activity">
    <h2 id="personal-activity">Динамика звонков</h2>
    {days.length ? <Suspense fallback={<p className={styles.empty} role="status">График загружается…</p>}>
      <ActivityChart days={days} />
    </Suspense> : <p className={styles.empty}>За выбранный период нет принятых звонков и решённых обращений.</p>}
  </section>
}

function Results({ values }: { values: PersonalAnalytics['outcomes'] }) {
  const counts = new Map(values.map(row => [row.outcome, row.count]))
  const groups: Outcome[] = [
    { label: 'Решено', count: counts.get('resolved') ?? 0, color: '--primary' },
    { label: 'Создано обращение', count: counts.get('ticket_created') ?? 0, color: '--success' },
    { label: 'Требуется дальнейшая работа', count: (counts.get('unresolved') ?? 0) + (counts.get('no_confirmation') ?? 0), color: '--warning' },
    { label: 'Консультация', count: counts.get('answered') ?? 0, color: '--muted-foreground' },
    { label: 'Без указанного результата', count: counts.get('unknown') ?? 0, color: '--foreground' },
  ]
  return <section className={'panel content-panel ' + styles.results} aria-labelledby="personal-outcomes">
    <h2 id="personal-outcomes">Результаты обслуживания</h2>
    {values.length > 0 ? <>
      <Suspense fallback={<p className={styles.empty} role="status">Диаграмма загружается…</p>}>
        <OutcomeChart outcomes={groups} />
      </Suspense>
      <small className={styles.scope}>«Решено» означает, что связанное обращение закрыто к концу периода.</small>
    </> : <p className={styles.empty}>За выбранный период нет завершённых звонков.</p>}
  </section>
}

function TicketTopics({ rows }: { rows: PersonalAnalytics['topics'] }) {
  return <section className="panel content-panel" aria-labelledby="personal-topics">
    <h2 id="personal-topics">Причины обращений</h2>
    <p className={styles.scope}>По темам обращений, созданных за выбранный период.</p>
    {rows.length > 0 ? <ul className={styles.topics + ' work-items'}>
      {rows.map(topic => <li key={topic.title}>
        <span>{topic.title}</span>
        <strong>{formatNumber(topic.count)}</strong>
        <MetricBar fraction={topic.count / rows[0].count} className={styles.topicBar} />
      </li>)}
    </ul> : <p className={styles.empty}>За выбранный период нет обращений с указанной темой.</p>}
  </section>
}

export function PersonalAnalyticsPage() {
  const [period, setPeriod] = useState('7')
  const [customStart, setCustomStart] = useState(() => moscowDay(6))
  const [customEnd, setCustomEnd] = useState(() => moscowDay())
  const today = useMoscowDay()
  const custom = period === 'custom'
  const from = custom ? customStart : shiftDate(today, 1 - Number(period))
  const to = custom ? customEnd : today
  const length = (Date.parse(to) - Date.parse(from)) / dayMs + 1
  const valid = from >= '0002-01-01' && to <= today && length >= 1 && length <= 366
  const current = usePersonalAnalytics(valid ? from : '', valid ? to : '')
  const compareFrom = valid && to < today ? shiftDate(from, -length) : ''
  const canCompare = compareFrom >= '0002-01-01'
  const comparison = usePersonalAnalytics(canCompare ? compareFrom : '', canCompare ? shiftDate(from, -1) : '')
  const data = current.data
  const previous = comparison.data

  return <>
    <PageHeading title="Моя аналитика" />
    <div className={styles.page}>
      <div className="layout-stack">
        <div className={styles.filters} role="group" aria-label="Период аналитики">
          <label><span id="personal-period-label">Период</span><span className={styles.periodControl}><CalendarDays size={16} aria-hidden="true" /><select className="field" aria-labelledby="personal-period-label" value={period} onChange={event => {
            const next = event.target.value
            if (next === 'custom') { setCustomStart(from); setCustomEnd(to) }
            setPeriod(next)
          }}>
            <option value="1">Сегодня</option>
            <option value="7">Последние 7 дней</option>
            <option value="30">Последние 30 дней</option>
            <option value="custom">Произвольный период</option>
          </select></span></label>
          {custom && <>
            <label>С <input className="field" type="date" min="0002-01-01" max={today} value={customStart} onChange={event => setCustomStart(event.target.value)} /></label>
            <label>По <input className="field" type="date" min={customStart || '0002-01-01'} max={today} value={customEnd} onChange={event => setCustomEnd(event.target.value)} /></label>
          </>}
          {valid && <span className={styles.period}>{periodFormat.formatRange(new Date(from), new Date(to))} · МСК</span>}
        </div>
        {!valid ? <p className={'panel ' + styles.feedback} role="status">Выберите период от 1 до 366 дней с датой окончания не позднее сегодняшней.</p>
          : !data ? <PageState loading={current.isPending} error={current.error} retry={() => void current.refetch()} />
          : <>
            <section className={'metrics ' + styles.metrics} aria-label="Личные показатели">
              <Metric name="Принятые звонки" icon={PhoneIncoming} value={formatNumber(data.accepted_calls)} change={periodChange(data.accepted_calls, previous?.accepted_calls)} preference="increase" />
              <Metric name="Решённые обращения" icon={TicketCheck} value={formatNumber(data.resolved_tickets)} change={periodChange(data.resolved_tickets, previous?.resolved_tickets)} preference="increase" />
              <Metric name="Средняя длительность разговора" icon={Clock3} value={data.average_duration_seconds == null ? undefined : formatDuration(data.average_duration_seconds)} change={periodChange(data.average_duration_seconds, previous?.average_duration_seconds)} duration />
              <Metric name="Время на линии" icon={Headset} value={data.line_seconds == null ? undefined : formatDuration(data.line_seconds)} change={periodChange(data.line_seconds, previous?.line_seconds)} duration />
            </section>
            <Activity days={data.daily} />
            <div className={styles.grid}>
              <Results values={data.outcomes ?? []} />
              {Boolean(data.topics?.length) && <TicketTopics rows={data.topics} />}
            </div>
          </>}
      </div>
    </div>
  </>
}
