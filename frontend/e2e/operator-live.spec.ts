import { mkdir } from 'node:fs/promises'
import { randomUUID } from 'node:crypto'
import { expect, test, type APIRequestContext, type Page } from '@playwright/test'

const voiceToken = process.env.IRIS_E2E_VOICE_TOKEN
const screenshots = process.env.IRIS_E2E_VOICE_SCREENSHOTS

test.skip(!voiceToken, 'Requires a fresh demo SQLite with Contact Center and a local test Voice token')
test.use({ launchOptions: { args: ['--use-fake-device-for-media-stream'] } })

async function capture(page: Page, name: string) {
  if (!screenshots) return
  await mkdir(screenshots, { recursive: true })
  for (const [width, height] of [[1920, 1080], [1440, 900], [1280, 800]]) {
    await page.setViewportSize({ width, height })
    await page.evaluate(() => document.fonts.ready)
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width)
    await page.screenshot({ path: screenshots + '/' + name + '-' + width + '.png', fullPage: true })
  }
}

async function voice(request: APIRequestContext, path: string, data?: object) {
  const response = await request.post('/api/v1/voice' + path, {
    data, headers: { Authorization: 'Bearer ' + voiceToken },
  })
  expect(response.ok(), path + ' returned ' + response.status() + '\n' + await response.text()).toBeTruthy()
  return response.json()
}

