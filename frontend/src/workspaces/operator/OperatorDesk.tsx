import { useEffect, useRef, useState, type FormEvent } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  AlertTriangle, ArrowUpRight, CheckCircle2, Clock3, FileText, Gauge,
  History, Layers3, Phone, PhoneOff, Search, Sparkles, UserRound, VolumeX, Wallet, Wifi, X,
} from 'lucide-react'
import { Link, useSearchParams } from 'react-router'
import { api } from '../../api/client'
import { usePreferences } from '../../app/session'
import { PageState } from '../../components/PageState'
import { StatusBadge } from '../../components/StatusBadge'
import { Button } from '../../components/ui/button'
import { initials, formatMoney, serviceStatuses } from '../../features/crm/CrmElements'
import { Transcript } from '../../features/operations/CallContext'
import { MicrophoneTest } from '../../features/settings/MicrophoneTest'
import { callDepartments, callStatuses, outcomes, specializationLabels } from '../../features/operations/labels'
import { formatDate, formatDuration, formatNumber } from '../../lib/format'
import type { Call, Specialization } from '../../types/operations'
import { historyCallerName, useOperatorWorkspace, type OfferPreview, type OperatorCall, type OperatorCustomer, type OperatorQueueEntry, type OperatorWorkspace } from './data'
import { useBrowserCallAudio } from './BrowserCallAudio'
import styles from './OperatorDesk.module.css'

const tabs = [
  ['context', 'Контекст', Sparkles], ['history', 'История', History], ['notes', 'Заметки', FileText],
] as const

type Action = { path: string; body?: object }
type Assignment = OperatorWorkspace['assignment']

function callerName(call?: { customer_name: string | null; caller_phone_masked?: string | null }) {
  return call?.customer_name || call?.caller_phone_masked || 'Абонент'
}

function queueCategory(entry: OperatorQueueEntry) {
  return (entry.category && (specializationLabels[entry.category as Specialization] ?? entry.category))
    || callDepartments[entry.department] || entry.department
}

function timerLabel(seconds: number) {
  const minutes = Math.floor(seconds / 60)
  return String(minutes).padStart(2, '0') + ':' + String(seconds % 60).padStart(2, '0')
}

function Elapsed({ since }: { since: string }) {
  const [now, setNow] = useState(Date.now)
  useEffect(() => {
    const interval = window.setInterval(() => setNow(Date.now()), 1000)
    return () => window.clearInterval(interval)
  }, [])
  const seconds = Math.max(0, Math.floor((now - Date.parse(since)) / 1000))
  return Number.isFinite(seconds) ? timerLabel(seconds) : '—'
}

