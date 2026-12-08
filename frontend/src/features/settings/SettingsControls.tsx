import { useId, type ReactNode } from 'react'
import type { LucideIcon } from 'lucide-react'

export function SettingsSection({ id, title, icon: Icon, children }: {
  id: string
  title: string
  icon: LucideIcon
  children: ReactNode
}) {
  const sectionId = 'settings-' + id
  const headingId = sectionId + '-heading'
  return <section id={sectionId} className="panel iris-settings-section" aria-labelledby={headingId}>
    <div className="iris-settings-heading">
      <span className="iris-settings-icon"><Icon size={24} aria-hidden="true" /></span>
      <h2 id={headingId}>{title}</h2>
    </div>
    {children}
  </section>
}

export function SettingRow({ title, description, descriptionId, icon: Icon, children }: {
  title: string
  description?: string
  descriptionId?: string
  icon?: LucideIcon
  children?: ReactNode
}) {
  return <div className="iris-settings-row">
    {Icon && <Icon size={19} className="iris-settings-row-icon" aria-hidden="true" />}
    <div className="iris-settings-row-copy">
      <strong>{title}</strong>
      {description && <small id={descriptionId}>{description}</small>}
    </div>
    {children}
  </div>
}

export function SettingSwitch({ title, description, checked, disabled, onChange }: {
  title: string
  description?: string
  checked: boolean
  disabled: boolean
  onChange: (value: boolean) => void
}) {
  const descriptionId = useId()
  return <SettingRow title={title} description={description} descriptionId={descriptionId}>
    <button type="button" className="iris-settings-switch" role="switch" aria-label={title}
      aria-describedby={description ? descriptionId : undefined} aria-checked={checked} disabled={disabled} onClick={() => onChange(!checked)}>
      <span />
    </button>
  </SettingRow>
}
