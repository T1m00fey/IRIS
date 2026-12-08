import { Navigate } from 'react-router'

export { SettingsPage } from '../features/settings/SettingsPage'

export function ProfilePage() {
  return <Navigate to="/settings?section=account" replace />
}
