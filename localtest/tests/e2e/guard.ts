/**
 * T16 hard guard: these tests may only ever run against the local localtest stack.
 *
 * Two layers, both fail closed:
 *   1. runStaticGuard(): synchronous, no network. playwright.config.ts calls it while
 *      the config is being loaded, so a bad target or a real key stops the run before
 *      Playwright builds the app, starts the preview server or opens a browser.
 *   2. runGuard(): globalSetup. Re-runs the static checks, then proves over loopback
 *      that the API, the fake AI and the web server's /api proxy are the local ones.
 */
import * as fs from 'node:fs';
import * as path from 'node:path';

export const BASE_URL    = process.env.BASE_URL    ?? 'http://127.0.0.1:4173';
export const API_URL     = process.env.API_URL     ?? 'http://localhost:8000';
export const FAKEAI_URL  = process.env.FAKEAI_URL  ?? 'http://127.0.0.1:8090';
export const MAILHOG_URL = process.env.MAILHOG_URL ?? 'http://localhost:8025';

/** What the preview server proxies /api to. Pinned for the webServer in playwright.config.ts. */
export const PROXY_TARGET = process.env.VITE_API_PROXY_TARGET ?? API_URL;

const LOCAL_HOSTS = new Set(['localhost', '127.0.0.1', '[::1]', '::1']);

/**
 * Real provider / payment keys. The localtest backend reads its own env file inside
 * Docker; any of these in *this* shell means someone sourced a real env, and a
 * misrouted request could spend money.
 */
export const FORBIDDEN_KEYS = [
  'OPENROUTER_API_KEY', 'LEARNING_OPENROUTER_API_KEY', 'ANTHROPIC_API_KEY', 'OPENAI_API_KEY',
  'GEMINI_API_KEY', 'DASHSCOPE_API_KEY', 'MINIMAX_API_KEY', 'SERPER_API_KEY',
  'STRIPE_KEY', 'STRIPE_SECRET', 'AWS_SECRET_ACCESS_KEY',
];

/** Mode files read by `vite preview --mode localtest` / `vite --mode localtest`. */
const WEB_DIR = path.resolve(__dirname, '../../../../web');
const WEB_LOCALTEST_ENV_FILES = ['.env.localtest', '.env.localtest.local'].map((f) => path.join(WEB_DIR, f));

export class GuardRefusal extends Error {}

function refuse(reason: string): never {
  const bar = '='.repeat(78);
  throw new GuardRefusal(
    `\n${bar}\nE2E GUARD REFUSED TO RUN (no request was sent)\n\n${reason}\n\n` +
    'These tests only run against the localtest stack (docker/localtest), with the\n' +
    'web app served by `vite preview --mode localtest` proxying /api to localhost:8000.\n' +
    'See docker/localtest/tests/e2e/README.md.\n' +
    `${bar}\n`,
  );
}

function assertLocal(label: string, raw: string): void {
  if (raw.toLowerCase().includes('potatoaihub.com')) {
    refuse(`${label} (${raw}) points at potatoaihub.com. That is production.`);
  }
  let host: string;
  try {
    host = new URL(raw).hostname.toLowerCase();
  } catch {
    refuse(`${label} (${raw}) is not a valid URL.`);
  }
  if (!LOCAL_HOSTS.has(host)) {
    refuse(`${label} host "${host}" is not localhost or 127.0.0.1.`);
  }
}

function readProxyTarget(file: string): string | null {
  if (!fs.existsSync(file)) return null;
  const line = fs.readFileSync(file, 'utf8')
    .split(/\r?\n/)
    .find((l) => /^\s*VITE_API_PROXY_TARGET\s*=/.test(l));
  return line ? line.split('=').slice(1).join('=').trim().replace(/^["']|["']$/g, '') : null;
}

/** No network. Safe to call at config-load time. */
export function runStaticGuard(): void {
  // 1. No real provider keys in this process's environment.
  const leaked = FORBIDDEN_KEYS.filter((k) => (process.env[k] ?? '').trim() !== '');
  if (leaked.length) {
    refuse(`These real keys are set in the environment: ${leaked.join(', ')}.\n` +
      'Unset them in this shell before running the e2e tests.');
  }

  // 2. Every URL the tests or the preview server touch is loopback, never production.
  assertLocal('BASE_URL', BASE_URL);
  assertLocal('API_URL', API_URL);
  assertLocal('FAKEAI_URL', FAKEAI_URL);
  assertLocal('MAILHOG_URL', MAILHOG_URL);
  assertLocal('VITE_API_PROXY_TARGET', PROXY_TARGET);
  for (const file of WEB_LOCALTEST_ENV_FILES) {
    const target = readProxyTarget(file);
    if (target) assertLocal(`VITE_API_PROXY_TARGET in web/${path.basename(file)}`, target);
  }
}

async function getText(label: string, url: string): Promise<string> {
  let res: Response;
  try {
    res = await fetch(url, { headers: { Accept: 'application/json' }, signal: AbortSignal.timeout(10_000) });
  } catch (e) {
    refuse(`${label}: GET ${url} failed (${(e as Error).message}). Is the localtest stack up?\n` +
      'Start it with: powershell -ExecutionPolicy Bypass -File docker\\localtest\\up.ps1');
  }
  if (!res.ok) refuse(`${label}: GET ${url} returned HTTP ${res.status}.`);
  return res.text();
}

export async function runGuard(): Promise<void> {
  runStaticGuard();

  // 3. The localtest API and the fake AI are both up (loopback only, checked above).
  const direct = await getText('API', `${API_URL}/api/auth/config`);
  await getText('fakeai (fake AI provider)', `${FAKEAI_URL}/__calls`);

  // 4. The web server's /api proxy reaches that same local API. A server started with
  //    plain `npm run dev` / `vite preview` proxies to production (web/.env.local) and
  //    would answer with production config here, so the two bodies would differ.
  const proxied = await getText('Web /api proxy', `${BASE_URL}/api/auth/config`);
  if (proxied.toLowerCase().includes('potatoaihub.com')) {
    refuse(`${BASE_URL}/api/auth/config returned production config. The web server on\n` +
      'that port is proxying to production. Stop it and let Playwright start its own.');
  }
  if (proxied.trim() !== direct.trim()) {
    refuse(`${BASE_URL}/api is not proxied to ${API_URL}: /api/auth/config differs between the two.`);
  }
}

export default runGuard;