test('operator receives an SSE offer and controls the live call while reading history', async ({ page, context, browser }) => {
  test.setTimeout(120000)
  const managerContext = await browser.newContext({ baseURL: test.info().project.use.baseURL })
  try {
    const login = await context.request.post('/api/v1/auth/login', { data: { username: 'operator', password: 'iris-operator' } })
    expect(login.ok()).toBeTruthy()
    const managerLogin = await managerContext.request.post('/api/v1/auth/login', { data: { username: 'manager', password: 'iris-manager' } })
    expect(managerLogin.ok()).toBeTruthy()
    const manager = await managerContext.newPage()
    await manager.goto('/manager/contact-center')
    await page.goto('/workspace')
    await expect(page.getByRole('banner').getByText('В реальном времени')).toBeVisible()
    await expect(manager.getByRole('banner').getByText('В реальном времени')).toBeVisible()
    const banner = page.getByRole('region', { name: 'Текущий звонок' })
    const activeCalls = manager.getByRole('region', { name: 'Активные звонки' })
    const createCall = async (account: string, apartment: string, options: { callerPhone?: string; withHandoff?: boolean } = {}) => {
      const call = await voice(context.request, '/calls', {
        provider_call_id: 'iris-browser-qa-' + randomUUID(), caller_phone: options.callerPhone,
      }) as { id: string }
      const path = '/calls/' + call.id
      await voice(context.request, path + '/connected')
      expect(await voice(context.request, path + '/identify', { account_id: account, apartment })).toEqual({ identified: true })
      const message = await voice(context.request, path + '/messages', { event_id: 'consent', speaker: 'customer', text: 'Да, передайте звонок в поддержку.' })
      await voice(context.request, path + '/summary', { event_id: 'summary', summary: 'Учебный звонок. Восстановить связь после оплаты.' })
      if (options.withHandoff) {
        await voice(context.request, path + '/ticket', {
          handoff: {
            ticket_id: 'T-QA-' + randomUUID(),
            customer_request: 'Пропал интернет на всех устройствах',
            summary: 'Пропал интернет на всех устройствах',
            customer_report: 'Клиент перезагрузил роутер, связь не восстановилась.',
            verified_facts: [{ text: 'Услуга активна', source: 'crm', checked_at: new Date().toISOString() }],
            open_question: 'Проверить индикатор LOS', secondary_questions: [], confirmed_at: new Date().toISOString(),
          },
          confirmation_message_id: message.id, department: 'technical_support', account_number: account,
        })
      }
      await voice(context.request, path + '/handoff', { event_id: 'handoff', department: 'technical_support', priority: 'high' })
      return { path, messageId: message.id as string }
    }
    const connectCall = async (path: string) => {
      await expect(banner.getByText('Входящий звонок')).toBeVisible()
      const accepted = page.waitForResponse(response => response.url().includes('/api/v1/operator/assignments/') && response.url().endsWith('/accept'))
      await banner.getByRole('button', { name: 'Принять звонок' }).click()
      expect((await accepted).ok()).toBeTruthy()
      await expect(banner.getByText('Ожидаем подтверждение Voice')).toBeVisible()
      const assignment = await context.request.get('/api/v1/voice' + path + '/assignment', {
        headers: { Authorization: 'Bearer ' + voiceToken },
      })
      expect(assignment.ok()).toBeTruthy()
      const { id } = await assignment.json() as { id: string }
      await voice(context.request, path + '/assignments/' + id + '/connected')
      await expect(banner.getByText('Активный разговор')).toBeVisible()
    }
    const { path: first, messageId } = await createCall('100045', '8', { callerPhone: '+70000000045' })
    await connectCall(first)
    await voice(context.request, first + '/ticket', {
      handoff: {
        ticket_id: 'T-QA-' + randomUUID(), customer_request: 'Восстановить связь',
        summary: 'Учебный звонок. Восстановить связь после оплаты.', customer_report: 'Связь пропала после оплаты.',
        verified_facts: [], open_question: 'Когда появится связь?', secondary_questions: [], confirmed_at: new Date().toISOString(),
      },
      confirmation_message_id: messageId, department: 'technical_support', account_number: '100045',
    })
    await voice(context.request, first + '/finish', { status: 'completed', outcome: 'ticket_created' })
    await expect(page.getByRole('combobox', { name: 'Рабочий статус' })).toHaveValue('available')
    await page.locator('.desk-list').getByRole('button', { name: 'История', exact: true }).click()
    const historyRow = page.locator('.desk-calls').getByRole('button', { name: '*** 45' })
    await expect(historyRow).toBeVisible()
    await expect(historyRow).not.toContainText('Алексей Волков')
    await historyRow.click()
    await expect(page).toHaveURL(new RegExp(first.split('/').at(-1) + '$'))
    await expect(page.getByRole('link', { name: 'Открыть обращение' })).toBeVisible()
    await expect(page.getByRole('link', { name: 'Открыть профиль клиента' })).toBeVisible()
    await capture(page, 'operator-workspace-history')
    await page.getByRole('link', { name: 'Открыть обращение' }).click()
    await expect(page.getByRole('heading', { name: 'Содержание обращения' })).toBeVisible()
    await capture(page, 'operator-ticket')
    await page.goBack()
    await page.getByRole('link', { name: 'Открыть профиль клиента' }).click()
    await expect(page.getByRole('heading', { name: 'Контактные данные' })).toBeVisible()
    await capture(page, 'operator-customer')
    await page.goBack()

    const { path: second } = await createCall('100042', '42', { withHandoff: true })
    await expect(activeCalls.getByText('Анна Петрова', { exact: true })).toBeVisible()
    await expect(banner.getByText('Входящий звонок')).toBeVisible()
    await expect(banner.getByText('Пропал интернет на всех устройствах')).toBeVisible()
    await capture(page, 'operator-workspace-offer')
    await connectCall(second)
    await expect(page).toHaveURL(new RegExp(first.split('/').at(-1) + '$'))
    await expect(banner.getByText('Клиент перезагрузил роутер, связь не восстановилась.')).toBeVisible()
    await expect(banner.getByText(/Услуга активна/)).toBeVisible()
    await expect(banner.getByText(/Проверить индикатор LOS/)).toBeVisible()
    const hold = page.waitForResponse(response => response.url().endsWith('/control') && response.request().method() === 'POST')
    await banner.getByRole('button', { name: 'Удержание' }).click()
    const holdResponse = await hold
    expect(holdResponse.ok()).toBeTruthy()
    expect((await holdResponse.json()).kind).toBe('hold')
    await banner.getByRole('button', { name: 'Открыть текущий звонок' }).click()
    await expect(page).toHaveURL(new RegExp(second.split('/').at(-1) + '$'))
    await expect(page.getByRole('heading', { name: 'Сводка ИИ' })).toBeVisible()
    const contextPanel = page.getByRole('region', { name: 'Контекст звонка' })
    await contextPanel.getByRole('button', { name: 'История' }).click()
    await expect(contextPanel.getByRole('link', { name: 'Пропал интернет на всех устройствах' })).toBeVisible()
    await contextPanel.getByRole('button', { name: 'Контекст' }).click()
    await capture(page, 'operator-workspace-connected')
    const connectedRow = activeCalls.getByRole('row').filter({ hasText: 'Анна Петрова' })
    await expect(connectedRow.getByText('Разговор с оператором')).toBeVisible()
    await expect(connectedRow.getByText('Александра Орлова')).toBeVisible()
    await capture(manager, 'contact-center-active')
    await voice(context.request, second + '/finish', { status: 'completed', outcome: 'unresolved' })
    await expect(page.getByRole('combobox', { name: 'Рабочий статус' })).toHaveValue('available')
    await expect(banner.getByRole('button', { name: 'Завершить постобработку' })).toHaveCount(0)
    await page.getByRole('link', { name: 'Моя аналитика' }).click()
    await expect(page.getByRole('img', { name: 'Динамика принятых звонков и решённых обращений' })).toBeVisible()
    await expect(page.getByRole('region', { name: 'Результаты обслуживания' }).getByText('Создано обращение')).toBeVisible()
    const line = page.getByRole('region', { name: 'Личные показатели' }).locator('.v3-metric').filter({ hasText: 'Время на линии' })
    await expect(line.locator('strong')).toHaveText(/[0-9]+ (с|мин|ч)/)
    await capture(page, 'operator-analytics-populated')
  } finally {
    await managerContext.close()
  }
})

