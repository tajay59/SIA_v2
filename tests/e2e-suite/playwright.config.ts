/**
 * Browser journeys in suite mode (`AUTH_MODE=suite`): people sign in at the suite's sign-in service, here the
 * stand-in `tools/suite/signin.py`. The stack must be up already (`tools/suite/run.sh`); everything goes through
 * the gateway, as in production:
 *   npx playwright test -c tests/e2e-suite
 */
import { defineConfig, devices } from '@playwright/test'

export default defineConfig({
  testDir: '.',
  timeout: 90_000,
  expect: { timeout: 10_000 },
  fullyParallel: false,
  workers: 1,
  retries: process.env.CI ? 1 : 0,
  reporter: process.env.CI ? [['list'], ['html', { open: 'never', outputFolder: '../../playwright-report-suite' }]] : 'list',
  use: {
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
  },
  // The own-mode journeys cover the engines; what differs here is who signs people in.
  projects: [
    { name: 'chromium', use: { ...devices['Desktop Chrome'] } },
    { name: 'mobile', use: { ...devices['Pixel 7'], viewport: { width: 360, height: 800 } } },
  ],
  outputDir: '../../test-results-suite',
})
