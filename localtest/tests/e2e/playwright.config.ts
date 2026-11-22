import { defineConfig, devices } from '@playwright/test';
import * as path from 'node:path';
import { BASE_URL, PROXY_TARGET, runStaticGuard } from './guard';

// T16, layer 1: refuse a production-looking target or a real key *now*, while the
// config loads, before Playwright builds the app, starts a server or opens a browser.
// Layer 2 (network checks over loopback) runs in global-setup.ts.
runStaticGuard();

const WEB_DIR = path.resolve(__dirname, '../../../../web');
const port = new URL(BASE_URL).port || '80';

// Set E2E_SKIP_BUILD=1 to serve the existing web/dist instead of rebuilding.
const build = process.env.E2E_SKIP_BUILD === '1' ? '' : 'npm run build:ci && ';

export default defineConfig({
  testDir: './tests',
  globalSetup: './global-setup.ts',

  // One worker: the specs share seeded accounts, their credit balances and the
  // fakeai call log, so running them in parallel makes results order-dependent.
  workers: 1,
  fullyParallel: false,
  retries: 0,
  timeout: 90_000,
  expect: { timeout: 20_000 },
  reporter: [['list'], ['html', { open: 'never' }]],

  use: {
    baseURL: BASE_URL,
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
    video: 'off',
  },

  projects: [
    { name: 'chromium', use: { ...devices['Desktop Chrome'] } },
  ],

  // The production bundle (`npm run build:ci`: tsc + vite build, no sync-agent-docs
  // side effect) served by `vite preview`. `--mode localtest` loads web/.env.localtest,
  // which outranks web/.env.local (that one points at production), and the
  // VITE_API_PROXY_TARGET env below outranks both. Never `npm run dev` / `npm run build`.
  webServer: {
    command: `${build}npx vite preview --mode localtest --host 127.0.0.1 --port ${port} --strictPort`,
    cwd: WEB_DIR,
    url: BASE_URL,
    env: { VITE_API_PROXY_TARGET: PROXY_TARGET },
    // Never reuse: a server already on this port might be proxying elsewhere.
    reuseExistingServer: false,
    timeout: 180_000,
    stdout: 'ignore',
    stderr: 'pipe',
  },
});
