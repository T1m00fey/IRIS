import { expect, test, type Page } from '@playwright/test'

const departments = [
  { code: 'technical_support', name: 'Техническая поддержка' },
  { code: 'billing', name: 'Платежи и расчёты' },
  { code: 'connection', name: 'Новые подключения' },
]
const names = ['Александра Орлова', 'Максим Козлов', 'Елена Иванова', 'Сергей Волков']
const employees = names.map((full_name, index) => ({ id: 'employee_' + index, full_name, department: departments[index % 3].code }))
const totals = [196, 243, 307, 314, 428, 329, 322]
const accepted = [165, 216, 266, 270, 392, 282, 278]
const sum = (values: number[]) => values.reduce((total, value) => total + value, 0)

async function mockAnalytics(page: Page) {
  await page.clock.setFixedTime(new Date('2026-04-18T13:00:00Z'))
  await page.route('**/api/v1/employees', route => route.fulfill({ json: employees }))
  await page.route('**/api/v1/manager/analytics?*', route => {
    const filters = new URL(route.request().url()).searchParams
    const from = filters.get('from_date')!
    const to = filters.get('to_date')!
    const person = employees.find(employee => employee.id === filters.get('employee_id'))
    const department = filters.get('department')
    const days = (Date.parse(to) - Date.parse(from)) / 86400000 + 1
    const monthly = days === 30
    const hasTickets = monthly || from === '2026-04-12'
    const empty = to < '2026-04-05'
    const prior = to < '2026-04-12'
    const multiplier = empty || (monthly && person) ? 0 : person ? .055 : department ? .46 : 1
    const scale = (value: number) => Math.round(value * multiplier * (prior ? .8 : 1))
    const daily = Array.from({ length: days }, (_, index) => {
      const date = new Date(Date.parse(from) + index * 86400000).toISOString().slice(0, 10)
      const day = Number(date.slice(-2)) - (prior ? 5 : 12)
      const total_calls = from === to && !prior && !empty ? 1 : scale(totals[day] ?? 0)
      const accepted_calls = from === to && !prior && !empty ? 1 : scale(accepted[day] ?? 0)
      return { date, total_calls, accepted_calls, abandoned_calls: total_calls - accepted_calls, total_tickets: 0, resolved_tickets: 0 }
    })
    const total = sum(daily.map(day => day.total_calls))
    const answered = Math.floor(total * .59)
    const created = Math.floor(total * .22)
    const unresolved = Math.floor(total * .09)
    const noConfirmation = Math.floor(total * .06)
    return route.fulfill({ json: {
      total_calls: total, accepted_calls: sum(daily.map(day => day.accepted_calls)), abandoned_calls: sum(daily.map(day => day.abandoned_calls)),
      total_tickets: hasTickets ? person ? person.id === 'employee_0' ? 2 : 0 : department ? 3 : 4 : 0,
      resolved_tickets: total ? person ? 7 : 34 : 0, average_answer_seconds: total ? prior ? 33 : 28 : null,
      average_duration_seconds: total ? 183 : null, average_wait_seconds: total ? prior ? 35 : 47 : null, departments, daily,
      ticket_processing: hasTickets && (!person || person.id === 'employee_0')
        ? { queued: person ? 0 : department ? 1 : 2, in_progress: 1, closed: 1, average_seconds: 720 }
        : { queued: 0, in_progress: 0, closed: 0, average_seconds: null },
      by_department: departments.filter(item => !department || department === item.code).map((item, index) => ({
        department: item.code, name: item.name, total_calls: Math.round(total * (department ? 1 : [.55, .27, .18][index])),
        total_tickets: total ? [3, 1, 0][index] : 0, resolved_tickets: total ? [2, 1, 0][index] : 0,
      })),
      outcomes: [
        { outcome: 'answered', count: answered }, { outcome: 'ticket_created', count: created },
        { outcome: 'unresolved', count: unresolved }, { outcome: 'no_confirmation', count: noConfirmation },
        { outcome: 'unknown', count: total - answered - created - unresolved - noConfirmation },
      ],
    } })
  })
}

test.beforeEach(async ({ page, context }) => {
  const response = await context.request.post('/api/v1/auth/login', { data: { username: 'manager', password: 'iris-manager' } })
  expect(response.ok()).toBeTruthy()
  await mockAnalytics(page)
})

