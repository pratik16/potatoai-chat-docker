import { execFileSync } from 'node:child_process';
import * as fs from 'node:fs';
import * as path from 'node:path';
import { API_URL, runGuard } from './guard';

export const AUTH_DIR = path.resolve(__dirname, '.auth');
export const PASSWORD = 'Admin@321';

/**
 * Logs each seeded account in ONCE per run and saves the session for the specs.
 * The auth throttle (replica A11) allows 5 login attempts per email+IP per minute,
 * successful or not, so specs reuse these sessions instead of logging in each time.
 * Only chat.spec's first test signs in through the UI.
 */
async function saveSession(email: string): Promise<void> {
  const res = await fetch(`${API_URL}/api/auth/login`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
    body: JSON.stringify({ email, password: PASSWORD, remember_me: true }),
  });
  if (!res.ok) {
    throw new Error(`global-setup: login as ${email} failed with HTTP ${res.status}: ${await res.text()}`);
  }
  const body = await res.json() as { token: string; user: unknown };
  fs.writeFileSync(path.join(AUTH_DIR, `${email}.json`), JSON.stringify({ token: body.token, user: body.user }));
}

export default async function globalSetup(): Promise<void> {
  await runGuard();

  // Reset the seeded accounts (idempotent). The localtest scheduler's nightly
  // credits:daily-grant gives broke@ 50 credits at 00:15 UTC, which breaks the
  // out-of-credits specs; the seed puts broke@ back to 0 and tester@ to 1000.
  // seed.php refuses to run outside APP_ENV=localtest (scripts/guard.php).
  execFileSync('docker', ['exec', 'potatoai_app', 'php', '/localtest/scripts/seed.php'], { stdio: 'pipe' });

  fs.mkdirSync(AUTH_DIR, { recursive: true });
  await saveSession('tester@localtest.dev');
  await saveSession('broke@localtest.dev');
}