function CallBanner({ call, offer, brief, assignment, waitingCalls, voiceAvailable, pending, error, transfer, changeTransfer, departmentOptions, runAction, acceptCall, reconnectAudio, browserAudio, browserAudioConnecting, browserAudioConnected, openCurrent }: {
  call?: Call
  offer?: OperatorQueueEntry
  brief?: Pick<OperatorCall, 'handoff' | 'crm_checks'>
  assignment: Assignment
  waitingCalls: number
  voiceAvailable: boolean
  pending: boolean
  error: Error | null
  transfer: string
  changeTransfer: (value: string) => void
  departmentOptions: { code: string; name: string }[]
  runAction: (action: Action) => void
  acceptCall: () => void
  reconnectAudio: () => void
  browserAudio: boolean
  browserAudioConnecting: boolean
  browserAudioConnected: boolean
  openCurrent?: () => void
}) {
  const { microphone } = useBrowserCallAudio()
  const [testOpen, setTestOpen] = useState(false)
  const testDialog = useRef<HTMLDialogElement>(null)
  const checkingMicrophone = microphone?.status === 'checking'
  useEffect(() => { if (assignment) setTestOpen(false) }, [assignment])
  const offered = assignment?.state === 'offered'
  const connected = assignment?.state === 'connected' && (!browserAudio || browserAudioConnected)
  const connecting = assignment?.state === 'accepted' || (assignment?.state === 'connected' && !connected)
  const path = 'assignments/' + encodeURIComponent(assignment?.id ?? '')
  const disabled = pending || browserAudioConnecting || checkingMicrophone || !voiceAvailable
  const department = call?.department ? callDepartments[call.department] ?? call.department : 'Отдел уточняется'
  const status = offered ? 'Входящий звонок' : connecting ? 'Подключение к звонку' : connected ? 'Активный разговор'
    : call ? callStatuses[call.status] : 'Ожидание'
  const title = call || offer ? callerName(call ?? offer) : 'Готовность к звонку'
  const description = offer ? queueCategory(offer)
    : call ? [department, call.account_number && 'Счёт ' + call.account_number].filter(Boolean).join(' · ')
    : waitingCalls > 0 ? 'Звонок ожидает назначения. Предложение появится здесь.'
      : 'Назначенный системой звонок появится здесь'
  const otherDepartments = departmentOptions.filter(row => row.code !== call?.department)
  const handoff = brief?.handoff
  const reason = offer?.reason || handoff?.summary || (openCurrent ? call?.summary : undefined)
  const report = handoff?.customer_report === reason ? undefined : handoff?.customer_report
  const facts = brief?.crm_checks.length ? brief.crm_checks : handoff?.verified_facts
  const checks = [...(facts?.map(fact => fact.text) ?? []), ...(handoff?.actions_taken ?? [])]

  function control(action: 'hold' | 'resume' | 'end') {
    runAction({ path: path + '/control', body: { action, event_id: crypto.randomUUID() } })
  }

  return <section className={'panel ' + styles.banner} aria-label="Текущий звонок">
    <div className={styles.bannerMain}>
      <span className={'icon-chip ' + styles.phoneIcon} aria-hidden="true"><Phone size={23} /></span>
      <div className={styles.bannerCopy}>
        <span role="status">{status}</span>
        <h2>{title}</h2>
        {description && <p>{description}</p>}
      </div>
    </div>
    <div className={styles.bannerTools}>
      {assignment && <span className={styles.elapsed}>
        <Clock3 size={15} aria-hidden="true" />{connected ? 'Разговор' : connecting ? 'Подключение' : 'Ожидание'}
        <strong><Elapsed since={assignment.connected_at || offer?.queued_at || assignment.offered_at} /></strong>
      </span>}
      {!assignment && call?.ended_at && call.duration_seconds != null && <span className={styles.elapsed}>
        <Clock3 size={15} aria-hidden="true" />Длительность <strong>{formatDuration(call.duration_seconds)}</strong>
      </span>}
      {!assignment && <>
        <Button onClick={() => { testDialog.current?.showModal(); setTestOpen(true) }} aria-haspopup="dialog">
          Проверить микрофон
        </Button>
        <dialog ref={testDialog} className={'panel ' + styles.audioTest} aria-labelledby="desk-microphone-title" onClose={() => setTestOpen(false)}>
          <header className={styles.audioTestHeading}>
            <h2 id="desk-microphone-title">Проверка микрофона</h2>
            <form method="dialog"><Button type="submit" variant="ghost" className="icon-button" aria-label="Закрыть"><X size={19} aria-hidden="true" /></Button></form>
          </header>
          {testOpen && <MicrophoneTest dialog />}
        </dialog>
      </>}
      {offered && <div className={styles.controls}>
        <Button onClick={() => runAction({ path: path + '/decline' })} disabled={disabled}>Пропустить</Button>
        <Button variant="primary" onClick={acceptCall} disabled={disabled}>
          <Phone size={16} aria-hidden="true" />Принять звонок
        </Button>
      </div>}
      {connecting && browserAudio && !browserAudioConnected && !browserAudioConnecting &&
        <Button onClick={reconnectAudio} disabled={disabled}>Подключить звук</Button>}
      {assignment?.state === 'connected' && <div className={styles.controls}>
        {!browserAudio && <>
          <Button disabled={disabled} onClick={() => control('hold')}>Удержание</Button>
          <Button disabled={disabled} onClick={() => control('resume')}>Возобновить</Button>
        </>}
        {!browserAudio && otherDepartments.length > 0 && <>
          <select className="field" aria-label="Отдел для перевода звонка" value={transfer} onChange={event => changeTransfer(event.target.value)}>
            <option value="">Отдел для перевода</option>
            {otherDepartments.map(row => <option key={row.code} value={row.code}>{row.name}</option>)}
          </select>
          <Button disabled={!transfer || disabled} onClick={() => runAction({
            path: path + '/control', body: { action: 'transfer', department: transfer, event_id: crypto.randomUUID() },
          })}>Перевести</Button>
        </>}
        <Button className={styles.endCall} disabled={disabled} onClick={() => control('end')}>
          <PhoneOff size={16} aria-hidden="true" />Завершить
        </Button>
      </div>}
      {openCurrent && <Button onClick={openCurrent}>Открыть текущий звонок</Button>}
      {!voiceAvailable && <p className={styles.voiceStatus}><VolumeX size={15} aria-hidden="true" />Голосовые функции недоступны</p>}
      {offered && browserAudio && (checkingMicrophone || browserAudioConnecting) && <p className="inline-empty" role="status">
        Проверяем микрофон и готовим звук
      </p>}
      {connecting && (!browserAudio || browserAudioConnecting) && <p className="inline-empty" role="status">
        {browserAudio ? 'Подключаем звук' : 'Ожидаем подтверждение Voice'}
      </p>}
    </div>
    {reason && <div className={styles.bannerSummary}>
      <strong>Причина звонка</strong>
      <p>{reason}</p>
      {report && <p>{report}</p>}
      {checks.length > 0 && <p><strong>Уже проверено</strong> · {checks.join(' · ')}</p>}
      {handoff?.open_question && <p><strong>Следующий шаг</strong> · {handoff.open_question}</p>}
    </div>}
    {(error || (browserAudio && microphone?.error)) && <p className={'alert ' + styles.bannerError} role="alert">
      {error?.message ?? microphone?.error}
    </p>}
  </section>
}

