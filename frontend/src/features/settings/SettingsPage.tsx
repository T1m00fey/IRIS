import { useEffect } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Bell, Building2, Headphones, ListOrdered, Monitor, UserRound } from 'lucide-react'
import { Link, useSearchParams } from 'react-router'
import { api } from '../../api/client'
import { usePreferences, useUser } from '../../app/session'
import { PageHeading } from '../../components/PageHeading'
import { PageState } from '../../components/PageState'
import { initials } from '../crm/CrmElements'
import { OperatorProfileDetails } from '../../workspaces/operator/OperatorPages'
import { AudioSettings } from './AudioSettings'
import { SettingRow, SettingSwitch, SettingsSection } from './SettingsControls'
import './settings.css'

interface ContactCenterOverview {
  enabled: boolean
  departments: { code: string; name: string }[]
}

export function SettingsPage() {
  const user = useUser()
  const { query, update } = usePreferences()
  const [params] = useSearchParams()
  const linkedSection = params.get('section')
  const manager = user.role === 'manager'
  const settings = query.data
  const contactCenter = useQuery({
    queryKey: ['manager', 'settings', 'contact-center', user.id],
    queryFn: ({ signal }) => api<ContactCenterOverview>('/api/v1/manager/contact-center?limit=1', { signal }),
    enabled: manager,
  })
  const sectionsLoading = query.isPending || (manager && contactCenter.isPending)

  useEffect(() => {
    if (!linkedSection || sectionsLoading) return
    document.getElementById('settings-' + linkedSection)?.scrollIntoView()
  }, [linkedSection, sectionsLoading])

  const workspaceFeedback = update.variables?.summary_expanded !== undefined
  const feedback = <>
    {update.isError && <p className="alert iris-settings-note" role="alert">Не удалось сохранить настройки. {update.error.message}</p>}
    {update.isPending && <p className="iris-settings-note muted" role="status">Сохранение…</p>}
    {update.isSuccess && <p className="success iris-settings-note" role="status">Настройки сохранены</p>}
  </>
  const preferencesState = <PageState loading={query.isPending} error={query.error} retry={() => void query.refetch()} />
  const notifications = <SettingsSection id="notifications" title="Уведомления" icon={Bell}>
    <p className="iris-settings-note muted">Браузерные и звуковые оповещения пока недоступны. Выбор сохраняется.</p>
    {settings ? <>
      <SettingSwitch title="Уведомления рабочего стола" checked={settings.desktop_notifications} disabled={update.isPending}
        onChange={desktop_notifications => update.mutate({ desktop_notifications })} />
      <SettingSwitch title="Звуковые уведомления" checked={settings.sound_notifications} disabled={update.isPending}
        onChange={sound_notifications => update.mutate({ sound_notifications })} />
    </> : manager && preferencesState}
    {!workspaceFeedback && feedback}
  </SettingsSection>

  return <>
    <PageHeading title="Настройки" />
    <div className="iris-settings">
      <div className="iris-settings-column">
        {manager ? <>
          <SettingsSection id="company" title="Компания" icon={Building2}>
            <SettingRow title="Организация"><span className="iris-settings-value">{user.company || 'Не указана'}</span></SettingRow>
          </SettingsSection>
          <SettingsSection id="contact-center" title="Контакт-центр" icon={Headphones}>
            {contactCenter.data ? <>
              <SettingRow title="Распределение звонков"><span className="iris-settings-value">{contactCenter.data.enabled ? 'Включено' : 'Отключено'}</span></SettingRow>
              <SettingRow title="Отделы" description={contactCenter.data.departments.map(department => department.name).join(' · ') || 'Нет активных отделов'} />
              <Link className="text-link iris-settings-link" to="/manager/contact-center">Открыть контакт-центр</Link>
            </> : <PageState loading={contactCenter.isPending} error={contactCenter.error} retry={() => void contactCenter.refetch()} />}
          </SettingsSection>
          <SettingsSection id="queues" title="Очереди и регламенты" icon={ListOrdered}>
            <p className="iris-settings-note muted">Регламенты контакт-центра задаёт администратор.</p>
            <Link className="text-link iris-settings-link" to="/tickets?status=queued&sort=queue">Открыть очередь обращений</Link>
          </SettingsSection>
        </> : <>
          <SettingsSection id="workspace" title="Рабочее место" icon={Monitor}>
            {settings ? <SettingSwitch title="Раскрывать сводку ИИ" checked={settings.summary_expanded} disabled={update.isPending}
              onChange={summary_expanded => update.mutate({ summary_expanded })} /> : preferencesState}
            {workspaceFeedback && feedback}
          </SettingsSection>
          <AudioSettings />
          {notifications}
        </>}
      </div>
      <div className="iris-settings-column">
        {manager && notifications}
        <SettingsSection id="account" title="Аккаунт" icon={UserRound}>
          <div className="iris-account-identity">
            <span className="avatar" aria-hidden="true">{initials(user.full_name)}</span>
            <div><strong>{user.full_name}</strong><small>{manager ? 'Руководитель' : 'Оператор'}</small></div>
          </div>
          <dl className="iris-settings-account iris-account-details">
            <div><dt>Имя пользователя</dt><dd>{user.username}</dd></div>
            {user.company && <div><dt>Организация</dt><dd>{user.company}</dd></div>}
          </dl>
          {!manager && <OperatorProfileDetails />}
        </SettingsSection>
      </div>
    </div>
  </>
}