test('dashboard uses report totals and ticket statuses from the same response', async ({ page }) => {
  const errors: string[] = []
  page.on('pageerror', error => errors.push(error.message))
  await page.setViewportSize({ width: 1672, height: 941 })
  await page.goto('/analytics')
  const metrics = page.locator('.analytics-kpis')
  await expect(metrics.getByText('2 139', { exact: true })).toBeVisible()
  const duration = metrics.locator('.v3-metric').filter({ hasText: 'Средняя длительность звонка' })
  await expect(duration.getByText('3 мин 3 с', { exact: true })).toBeVisible()
  const waiting = metrics.locator('.v3-metric').filter({ hasText: 'Среднее ожидание обращения' })
  await expect(waiting.getByText('47 с', { exact: true })).toBeVisible()
  await expect(metrics.locator('.v3-metric')).toHaveCount(6)
  await expect(page.getByText('Ср. длительность разговора', { exact: true })).toHaveCount(0)
  await expect(page.getByText('Ср. ожидание обращения', { exact: true })).toHaveCount(0)
  await expect(metrics.getByText('−15,2 %', { exact: true })).toHaveCount(0)
  const table = page.getByRole('region', { name: 'Эффективность сотрудников' }).getByRole('table')
  await expect(table.getByRole('row')).toHaveCount(5)
  const processing = page.getByRole('heading', { name: 'Обработка обращений' }).locator('..').locator('..')
  await expect(processing.getByText('12 мин 0 с')).toBeVisible()
  await expect(processing.locator('dd')).toHaveText(['4', '1', '1', '2', '12 мин 0 с'])
  const departmentPanel = page.locator('.analytics-panel').filter({ has: page.getByRole('heading', { name: 'Нагрузка по отделам' }) })
  const chart = page.getByRole('slider', { name: 'Динамика звонков по дням' })
  await chart.focus()
  await chart.press('End')
  await expect(chart).toHaveAttribute('aria-valuetext', /Входящие 322, Принятые 278/)
  await chart.press('ArrowLeft')
  await expect(chart).toHaveAttribute('aria-valuetext', /Входящие 329/)
  await page.getByRole('heading', { name: 'Динамика звонков', exact: true }).click()
  const plot = (await chart.boundingBox())!
  await chart.hover({ position: { x: Math.round(plot.width * .67), y: 80 } })
  await expect(page.locator('.analytics-tooltip')).toContainText('428')
  await page.evaluate(() => document.fonts.ready)
  if (process.env.IRIS_ANALYTICS_SCREENSHOTS) {
    await page.screenshot({ path: process.env.IRIS_ANALYTICS_SCREENSHOTS + '/synthetic-desktop.png', fullPage: true })
  }

  await page.getByLabel('Отдел', { exact: true }).selectOption('technical_support')
  await page.getByLabel('Сотрудник', { exact: true }).selectOption('employee_0')
  await expect(table.getByRole('row')).toHaveCount(2)
  await expect(table.getByRole('rowheader')).toHaveText('АОАлександра Орлова')
  await expect(processing.locator('dd')).toHaveText(['2', '1', '1', '0', '12 мин 0 с'])
  await page.getByLabel('Период', { exact: true }).selectOption('custom')
  await page.getByLabel('По', { exact: true }).fill('2026-04-17')
  const responseTime = metrics.locator('.v3-metric').filter({ hasText: 'Среднее время ответа' })
  await expect(responseTime.locator('.badge-success')).toContainText('−15,2 %')
  await expect(waiting.locator('.badge-warning')).toContainText('+34,3 %')

  await page.getByLabel('Сотрудник', { exact: true }).selectOption('')
  await page.getByLabel('Отдел', { exact: true }).selectOption('')
  await page.getByLabel('Период', { exact: true }).selectOption('30')
  await expect(chart).toHaveAttribute('aria-valuemax', '30')
  await expect(table).toHaveCount(0)
  await expect(processing.locator('dd')).toHaveText(['4', '1', '1', '2', '12 мин 0 с'])
  await expect.poll(async () => (await chart.boundingBox())?.height ?? 0).toBeGreaterThan(300)
  const departmentBounds = (await departmentPanel.boundingBox())!
  const processingBounds = (await processing.boundingBox())!
  const outcomes = page.getByRole('heading', { name: 'Результаты звонков' }).locator('../..')
  const outcomeBounds = (await outcomes.boundingBox())!
  const trendPanel = page.getByRole('heading', { name: 'Динамика звонков', exact: true }).locator('../..')
  const trendBounds = (await trendPanel.boundingBox())!
  expect(trendBounds.x).toBe(departmentBounds.x)
  expect(Math.abs(trendBounds.x + trendBounds.width - outcomeBounds.x - outcomeBounds.width)).toBeLessThan(1)
  expect(departmentBounds.y).toBeGreaterThan(trendBounds.y + trendBounds.height)
  expect(outcomeBounds.y).toBe(departmentBounds.y)
  expect(outcomeBounds.x).toBeGreaterThan(departmentBounds.x + departmentBounds.width)
  expect(processingBounds.x).toBe(outcomeBounds.x)
  expect(processingBounds.width).toBe(outcomeBounds.width)
  expect(processingBounds.y).toBeGreaterThan(outcomeBounds.y + outcomeBounds.height)
  const stats = processing.locator('.analytics-ticket-stat')
  const [createdBounds, activeBounds, closedBounds] = await Promise.all([0, 1, 2].map(index => stats.nth(index).boundingBox()))
  expect(createdBounds!.y).toBe(activeBounds!.y)
  expect(activeBounds!.x).toBeGreaterThan(createdBounds!.x)
  expect(closedBounds!.x).toBe(createdBounds!.x)
  expect(closedBounds!.y).toBeGreaterThan(createdBounds!.y)
  const donut = page.locator('.analytics-donut')
  await expect(donut.getByText('звонков завершено')).toBeVisible()
  await page.evaluate(() => document.fonts.ready)
  expect(await donut.evaluate(element => {
    const bounds = element.getBoundingClientRect()
    const centerX = bounds.left + bounds.width / 2
    const centerY = bounds.top + bounds.height / 2
    const ring = element.querySelector('circle')!
    const svg = element.querySelector('svg')!
    const radius = (ring.r.baseVal.value - Number(ring.getAttribute('stroke-width')) / 2) * bounds.width / svg.viewBox.baseVal.width
    return Array.from(element.querySelectorAll('.analytics-donut-total > *')).every(label => {
      const range = document.createRange()
      range.selectNodeContents(label)
      return Array.from(range.getClientRects()).every(rect =>
        Math.max(...[rect.left, rect.right].flatMap(x => [rect.top, rect.bottom].map(y => Math.hypot(x - centerX, y - centerY)))) <= radius,
      )
    })
  })).toBe(true)
  const bar = page.locator('.analytics-outcome-bar').first()
  const track = (await bar.boundingBox())!
  const fill = (await bar.locator('span').boundingBox())!
  expect(fill.height).toBe(track.height)
  expect(fill.width / track.width).toBeCloseTo(.59, 2)
  await expect(bar.locator('span')).toHaveCSS('border-top-right-radius', '3px')
  if (process.env.IRIS_ANALYTICS_SCREENSHOTS) {
    await page.evaluate(() => window.scrollTo(0, 0))
    await page.screenshot({ path: process.env.IRIS_ANALYTICS_SCREENSHOTS + '/synthetic-30-days.png', fullPage: true })
  }
  expect(errors).toEqual([])
})