test('queue and offer preview show context before revealing the customer card on acceptance', async ({ page, context }) => {
  const login = await context.request.post('/api/v1/auth/login', { data: { username: 'operator', password: 'iris-operator' } })
  expect(login.ok()).toBeTruthy()
  const call = await voice(context.request, '/calls', {
    provider_call_id: 'iris-caller-qa-' + randomUUID(), caller_phone: '+70000000042',
  }) as { id: string }
  const path = '/calls/' + call.id
  const status = (value: 'paused' | 'available') => context.request.patch('/api/v1/operator/status', { data: { status: value } })
  expect((await status('paused')).ok()).toBeTruthy()
  await voice(context.request, path + '/connected')
  const confirmation = await voice(context.request, path + '/messages', { event_id: 'confirm', speaker: 'customer', text: 'Да.' })
  await voice(context.request, path + '/ticket', {
    handoff: {
      ticket_id: 'T-QA-' + randomUUID(), customer_request: 'Пропала связь', summary: 'Интернет пропадает после дождя',
      customer_report: 'Роутер уже перезагружали. Телефон +7 (000) 000-00-42; счёт 100042.',
      verified_facts: [{ text: 'Услуга активна. Баланс 450 руб.', source: 'crm', checked_at: confirmation.created_at }],
      open_question: 'Проверить кабель', secondary_questions: ['Мигает ли индикатор LOS?'], confirmed_at: confirmation.created_at,
    },
    confirmation_message_id: confirmation.id, department: 'technical_support', account_number: '100042',
  })
  await voice(context.request, path + '/handoff', { event_id: 'handoff', department: 'technical_support', priority: 'high' })
  try {
    await page.goto('/workspace')
    const banner = page.getByRole('region', { name: 'Текущий звонок' })
    const summary = page.getByRole('region', { name: 'Контекст звонка' })
    const customer = page.getByRole('complementary', { name: 'Данные клиента' })
    const queue = page.locator('.desk-calls').getByRole('button', { name: /Анна Петрова/ })
    await expect(queue).toContainText(/Техподдержка.*Пропала связь.*Интернет пропадает после дождя/)
    await expect(queue).toContainText(/\d{2}:\d{2}/)
    await queue.click()
    await expect(summary.getByText('Роутер уже перезагружали.', { exact: false })).toHaveCount(0)
    await expect(banner.getByRole('button', { name: 'Принять звонок' })).toHaveCount(0)
    expect((await status('available')).ok()).toBeTruthy()

    await expect(banner.getByText('Входящий звонок')).toBeVisible()
    await expect(banner.getByRole('heading', { name: 'Анна Петрова' })).toBeVisible()
    await expect(summary.getByText('Роутер уже перезагружали.', { exact: false })).toBeVisible()
    await expect(summary.getByText('Проверить кабель')).toBeVisible()
    for (const secret of ['100042', '+7 (000) 000-00-42', 'Домашний 200', '450 руб.']) {
      await expect(page.getByText(secret, { exact: false })).toHaveCount(0)
    }
    await expect(customer.getByRole('link', { name: 'Открыть профиль клиента' })).toHaveCount(0)
    await banner.getByRole('button', { name: 'Принять звонок' }).click()

    await expect(banner.getByText('Ожидаем подтверждение Voice')).toBeVisible()
    await expect(customer.getByText('+7 (000) 000-00-42')).toBeVisible()
    await expect(customer.getByText(/ул\. Модельная/)).toBeVisible()
    await expect(customer.getByText('Баланс')).toBeVisible()
    await expect(customer.getByText('Домашний 200')).toBeVisible()
    await expect(customer.getByText('200 Мбит/с')).toBeVisible()
    await expect(customer.getByRole('link', { name: 'Открыть профиль клиента' })).toBeVisible()

    const assignment = await context.request.get('/api/v1/voice' + path + '/assignment', {
      headers: { Authorization: 'Bearer ' + voiceToken },
    })
    expect(assignment.ok()).toBeTruthy()
    const { id } = await assignment.json() as { id: string }
    await voice(context.request, path + '/assignments/' + id + '/connected')
    await expect(banner.getByText('Активный разговор')).toBeVisible()
    await expect(customer.getByText('Лицевой счёт 100042')).toBeVisible()
  } finally {
    await voice(context.request, path + '/finish', { status: 'completed', outcome: 'unresolved' })
    await status('available')
  }
})

