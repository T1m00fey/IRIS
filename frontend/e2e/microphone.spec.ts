import { expect, test } from '@playwright/test'

test('operator can record, measure and play back a microphone sample', async ({ context, page }) => {
  const login = await context.request.post('/api/v1/auth/login', {
    data: { username: 'operator', password: 'iris-operator' },
  })
  expect(login.ok()).toBeTruthy()

  await page.addInitScript(() => {
    Object.defineProperty(navigator.mediaDevices, 'getUserMedia', {
      value: async () => {
        const fixture = new AudioContext()
        const source = fixture.createOscillator()
        const output = fixture.createMediaStreamDestination()
        source.connect(output)
        source.start()
        await fixture.resume()
        window.addEventListener('pagehide', () => void fixture.close(), { once: true })
        return output.stream
      },
    })
  })

  await page.goto('/workspace')
  await page.getByRole('button', { name: 'Проверить микрофон' }).click()
  const dialog = page.getByRole('dialog', { name: 'Проверка микрофона' })
  await dialog.getByRole('button', { name: 'Записать голос' }).click()
  const meter = dialog.getByRole('meter', { name: 'Уровень сигнала микрофона' })
  await expect.poll(async () => Number(await meter.getAttribute('aria-valuenow'))).toBeGreaterThan(0)
  const screenshots = process.env.IRIS_E2E_SCREENSHOTS
  if (screenshots) await dialog.screenshot({ path: screenshots + '/microphone-recording.png' })
  await expect(dialog.getByText('00:01', { exact: true })).toBeVisible()
  await dialog.getByRole('button', { name: 'Остановить' }).click()
  await expect(dialog.getByRole('status')).toHaveText('Сигнал обнаружен.')
  const player = dialog.getByRole('group', { name: 'Запись микрофона' })
  const playback = player.locator('audio')
  await expect(playback).toHaveAttribute('src', /^blob:/)
  await expect.poll(() => playback.evaluate(element => (element as HTMLAudioElement).readyState)).toBeGreaterThan(0)
  await expect(player.locator('.iris-mic-waveform:not(.iris-mic-waveform-played) span')).toHaveCount(36)
  await expect(player.locator('.iris-mic-playhead')).toBeVisible()
  if (screenshots) await dialog.screenshot({ path: screenshots + '/microphone-playback.png' })
  const seek = player.getByRole('slider', { name: 'Позиция записи' })
  await seek.press('Home')
  await player.getByRole('button', { name: 'Прослушать запись' }).click()
  await expect(player.getByRole('button', { name: 'Приостановить запись' })).toBeVisible()
  await expect.poll(() => player.locator('.iris-mic-timeline').evaluate(element =>
    Number.parseFloat(getComputedStyle(element).getPropertyValue('--mic-played')),
  )).toBeGreaterThan(0)
  await player.getByRole('button', { name: 'Приостановить запись' }).click()
  await expect.poll(() => playback.evaluate(element => (element as HTMLAudioElement).paused)).toBe(true)
  await player.getByRole('button', { name: 'Выключить звук записи' }).click()
  await expect.poll(() => playback.evaluate(element => (element as HTMLAudioElement).muted)).toBe(true)
  await seek.press('End')
  await expect.poll(() => playback.evaluate(element => (element as HTMLAudioElement).currentTime)).toBeGreaterThan(0.5)
  await dialog.getByRole('button', { name: 'Закрыть' }).click()
  await expect(dialog).toBeHidden()
})