test('one call, empty periods and narrow viewports stay readable', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  await page.goto('/analytics')
  await expect(page.locator('.analytics-employee-table tbody tr')).toHaveCount(4)
  const operations = page.locator('.analytics-operations-grid')
  const [departmentBounds, summaryBounds] = await Promise.all([
    operations.locator(':scope > .analytics-panel').boundingBox(),
    operations.locator('.analytics-operations-summary').boundingBox(),
  ])
  expect(summaryBounds!.x).toBe(departmentBounds!.x)
  expect(summaryBounds!.y).toBeGreaterThan(departmentBounds!.y + departmentBounds!.height)
  const period = page.getByLabel('Период', { exact: true })
  if (process.env.IRIS_ANALYTICS_SCREENSHOTS) {
    await page.evaluate(() => document.fonts.ready)
    await page.screenshot({ path: process.env.IRIS_ANALYTICS_SCREENSHOTS + '/synthetic-mobile.png', fullPage: true })
  }
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390)
  const employeeTable = page.getByRole('region', { name: 'Эффективность сотрудников' })
  await employeeTable.scrollIntoViewIfNeeded()
  await employeeTable.evaluate(element => { element.scrollLeft = element.scrollWidth })
  await expect(employeeTable.getByRole('columnheader', { name: 'Решено' })).toBeInViewport()
  await period.selectOption('1')
  const chart = page.getByRole('slider', { name: 'Динамика звонков по дням' })
  await expect(chart).toHaveAttribute('aria-valuemax', '1')
  await expect(chart.locator('text').filter({ hasText: /^4$/ })).toBeVisible()
  await period.selectOption('custom')
  await page.getByLabel('С', { exact: true }).fill('2026-01-01')
  await page.getByLabel('По', { exact: true }).fill('2026-01-07')
  await expect(page.getByText('За выбранный период звонков нет')).toBeVisible()
  await expect(page.locator('.analytics-kpis .v3-metric').filter({ hasText: 'Средняя длительность звонка' }).getByText('—', { exact: true })).toBeVisible()
  await expect(page.locator('.analytics-kpis .v3-metric').filter({ hasText: 'Среднее ожидание обращения' }).getByText('—', { exact: true })).toBeVisible()
  await expect(page.getByRole('heading', { name: 'Результаты звонков' })).toBeVisible()
  await page.getByLabel('С', { exact: true }).fill('2026-01-08')
  await expect(page.getByText('Укажите корректный период от 1 до 366 дней с окончанием не позднее сегодня')).toBeVisible()
  await expect(page.getByLabel('Отдел', { exact: true })).toBeEnabled()
})