test('a denied microphone leaves the offer available for another accept attempt', async ({ page, context }) => {
  const login = await context.request.post('/api/v1/auth/login', { data: { username: 'operator', password: 'iris-operator' } })
  expect(login.ok()).toBeTruthy()
  await context.grantPermissions(['microphone'])
  await page.addInitScript(() => {
    navigator.mediaDevices.getUserMedia = async () => {
      if (!sessionStorage.getItem('iris-test-microphone-permitted')) {
        throw new DOMException('Testing microphone denial', 'NotAllowedError')
      }
      const audio = new AudioContext()
      const stream = audio.createMediaStreamDestination().stream
      void audio.resume()
      addEventListener('pagehide', () => { void audio.close() }, { once: true })
      return stream
    }
  })
  await page.route('**/api/v1/operator/workspace', async route => {
    const response = await route.fetch()
    await route.fulfill({ response, json: { ...await response.json(), browser_audio_available: true } })
  })
  await page.routeWebSocket('**/iris-audio/*', socket => socket.send(JSON.stringify({ type: 'connected' })))
  const call = await voice(context.request, '/calls', { provider_call_id: 'iris-microphone-qa-' + randomUUID() }) as { id: string }
  const path = '/calls/' + call.id
  await voice(context.request, path + '/connected')
  await voice(context.request, path + '/handoff', { event_id: 'handoff', department: 'technical_support', priority: 'high' })
  try {
    await page.goto('/workspace')
    const banner = page.getByRole('region', { name: 'Текущий звонок' })
    const accept = banner.getByRole('button', { name: 'Принять звонок' })
    await accept.click()
    await expect(banner.getByRole('alert')).toContainText('Разрешите микрофон для сайта')
    await expect(accept).toBeEnabled()
    const assignment = await context.request.get('/api/v1/voice' + path + '/assignment', {
      headers: { Authorization: 'Bearer ' + voiceToken },
    })
    const offer = await assignment.json()
    expect(offer.state).toBe('offered')

    await page.evaluate(() => sessionStorage.setItem('iris-test-microphone-permitted', '1'))
    const accepted = page.waitForResponse(response => response.url().endsWith('/accept'))
    await accept.click()
    expect((await accepted).ok()).toBeTruthy()
    await voice(context.request, path + '/assignments/' + offer.id + '/connected')
    await expect(banner.getByText('Активный разговор')).toBeVisible()
    await expect(banner.getByRole('alert')).toHaveCount(0)
  } finally {
    await voice(context.request, path + '/finish', { status: 'completed', outcome: 'unresolved' })
  }
})
