import { expect, test, type BrowserContext } from '@playwright/test'

type Role = 'manager' | 'operator'
const preferences = '/api/v1/auth/preferences'

test.skip(process.env.IRIS_E2E_WRITE !== '1', 'Use a demo SQLite database for settings writes')

async function login(context: BrowserContext, role: Role) {
  const response = await context.request.post('/api/v1/auth/login', { data: { username: role, password: 'iris-' + role } })
  expect(response.ok()).toBeTruthy()
}

test('operator settings persist, apply to the workspace and report failed saves', async ({ page, context }) => {
  await login(context, 'operator')
  const initial = await (await context.request.get(preferences)).json() as { summary_expanded: boolean; sidebar_collapsed: boolean }
  try {
    await page.goto('/settings')
    const main = page.getByRole('main')
    for (const name of ['Рабочее место', 'Аудиоустройства', 'Уведомления', 'Аккаунт']) {
      await expect(main.getByRole('region', { name, exact: true })).toBeVisible()
    }
    await expect(main.getByRole('heading', { name: 'Рабочий профиль' })).toBeVisible()
    await expect(main.getByRole('region', { name: 'Аккаунт' })).toContainText('Имя пользователя')
    await expect(main.getByRole('heading', { name: 'Права доступа', exact: true })).toHaveCount(0)
    await expect(main.getByRole('heading', { name: 'Компания', exact: true })).toHaveCount(0)
    await expect(main.getByRole('heading', { name: 'Оформление', exact: true })).toHaveCount(0)
    await expect(main.getByText(/Браузерные и звуковые оповещения пока недоступны/)).toBeVisible()
    await expect(main.getByRole('switch', { name: 'Звуковые уведомления' })).toBeVisible()
    const header = page.getByRole('banner')
    const toggle = header.getByRole('button', { name: initial.sidebar_collapsed ? 'Развернуть меню' : 'Свернуть меню' })
    await toggle.click()
    await expect(header.getByRole('button', { name: initial.sidebar_collapsed ? 'Свернуть меню' : 'Развернуть меню' })).toBeVisible()
    await expect(page.locator('.sidebar .sidebar-toggle')).toHaveCount(0)
    const summary = page.getByRole('switch', { name: 'Раскрывать сводку ИИ' })
    await expect(summary).toHaveAttribute('aria-checked', String(initial.summary_expanded))
    await summary.click()
    await expect(page.getByText('Настройки сохранены', { exact: true })).toBeVisible()
    await page.reload()
    await expect(summary).toHaveAttribute('aria-checked', String(!initial.summary_expanded))

    await page.route('**' + preferences, route => route.request().method() === 'PATCH'
      ? route.fulfill({ status: 503, json: { detail: 'Сервер временно недоступен' } }) : route.continue())
    await summary.click()
    await expect(page.getByRole('alert')).toContainText('Сервер временно недоступен')
    await expect(page.getByText('Настройки сохранены', { exact: true })).toHaveCount(0)
    await expect(summary).toHaveAttribute('aria-checked', String(!initial.summary_expanded))
  } finally {
    expect((await context.request.patch(preferences, { data: initial })).ok()).toBeTruthy()
  }
})

test('manager sees business settings and saves only personal preferences', async ({ page, context, browser }) => {
  await login(context, 'manager')
  const operator = await browser.newContext({ baseURL: test.info().project.use.baseURL })
  const initial = await (await context.request.get(preferences)).json() as { sound_notifications: boolean }
  try {
    await login(operator, 'operator')
    const operatorSettings = await (await operator.request.get(preferences)).json()
    await page.setViewportSize({ width: 390, height: 844 })
    await page.goto('/settings')
    const main = page.getByRole('main')
    for (const name of ['Компания', 'Контакт-центр', 'Очереди и регламенты', 'Уведомления', 'Аккаунт']) {
      await expect(main.getByRole('region', { name, exact: true })).toBeVisible()
    }
    await expect(main.getByRole('navigation', { name: 'Разделы настроек' })).toHaveCount(0)
    await expect(main.getByRole('heading', { name: 'Оформление', exact: true })).toHaveCount(0)
    await expect(main.getByRole('heading', { name: 'Аудиоустройства', exact: true })).toHaveCount(0)
    await expect(main.getByRole('link', { name: 'Открыть контакт-центр' })).toHaveAttribute('href', '/manager/contact-center')
    await expect(main.getByRole('link', { name: 'Открыть очередь обращений' })).toHaveAttribute('href', '/tickets?status=queued&sort=queue')
    await expect(main.getByRole('heading', { name: 'Права доступа', exact: true })).toHaveCount(0)
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390)
    const company = await main.getByRole('region', { name: 'Компания', exact: true }).boundingBox()
    const notifications = await main.getByRole('region', { name: 'Уведомления', exact: true }).boundingBox()
    expect(company!.x).toBe(notifications!.x)
    expect(company!.width).toBe(notifications!.width)
    expect(notifications!.y).toBeGreaterThan(company!.y + company!.height)
    const sound = page.getByRole('switch', { name: 'Звуковые уведомления' })
    await sound.click()
    await expect(page.getByText('Настройки сохранены', { exact: true })).toBeVisible()
    await page.reload()
    await expect(sound).toHaveAttribute('aria-checked', String(!initial.sound_notifications))
    expect(await (await operator.request.get(preferences)).json()).toEqual(operatorSettings)
  } finally {
    await operator.close()
    expect((await context.request.patch(preferences, { data: initial })).ok()).toBeTruthy()
  }
})
