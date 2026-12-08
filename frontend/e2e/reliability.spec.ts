import { expect, test } from '@playwright/test'

test('operator sees offline and polling states and recovers the live stream', async ({ page, context }) => {
  const login = await context.request.post('/api/v1/auth/login', {
    data: { username: 'operator', password: 'iris-operator' },
  })
  expect(login.ok()).toBeTruthy()
  await page.goto('/workspace')
  const status = page.getByRole('banner').locator('.connection')
  await expect(status).toHaveText('В реальном времени')

  await context.setOffline(true)
  await expect(status).toHaveText('Нет интернета')
  const isEvents = (url: URL) => url.pathname === '/api/v1/operator/events'
  await page.route(isEvents, route => route.abort('connectionreset'))
  await context.setOffline(false)
  await expect(status).toHaveText('Данные обновляются с задержкой')
  const snapshot = page.waitForResponse(response => response.url().endsWith('/api/v1/operator/workspace') && response.ok())
  await snapshot

  await page.unroute(isEvents)
  await expect(status).toHaveText('В реальном времени', { timeout: 15000 })
})
