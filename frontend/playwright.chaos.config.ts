import { defineConfig } from '@playwright/test'

const url = process.env.IRIS_E2E_URL
if (!url || !/^http:\/\/127\.0\.0\.1:[0-9]+$/.test(url) || process.env.IRIS_E2E_VOICE_TOKEN !== 'iris-local-chaos-voice') {
  throw new Error('Start the isolated QA stand with qa/chaos/run_browser.py')
}

export default defineConfig({
  testDir: './e2e-chaos',
  timeout: 45_000,
  workers: 1,
  expect: { timeout: 12_000 },
  use: {
    baseURL: url,
    browserName: 'chromium',
    channel: process.env.IRIS_BROWSER_CHANNEL,
    trace: 'retain-on-failure',
  },
})
