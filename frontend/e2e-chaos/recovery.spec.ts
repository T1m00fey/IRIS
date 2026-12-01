import { randomUUID } from 'node:crypto'
import { expect, test, type APIRequestContext, type Page } from '@playwright/test'

const token = process.env.IRIS_E2E_VOICE_TOKEN
const notesPath = '/api/v1/customers/customer_100042/notes'

async function login(page: Page, role: 'manager' | 'operator', destination: string) {
  await page.goto(destination)
  await page.getByLabel('Имя пользователя').fill(role)
  await page.getByLabel('Пароль').fill('iris-' + role)
  await page.getByRole('button', { name: 'Войти' }).click()
  await expect(page).toHaveURL(url => url.pathname === destination)
}

async function voice(request: APIRequestContext, path: string, data?: object) {
  const response = await request.post('/api/v1/voice' + path, { data, headers: { Authorization: 'Bearer ' + token } })
  expect(response.ok(), path + ': ' + await response.text()).toBeTruthy()
  return response.json()
}

test('SSE outage falls back to polling and reconnects after a reload', async ({ page, context }) => {
  const stream = '**/api/v1/operator/events'
  await page.route(stream, route => route.abort('internetdisconnected'))
  await login(page, 'operator', '/workspace')
  const banner = page.getByRole('banner')
  await expect(banner.getByText('Резервное обновление')).toBeVisible()
  const status = page.getByRole('combobox', { name: 'Рабочий статус' })
  const initial = await status.inputValue()
  const next = initial === 'available' ? 'paused' : 'available'
  const changed = await context.request.patch('/api/v1/operator/status', { data: { status: next } })
  expect(changed.ok(), await changed.text()).toBeTruthy()
  await expect(status).toHaveValue(next)

  await page.unroute(stream)
  await page.reload()
  await expect(banner.getByText('В реальном времени')).toBeVisible()
  await expect(status).toHaveValue(next)
})

test('active operator call survives a reload and releases the operator on finish', async ({ page, context }) => {
  await login(page, 'operator', '/workspace')
  const available = await context.request.patch('/api/v1/operator/status', { data: { status: 'available' } })
  expect(available.ok(), await available.text()).toBeTruthy()
  const call = await voice(context.request, '/calls', { provider_call_id: 'qa-browser-' + randomUUID() })
  const path = '/calls/' + call.id
  const banner = page.getByRole('region', { name: 'Текущий звонок' })
  try {
    await voice(context.request, path + '/connected')
    await voice(context.request, path + '/handoff', { event_id: 'handoff', department: 'technical_support' })
    await expect(banner.getByText('Входящий звонок')).toBeVisible()
    const response = page.waitForResponse(reply => reply.url().endsWith('/accept'))
    await banner.getByRole('button', { name: 'Принять звонок' }).click()
    const accepted = await response
    expect(accepted.ok(), await accepted.text()).toBeTruthy()
    const assignment = await accepted.json()
    await voice(context.request, path + '/assignments/' + assignment.id + '/connected')
    await expect(banner.getByText('Активный разговор')).toBeVisible()
    await page.reload()
    await expect(banner.getByText('Активный разговор')).toBeVisible()
  } finally {
    await voice(context.request, path + '/finish', { status: 'completed', outcome: 'unresolved' })
  }
  await expect(page.getByRole('combobox', { name: 'Рабочий статус' })).toHaveValue('available')
})

test('a temporary session refresh failure keeps the operator workspace mounted', async ({ page }) => {
  await page.clock.install()
  await login(page, 'operator', '/workspace')
  const banner = page.getByRole('banner')
  await expect(banner.getByText('В реальном времени')).toBeVisible()
  await page.route('**/api/v1/auth/me', route => route.fulfill({ status: 503 }))
  const failure = page.waitForResponse(reply => reply.url().endsWith('/api/v1/auth/me') && reply.status() === 503)
  await page.clock.fastForward(61_000)
  await (await failure).finished()
  // Run the query notification and React update after the failed background request.
  await page.clock.runFor(500)
  await expect(banner, 'The authenticated workspace should remain visible when session refresh returns 503').toBeVisible()
  await page.unroute('**/api/v1/auth/me')
  await page.route('**/api/v1/auth/me', route => route.fulfill({ status: 401 }))
  const revoked = page.waitForResponse(reply => reply.url().endsWith('/api/v1/auth/me') && reply.status() === 401)
  await page.clock.fastForward(61_000)
  await (await revoked).finished()
  await page.clock.runFor(500)
  await expect(page).toHaveURL(new URL('/login', page.url()).href)
})

test('retry after a committed CRM note loses its response without duplicating the note', async ({ page, context }) => {
  await login(page, 'manager', '/customers/customer_100042')
  await page.getByRole('link', { name: 'Открыть заметки' }).click()
  const note = 'Synthetic lost response ' + randomUUID()
  const field = page.getByRole('textbox', { name: 'Новая заметка' })
  await expect(field).toBeVisible()
  let responseDropped = false
  await page.route('**' + notesPath, async route => {
    if (route.request().method() !== 'POST' || responseDropped) return route.continue()
    const persisted = await route.fetch()
    expect(persisted.status()).toBe(201)
    responseDropped = true
    await route.abort('connectionreset')
  })
  await field.fill(note)
  const save = page.getByRole('button', { name: 'Сохранить заметку' })
  await save.click()
  await expect(page.getByRole('region', { name: 'Заметки о клиенте' }).getByRole('alert')).toBeVisible()
  expect(responseDropped).toBe(true)
  await expect(field).toHaveValue(note)
  await save.click()
  await expect(page.getByText('Заметка сохранена')).toBeVisible()
  const result = await context.request.get(notesPath)
  expect(result.ok()).toBeTruthy()
  const notes: { text: string }[] = await result.json()
  expect(notes.filter(row => row.text === note)).toHaveLength(1)
})