function CallSummary({ call, queueEntry, preview, detail, expanded, pending, runAction }: {
  call?: Call; queueEntry?: OperatorQueueEntry; preview?: OfferPreview; detail?: OperatorCall
  expanded: boolean; pending: boolean; runAction: (action: Action) => void
}) {
  const handoff = preview ?? detail?.handoff
  const summary = handoff?.summary || call?.summary || queueEntry?.summary || 'Сводки пока нет'
  const facts = preview?.verified_facts ?? (detail?.crm_checks.length ? detail.crm_checks : detail?.handoff?.verified_facts ?? []).map(fact => fact.text)
  const extra = [
    ['Выполненные действия', handoff?.actions_taken?.join(' · ')],
    ['Возможные причины', handoff?.assumptions?.join(' · ')],
    ['Следующий шаг', handoff?.open_question],
    ['Дополнительные вопросы', handoff?.secondary_questions.join(' · ')],
  ]
  const summaryBody = <>
    <p>{summary}</p>
    {[preview?.customer_request ?? queueEntry?.reason, handoff?.customer_report]
      .filter((text, index, texts) => text && text !== summary && texts.indexOf(text) === index)
      .map(text => <small key={text}>{text}</small>)}
  </>

  return <>
    <section className={styles.summary} aria-labelledby="desk-ai-summary">
      <h2 id="desk-ai-summary"><Sparkles size={18} aria-hidden="true" />Сводка ИИ</h2>
      {expanded ? summaryBody : <details><summary>Показать сводку</summary>{summaryBody}</details>}
    </section>
    {facts.length > 0 && <section className={styles.facts} aria-labelledby="desk-verified-facts">
      <h3 id="desk-verified-facts">Уже проверено</h3>
      <ul>{facts.map((fact, index) => <li key={index}>
        <CheckCircle2 size={16} aria-hidden="true" />{fact}
      </li>)}</ul>
    </section>}
    {extra.some(([, value]) => value) && <dl className={styles.extra}>
      {extra.map(([label, value]) => value && <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}
    </dl>}
    {call && detail && <div className={styles.footer}>
      {call.ended_at && <p className={styles.result}><strong>Результат</strong> · {outcomes[call.outcome]}</p>}
      <div className={styles.footerActions}>
        {detail.tickets.map(ticket => <Button asChild key={ticket.id}>
          <Link to={'/operator/tickets/' + encodeURIComponent(ticket.id)}><FileText size={16} aria-hidden="true" />Открыть обращение</Link>
        </Button>)}
        <Transcript call={detail} />
      </div>
      {call.ended_at && call.summary && (detail.summary_reviewed_at
        ? <StatusBadge tone="success">Сводка подтверждена</StatusBadge>
        : <Button disabled={pending} onClick={() => runAction({ path: 'calls/' + encodeURIComponent(call.id) + '/confirm-summary' })}>Подтвердить сводку</Button>)}
    </div>}
  </>
}

function cleanHistoryText(value?: string | null) {
  return value?.replace(/[\p{Cc}\p{Cf}\uFFFD]/gu, ' ').replace(/\s+/gu, ' ').trim()
}

function useOperatorCall(callId: string | null | undefined, enabled: boolean, scope: string = 'history') {
  return useQuery({
    queryKey: ['operator', 'calls', callId, scope],
    queryFn: ({ signal }) => api<OperatorCall>('/api/v1/operator/calls/' + encodeURIComponent(callId!), { signal }),
    enabled: Boolean(callId && enabled),
    retry: false,
  })
}

export function OperatorDesk() {
  const [params, setParams] = useSearchParams()
  const [listChoice, setListTab] = useState<'queue' | 'history'>()
  const [search, setSearch] = useState('')
  const [tab, setTab] = useState<'context' | 'history' | 'notes'>('context')
  const [accountChoice, chooseAccount] = useState<{ callId: string; number: string }>()
  const [text, setText] = useState('')
  const [transfer, setTransfer] = useState<{ callId?: string; department: string }>({ department: '' })
  const workspace = useOperatorWorkspace()
  const audio = useBrowserCallAudio()
  const { query: prefs } = usePreferences()
  const client = useQueryClient()
  const data = workspace.data
  const selected = params.get('call') || data?.call_id
  const currentAssignment = data?.assignment ?? null
  const browserAudio = data?.browser_audio_available === true
  const currentAudio = audio.state?.assignmentId === currentAssignment?.id ? audio.state : null
  const audioError = currentAudio?.error
  const audioConnecting = currentAudio?.status === 'preparing' || currentAudio?.status === 'connecting'
  const currentCall = data?.calls.find(call => call.id === data.call_id)
  const currentOffer = data?.queue.find(entry => entry.state === 'offered' && entry.call_id === data.call_id)
  const queueEntry = data?.queue.find(entry => entry.call_id === selected)
  const currentIsSelected = Boolean(selected && selected === currentAssignment?.call_id)
  const assignmentId = currentIsSelected && currentOffer ? currentAssignment?.id : undefined
  const offer = useQuery({
    queryKey: ['operator', 'offer-preview', assignmentId],
    queryFn: ({ signal }) => api<OfferPreview>('/api/v1/operator/assignments/' + encodeURIComponent(assignmentId!) + '/preview', { signal }),
    enabled: Boolean(assignmentId),
    retry: false,
  })
  const fullCall = currentCall?.id === selected ? currentCall : data?.history.find(call => call.id === selected)
  const canLoadDetail = Boolean(data && selected && !queueEntry && (!currentIsSelected || fullCall))
  const detailScope = (currentIsSelected ? currentAssignment?.id : undefined) ?? (fullCall ? 'history' : 'lookup')
  const detailQuery = useOperatorCall(selected, canLoadDetail, detailScope)
  const detail = canLoadDetail && !detailQuery.isError && (fullCall || !detailQuery.isFetching) ? detailQuery.data : undefined
  const currentDetail = useOperatorCall(
    currentAssignment?.call_id,
    Boolean(currentCall && !currentIsSelected),
    currentAssignment?.id,
  )
  const brief = !currentCall || (currentIsSelected && tab === 'context')
    ? undefined
    : currentIsSelected ? detail : currentDetail.data
  const call = currentIsSelected ? fullCall ?? detail : detail ?? fullCall
  const customerId = call?.customer_id
  const customer = useQuery({
    queryKey: ['operator', 'customers', customerId],
    queryFn: ({ signal }) => api<OperatorCustomer>('/api/v1/operator/customers/' + encodeURIComponent(customerId!), { signal }),
    enabled: Boolean(customerId),
  })
  const voiceDepartments = useQuery({
    queryKey: ['operator', 'departments'],
    queryFn: ({ signal }) => api<{ code: string; name: string }[]>('/api/v1/operator/departments', { signal }),
    enabled: currentAssignment?.state === 'connected' && data?.voice_available === true && !browserAudio,
  })
  const refresh = () => client.invalidateQueries({ queryKey: ['operator'] })
  const action = useMutation({
    mutationFn: ({ path, body }: Action) => api('/api/v1/operator/' + path, { method: 'POST', body: body ? JSON.stringify(body) : undefined }),
    onSettled: refresh,
  })
  const pendingNote = useRef<{ callId: string; text: string; eventId: string } | null>(null)
  const note = useMutation({
    mutationFn: ({ callId, text, eventId }: NonNullable<typeof pendingNote.current>) => api('/api/v1/operator/calls/' + encodeURIComponent(callId) + '/notes', {
      method: 'POST', body: JSON.stringify({ text, event_id: eventId }),
    }),
    onSuccess: (_result, saved) => {
      if (pendingNote.current === saved) {
        pendingNote.current = null
        setText(current => current.trim() === saved.text ? '' : current)
      }
      void refresh()
    },
  })

  const accounts = customerId ? customer.data?.accounts : undefined
  const preferredAccount = accountChoice?.callId === call?.id ? accountChoice?.number : undefined
  const confirmedAccount = currentIsSelected ? data?.current_account : undefined
  const account = accounts?.find(item => item.number === preferredAccount)
    ?? confirmedAccount ?? accounts?.find(item => item.number === call?.account_number)
  const inHistory = data?.history.some(item => item.id === selected)
  const listTab = listChoice ?? (inHistory ? 'history' : 'queue')
  const showHistory = listTab === 'history'
  const items = showHistory ? (data?.history ?? []).map(item => ({
    id: item.id, name: historyCallerName(item), customerName: null,
    description: item.summary || callStatuses[item.status], startedAt: undefined, duration: item.duration_seconds,
    searchable: [item.summary, item.account_number, item.caller_phone_masked],
  })) : [
    ...(currentCall ? [{
      id: currentCall.id, name: callerName(currentCall), customerName: currentCall.customer_name,
      description: currentCall.summary || callStatuses[currentCall.status],
      startedAt: currentAssignment?.offered_at || currentCall.started_at, duration: null,
      searchable: [currentCall.customer_name, currentCall.summary, currentCall.account_number, currentCall.caller_phone_masked],
    }] : []),
    ...(data?.queue ?? []).map(entry => {
      const category = queueCategory(entry)
      const description = [category, entry.reason, entry.summary === entry.reason ? null : entry.summary].filter(Boolean).join(' · ')
      return {
        id: entry.call_id, name: callerName(entry), customerName: entry.customer_name,
        description, startedAt: entry.queued_at, duration: null,
        searchable: [entry.customer_name, category, entry.reason, entry.summary],
      }
    }),
  ]
  const term = search.trim().toLocaleLowerCase('ru')
  const visible = items.filter(item => !term || item.searchable.some(value => value?.toLocaleLowerCase('ru').includes(term)))
  const history = data?.history.filter(item => item.id !== selected && item.customer_id && item.customer_id === call?.customer_id) ?? []
  const tickets = customerId ? customer.data?.tickets ?? [] : []
  const currentId = currentCall?.id ?? currentOffer?.call_id
  const identity = call ?? queueEntry

  function selectCall(id: string) {
    chooseAccount(undefined)
    setTab('context')
    setText('')
    note.reset()
    setParams({ call: id }, { replace: true })
  }

  function acceptCall() {
    if (!currentAssignment) return
    const accept = { path: 'assignments/' + encodeURIComponent(currentAssignment.id) + '/accept' }
    if (browserAudio) {
      action.reset()
      void audio.connect(currentAssignment.id, () => action.mutateAsync(accept))
    } else {
      action.mutate(accept)
    }
  }

  function reconnectAudio() {
    if (!currentAssignment) return
    action.reset()
    void audio.connect(currentAssignment.id)
  }

  function saveNote(event: FormEvent) {
    event.preventDefault()
    const message = text.trim()
    if (!selected || !message || note.isPending) return
    if (pendingNote.current?.callId !== selected || pendingNote.current.text !== message) {
      pendingNote.current = { callId: selected, text: message, eventId: crypto.randomUUID() }
    }
    note.mutate(pendingNote.current)
  }

  if (!data) return <PageState loading={workspace.isPending} error={workspace.error} retry={() => void workspace.refetch()} />

  return <div className={styles.frame}>
    <div className={'desk-grid ' + styles.grid}>
      <section className={'panel desk-list ' + styles.callsPanel} aria-labelledby="desk-calls-heading">
        <h2 id="desk-calls-heading">Звонки <span className={styles.count} aria-label={formatNumber(data.waiting_calls) + ' звонков в очереди отдела'}>{formatNumber(data.waiting_calls)}</span></h2>
        <div className={'segmented ' + styles.listTabs} role="group" aria-label="Списки звонков">
          <button aria-pressed={listTab === 'queue'} onClick={() => setListTab('queue')}>Очередь <span aria-hidden="true">· {formatNumber(data.waiting_calls)}</span></button>
          <button aria-pressed={listTab === 'history'} onClick={() => setListTab('history')}>История</button>
        </div>
        <label className="desk-search">
          <Search size={17} aria-hidden="true" />
          <input className="field" type="search" placeholder="Поиск по звонкам" aria-label="Поиск по звонкам" value={search} onChange={event => setSearch(event.target.value)} />
        </label>
        {visible.length > 0 ? <div className={'desk-calls ' + styles.calls}>
          {visible.map(item => <button key={item.id} aria-pressed={selected === item.id} onClick={() => selectCall(item.id)}>
            <span className="avatar" aria-hidden="true">{item.customerName ? initials(item.customerName) : <Phone size={16} />}</span>
            <span><strong>{item.name}</strong><small className={styles.callSnippet} title={showHistory ? undefined : item.description}>{item.description}</small></span>
            <small className={styles.callTime}>{item.startedAt
              ? <Elapsed since={item.startedAt} />
              : item.duration != null && <span aria-label={'Длительность ' + formatDuration(item.duration)}>{timerLabel(item.duration)}</span>}</small>
          </button>)}
        </div> : <p className={'inline-empty ' + styles.listEmpty}>
          {term ? 'Звонки не найдены' : listTab === 'history' ? 'История звонков пуста'
            : data.waiting_calls > 0 ? 'Есть звонки, ожидающие назначения' : 'Назначенных звонков пока нет'}
        </p>}
      </section>

      <CallBanner call={currentCall} offer={currentOffer} brief={brief} assignment={currentAssignment} waitingCalls={data.waiting_calls} voiceAvailable={data.voice_available}
        pending={action.isPending} error={audioError ? new Error(audioError) : action.error}
        acceptCall={acceptCall} reconnectAudio={reconnectAudio} browserAudio={browserAudio}
        browserAudioConnected={currentAudio?.status === 'connected'} browserAudioConnecting={audioConnecting}
        transfer={transfer.callId === currentCall?.id ? transfer.department : ''}
        changeTransfer={department => setTransfer({ callId: currentCall?.id, department })}
        departmentOptions={voiceDepartments.data ?? []} runAction={action.mutate}
        openCurrent={currentId && currentId !== selected ? () => {
          setListTab('queue')
          selectCall(currentId)
        } : undefined} />

      <section className={'panel ' + styles.context} aria-label="Контекст звонка">
        <div className={'desk-tabs ' + styles.contextTabs} role="group" aria-label="Разделы звонка">
          {tabs.map(([key, title, Icon]) => <button key={key} onClick={() => setTab(key)} aria-pressed={tab === key}>
            <Icon size={17} aria-hidden="true" />{title}
          </button>)}
        </div>
        <div className={styles.contextBody}>
          {tab === 'context' && <>
            {identity ? <CallSummary key={selected} call={call} queueEntry={queueEntry} preview={assignmentId && !offer.isError ? offer.data : undefined} detail={detail}
              expanded={Boolean(currentAssignment && currentIsSelected) || prefs.data?.summary_expanded !== false} pending={action.isPending} runAction={action.mutate} />
              : !selected && <p className="inline-empty">Контекст появится после выбора звонка</p>}
            {((canLoadDetail && detailQuery.isPending) || (assignmentId && offer.isPending)) && <p className="inline-empty" role="status">Загрузка контекста…</p>}
            {canLoadDetail && detailQuery.isError && <p className="alert" role="alert">{detailQuery.error.message}</p>}
            {assignmentId && offer.isError && <p className="alert" role="alert">{offer.error.message}</p>}
          </>}
          {tab === 'history' && (history.length || tickets.length ? <ul className={styles.history}>
            {history.map(item => <li key={item.id}>
              <button className="text-link" onClick={() => selectCall(item.id)}>{cleanHistoryText(item.summary) || callStatuses[item.status]}</button>
              <small>{formatDate(item.started_at)}</small>
            </li>)}
            {tickets.map(ticket => <li key={ticket.id}>
              <Link className="text-link" to={'/operator/tickets/' + encodeURIComponent(ticket.id)}>{cleanHistoryText(ticket.title)}</Link>
              <small>{formatDate(ticket.created_at)}</small>
            </li>)}
          </ul> : <p className="inline-empty">Доступных предыдущих звонков и обращений нет</p>)}
          {tab === 'notes' && (detail ? <>
            {detail.notes.length > 0 && <ul className="timeline">
              {detail.notes.map(item => <li key={item.id}>{item.text}<small>{formatDate(item.created_at)}</small></li>)}
            </ul>}
            <form className={'note-form ' + styles.notes} onSubmit={saveNote}>
              <label>Рабочая заметка<textarea className="field" rows={3} maxLength={4000} value={text} onChange={event => setText(event.target.value)} /></label>
              <Button variant="primary" type="submit" disabled={note.isPending || !text.trim()}>Сохранить заметку</Button>
              {note.isError && <p role="alert" className="alert">{note.error.message}</p>}
            </form>
          </> : <p className="inline-empty">Выберите доступный звонок</p>)}
        </div>
      </section>

      <aside className={'panel content-panel ' + styles.customer} aria-labelledby="desk-customer-heading">
        <h2 id="desk-customer-heading"><UserRound size={20} aria-hidden="true" />Данные клиента</h2>
        {identity ? <>
          <div className={'desk-identity ' + styles.identity}>
            <span className="avatar" aria-hidden="true">{identity.customer_name ? initials(identity.customer_name) : <UserRound size={19} />}</span>
            <div>
              <strong>{callerName(identity)}</strong>
              <small>{queueEntry ? queueCategory(queueEntry) : call?.account_number ? 'Лицевой счёт ' + call.account_number : 'Счёт не определён'}</small>
              {customerId && customer.data?.phone && <small>{customer.data.phone}</small>}
            </div>
          </div>
          {call && accounts && accounts.length > 1 && <select className={'field ' + styles.accountSelect} aria-label="Лицевой счёт" value={account?.number ?? ''} onChange={event => chooseAccount({ callId: call.id, number: event.target.value })}>
            {!account && <option value="" disabled>Выберите лицевой счёт</option>}
            {accounts.map(item => <option key={item.number} value={item.number}>{item.number}</option>)}
          </select>}
          {account && <>
            <dl className={styles.account}>
              <div><dt><Wallet size={17} aria-hidden="true" />Баланс</dt><dd className={account.balance_kopecks >= 0 ? styles.positive : undefined}>{formatMoney(account.balance_kopecks)}</dd></div>
              <div><dt><Layers3 size={17} aria-hidden="true" />Тариф</dt><dd>{account.tariff_name}</dd></div>
              <div><dt><Gauge size={17} aria-hidden="true" />Скорость</dt><dd>{account.speed_mbps} Мбит/с</dd></div>
              <div><dt><Wifi size={17} aria-hidden="true" />Услуга</dt><dd><StatusBadge tone={account.service_status === 'active' ? 'success' : 'warning'}>{serviceStatuses[account.service_status]}</StatusBadge></dd></div>
              <div><dt>Адрес</dt><dd>{account.address}</dd></div>
            </dl>
            {account.active_incidents.map(incident => <div className={'desk-incident ' + styles.incident} key={incident.id}>
              <AlertTriangle size={18} aria-hidden="true" />
              <div><strong>Сетевой инцидент</strong><p>{cleanHistoryText(incident.title)}</p></div>
            </div>)}
          </>}
          {customerId && customer.isFetching && !account && <p className="inline-empty" role="status">Загрузка счёта…</p>}
          {customerId && customer.isError && !customer.data && !account && <p className="alert" role="alert">{customer.error.message}</p>}
          {queueEntry && <p className="inline-empty">Данные счёта будут доступны после принятия звонка</p>}
          {customerId && <Button className="customer-open" asChild>
            <Link to={'/operator/customers/' + encodeURIComponent(customerId)}><UserRound size={16} aria-hidden="true" />Открыть профиль клиента <ArrowUpRight size={16} aria-hidden="true" /></Link>
          </Button>}
        </> : <p className="inline-empty">Выберите звонок, чтобы открыть клиентский контекст</p>}
      </aside>
    </div>
  </div>
}
