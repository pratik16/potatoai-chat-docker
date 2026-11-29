import { createHmac } from 'node:crypto';
import { test, expect, type Page, type APIRequestContext, type BrowserContext } from '@playwright/test';
import { API_URL, BASE_URL } from '../guard';
import {
  authHeaders, freshVerifiedSession, randomClientIp, savedSession, sendAndWait, useOwnClientIp, useSession,
  type Session,
} from './helpers';

/**
 * Replica phase 3, web: two-step sign-in and sessions (A14 / F022 / A07), export and
 * delete (A15 / F021), snapshot share links (A16 / F008), move to project (F010), edit
 * and branch into a new chat (F006), and the Your data page (G04).
 * Contract: replica/contracts/phase3.md.
 *
 * Real localtest API throughout. A test stubs a response only where the backend can't
 * produce that state on demand (no live Google or GitHub, a stale settings read, a
 * failed export), and says "stubbed" in its title. Each test that changes an account
 * uses a fresh verified one (freshVerifiedSession): 2FA, deletion and sessions must
 * never touch the seeded tester@ / broke@.
 */

const E2E_PASSWORD = 'E2e-pass-123'; // registerViaApi's password
const assistant = (page: Page) => page.locator('[data-message-role="assistant"]');
const userMsg   = (page: Page) => page.locator('[data-message-role="user"]');

const chatIdOf = (page: Page) => {
  const id = new URL(page.url()).pathname.split('/').pop() ?? '';
  expect(id).toMatch(/^[0-9a-f]{24}$/);
  return id;
};

async function noSidewaysScroll(page: Page) {
  const { scrollWidth, innerWidth } = await page.evaluate(() => ({
    scrollWidth: document.documentElement.scrollWidth, innerWidth: window.innerWidth,
  }));
  expect(scrollWidth).toBeLessThanOrEqual(innerWidth);
}

// ─── TOTP, computed here (RFC 6238: SHA1, 6 digits, 30 s) ───────────────────────

function base32Decode(s: string): Buffer {
  const alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567';
  let bits = 0, value = 0;
  const out: number[] = [];
  for (const c of s.replace(/[\s=]/g, '').toUpperCase()) {
    const idx = alphabet.indexOf(c);
    if (idx < 0) continue;
    value = (value << 5) | idx;
    bits += 5;
    if (bits >= 8) { out.push((value >>> (bits - 8)) & 255); bits -= 8; }
  }
  return Buffer.from(out);
}

function totpAt(secret: string, step: number): string {
  const msg = Buffer.alloc(8);
  msg.writeBigUInt64BE(BigInt(step));
  const h = createHmac('sha1', base32Decode(secret)).update(msg).digest();
  const o = h[h.length - 1] & 0xf;
  const n = ((h[o] & 0x7f) << 24) | (h[o + 1] << 16) | (h[o + 2] << 8) | h[o + 3];
  return String(n % 1_000_000).padStart(6, '0');
}

/** The API rejects a time step it already accepted (replay), so wait for a fresh one. */
const usedStep = new Map<string, number>();
async function freshCode(secret: string): Promise<string> {
  for (;;) {
    const step = Math.floor(Date.now() / 1000 / 30);
    if (step > (usedStep.get(secret) ?? -1)) {
      usedStep.set(secret, step);
      return totpAt(secret, step);
    }
    await new Promise((r) => setTimeout(r, 1000));
  }
}

/** A code that is certainly wrong right now (not the current step, nor ±1). */
function wrongCode(secret: string): string {
  const step = Math.floor(Date.now() / 1000 / 30);
  const near = new Set([-1, 0, 1].map((d) => totpAt(secret, step + d)));
  for (const c of ['000000', '111111', '123456', '999999']) if (!near.has(c)) return c;
  return '000001';
}

// ─── API helpers ────────────────────────────────────────────────────────────────

async function enable2fa(request: APIRequestContext, s: Session) {
  const start = await request.post(`${API_URL}/api/user/2fa/enable`, { headers: authHeaders(s) });
  expect(start.status(), await start.text()).toBe(200);
  const { secret, otpauth_uri } = await start.json() as { secret: string; otpauth_uri: string };
  expect(otpauth_uri).toMatch(/^otpauth:\/\/totp\//);
  const verify = await request.post(`${API_URL}/api/user/2fa/verify`, { headers: authHeaders(s), data: { code: await freshCode(secret) } });
  expect(verify.status(), await verify.text()).toBe(200);
  const { recovery_codes } = await verify.json() as { recovery_codes: string[] };
  return { secret, recoveryCodes: recovery_codes };
}

async function apiLogin(request: APIRequestContext, email: string, password = E2E_PASSWORD) {
  return request.post(`${API_URL}/api/auth/login`, {
    headers: { Accept: 'application/json', 'X-Forwarded-For': randomClientIp(), 'User-Agent': 'phase3-e2e (Linux; Android 14) Mobile' },
    data: { email, password, remember_me: true },
  });
}

/** A second, real sign-in for an account without 2FA: its own token and session row. */
async function loginSession(request: APIRequestContext, email: string): Promise<Session> {
  const res = await apiLogin(request, email);
  expect(res.status(), await res.text()).toBe(200);
  const body = await res.json() as { token?: string; access_token?: string; user: unknown };
  return { token: (body.token ?? body.access_token)!, user: body.user };
}

async function apiNewChat(request: APIRequestContext, s: Session, title: string, projectId: string | null = null): Promise<string> {
  const res = await request.post(`${API_URL}/api/chats`, { headers: authHeaders(s), data: { title, model: 'auto', project_id: projectId } });
  expect(res.ok(), await res.text()).toBeTruthy();
  const chat = await res.json();
  return chat.id ?? chat._id;
}

async function apiChat(request: APIRequestContext, s: Session, chatId: string) {
  const res = await request.get(`${API_URL}/api/chats/${chatId}`, { headers: authHeaders(s) });
  expect(res.ok(), await res.text()).toBeTruthy();
  return res.json() as Promise<{
    title: string; project_id: string | null; branched_from?: { chat_id: string; message_id: string } | null;
    share?: { token: string; share_url: string; updated_at: string } | null;
    messages: { _id: string; role: string; content: string }[];
  }>;
}

async function apiProject(request: APIRequestContext, s: Session, name: string): Promise<string> {
  const res = await request.post(`${API_URL}/api/projects`, { headers: authHeaders(s), data: { name } });
  expect(res.ok(), await res.text()).toBeTruthy();
  const p = await res.json();
  return p.id ?? p._id ?? p.data?.id;
}

async function openSettings(page: Page, section: 'Security' | 'Your data') {
  await page.goto('/settings');
  await page.getByRole('button', { name: section, exact: true }).click();
  await expect(page.getByRole('heading', { name: section, level: 2 })).toBeVisible();
}

/** The challenge payload a sign-in path answers when 2FA is on (contract phase3.md §1). */
const challenge403 = (token = 'stub-challenge-token') => ({
  status: 403,
  contentType: 'application/json',
  body: JSON.stringify({ code: 'TWO_FACTOR_REQUIRED', message: 'Enter the code from your authenticator app.', challenge_token: token, expires_in: 300 }),
});

test.afterEach(async ({ page }) => { await page.unrouteAll({ behavior: 'ignoreErrors' }); });

// ─── A14 / F022: two-step sign-in ───────────────────────────────────────────────

test.describe('two-step sign-in setup (A14)', () => {
  test('QR drawn locally, wrong then right code, ten recovery codes shown once with copy and download', async ({ page, request, context }) => {
    const s = await freshVerifiedSession(request, 'e2e-p3-2fa');
    await useSession(page, s);
    await context.grantPermissions(['clipboard-read', 'clipboard-write']);
    const urls: string[] = [];
    page.on('request', (r) => urls.push(r.url()));

    await openSettings(page, 'Security');
    await expect(page.getByTestId('two-factor-status')).toHaveText('Off');
    await page.getByRole('button', { name: 'Set up two-step sign-in' }).click();

    const setup = page.getByTestId('two-factor-setup');
    await expect(setup.getByRole('img', { name: /QR code/ })).toBeVisible();
    const secret = (await page.getByTestId('two-factor-secret').innerText()).replace(/\s+/g, '');
    expect(secret).toMatch(/^[A-Z2-7]{16,}$/);

    // The QR is an SVG drawn here: no image URL, and the secret never leaves the page.
    await expect(setup.locator('img')).toHaveCount(0);
    expect(urls.filter((u) => u.includes(secret) || /qrserver|chart\.googleapis|quickchart/i.test(u))).toEqual([]);

    // Keyboard: the code field has focus. A wrong code is refused inline.
    const codeBox = page.getByLabel('6-digit code');
    await expect(codeBox).toBeFocused();
    await page.keyboard.type(wrongCode(secret));
    await page.keyboard.press('Enter');
    await expect(setup.getByText("That code didn't match")).toBeVisible();
    await expect(page.getByTestId('two-factor-status')).toHaveCount(0);

    await codeBox.fill(await freshCode(secret));
    await setup.getByRole('button', { name: 'Turn on' }).click();

    const codes = page.getByRole('list', { name: 'Recovery codes' }).getByRole('listitem');
    await expect(codes).toHaveCount(10);
    const shown = await codes.allInnerTexts();

    await page.getByRole('button', { name: 'Copy codes' }).click();
    // Windows' clipboard hands text back with CRLF line ends.
    expect((await page.evaluate(() => navigator.clipboard.readText())).split(/\r?\n/)).toEqual(shown);

    const download = page.waitForEvent('download');
    await page.getByRole('button', { name: 'Download .txt' }).click();
    const file = await download;
    expect(file.suggestedFilename()).toBe('potatoaihub-recovery-codes.txt');

    await page.getByRole('button', { name: "I've saved them" }).click();
    await expect(page.getByTestId('two-factor-status')).toHaveText('On');
    await expect(page.getByTestId('recovery-codes-left')).toHaveText('10 recovery codes left.');
    // Shown once: a reload never shows them again.
    await page.reload();
    await page.getByRole('button', { name: 'Security', exact: true }).click();
    await expect(page.getByTestId('two-factor-status')).toHaveText('On');
    await expect(page.getByTestId('recovery-codes')).toHaveCount(0);
  });

  test('new recovery codes need an app code; turning off works with the password', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p3-2fa');
    const { secret, recoveryCodes } = await enable2fa(request, s);
    await useSession(page, s);
    await openSettings(page, 'Security');
    await expect(page.getByTestId('two-factor-status')).toHaveText('On');

    await page.getByRole('button', { name: 'Get new recovery codes' }).click();
    const dialog = page.getByRole('dialog', { name: 'Get new recovery codes' });
    await dialog.getByLabel('6-digit code').fill(wrongCode(secret));
    await dialog.getByRole('button', { name: 'Get new codes' }).click();
    await expect(dialog.getByText("That code didn't match")).toBeVisible();
    await dialog.getByLabel('6-digit code').fill(await freshCode(secret));
    await dialog.getByRole('button', { name: 'Get new codes' }).click();
    const codes = page.getByRole('list', { name: 'Recovery codes' }).getByRole('listitem');
    await expect(codes).toHaveCount(10);
    expect(await codes.allInnerTexts()).not.toEqual(recoveryCodes);
    await page.getByRole('button', { name: "I've saved them" }).click();

    await page.getByRole('button', { name: 'Turn off' }).click();
    const off = page.getByRole('dialog', { name: 'Turn off two-step sign-in?' });
    await off.getByRole('radio', { name: 'Password' }).click();
    await off.getByLabel('Password').fill('not-the-password');
    await off.getByRole('button', { name: 'Turn off' }).click();
    await expect(off.getByText("That password isn't right.")).toBeVisible();
    await off.getByLabel('Password').fill(E2E_PASSWORD);
    await off.getByRole('button', { name: 'Turn off' }).click();
    await expect(off).toHaveCount(0);
    await expect(page.getByTestId('two-factor-status')).toHaveText('Off');

    // And sign-in no longer asks for a code.
    expect((await apiLogin(request, s.email)).status()).toBe(200);
  });
});

test.describe('sign-in challenge (A14)', () => {
  test('password sign-in asks for the code; a wrong code says how many tries are left; the right one signs in', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p3-login');
    const { secret } = await enable2fa(request, s);
    await useOwnClientIp(page);

    await page.goto('/login');
    await page.getByLabel('Email address').fill(s.email);
    await page.locator('#password').fill(E2E_PASSWORD);
    await page.getByRole('button', { name: /sign in/i }).click();

    await expect(page).toHaveURL(/\/login\/two-factor$/);
    await expect(page.getByText('You signed in with your password.')).toBeVisible();
    // No token until the code is in.
    expect(await page.evaluate(() => localStorage.getItem('auth'))).toBeNull();

    const code = page.getByLabel('Authentication code');
    await expect(code).toBeFocused();
    await code.fill(wrongCode(secret));
    await page.getByRole('button', { name: 'Verify' }).click();
    await expect(page.getByTestId('two-factor-error')).toContainText("That code didn't work.");
    await expect(page.getByTestId('two-factor-error')).toContainText(/\d+ tries left\./);

    await code.fill(await freshCode(secret));
    await page.getByRole('button', { name: 'Verify' }).click();
    await expect(page).toHaveURL(/\/chat\/new$/);
    expect(JSON.parse((await page.evaluate(() => localStorage.getItem('auth')))!).token).toBeTruthy();
  });

  test('a recovery code signs in once; the same code is refused the second time', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p3-login');
    const { recoveryCodes } = await enable2fa(request, s);
    await useOwnClientIp(page);

    for (const attempt of [1, 2]) {
      await page.goto('/login');
      await page.evaluate(() => localStorage.removeItem('auth'));
      await page.reload();
      await page.getByLabel('Email address').fill(s.email);
      await page.locator('#password').fill(E2E_PASSWORD);
      await page.getByRole('button', { name: /sign in/i }).click();
      await expect(page).toHaveURL(/\/login\/two-factor$/);
      await page.getByRole('button', { name: 'Use a recovery code instead' }).click();
      await page.getByLabel('Recovery code').fill(recoveryCodes[0]);
      await page.getByRole('button', { name: 'Verify' }).click();
      if (attempt === 1) {
        await expect(page).toHaveURL(/\/chat\/new$/);
      } else {
        await expect(page.getByTestId('two-factor-error')).toContainText("That recovery code didn't work.");
      }
    }
  });

  test('five wrong codes end the challenge: back to sign in', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p3-login');
    const { secret } = await enable2fa(request, s);
    await useOwnClientIp(page);

    await page.goto('/login');
    await page.getByLabel('Email address').fill(s.email);
    await page.locator('#password').fill(E2E_PASSWORD);
    await page.getByRole('button', { name: /sign in/i }).click();
    await expect(page).toHaveURL(/\/login\/two-factor$/);

    for (let i = 0; i < 6; i++) {
      if (await page.getByTestId('two-factor-expired').isVisible()) break;
      await page.getByLabel('Authentication code').fill(wrongCode(secret));
      const answered = page.waitForResponse((r) => r.url().endsWith('/api/auth/2fa/challenge'));
      await page.getByRole('button', { name: 'Verify' }).click();
      const res = await answered;
      expect([422, 410]).toContain(res.status());
      expect((await res.json()).code).toBe(res.status() === 410 ? 'TWO_FACTOR_CHALLENGE_EXPIRED' : 'TWO_FACTOR_INVALID_CODE');
    }
    await expect(page.getByTestId('two-factor-expired')).toBeVisible();
    await page.getByRole('link', { name: 'Back to sign in' }).click();
    await expect(page).toHaveURL(/\/login$/);
  });

  test('GitHub sign-in lands on the challenge (stubbed: no live GitHub locally)', async ({ page }) => {
    const tester = savedSession('tester@localtest.dev');
    await page.addInitScript(() => {
      if (!sessionStorage.getItem('github_oauth_state')) sessionStorage.setItem('github_oauth_state', 'st-p3');
    });
    await page.route('**/api/auth/social/github', (route) => route.fulfill(challenge403('gh-token')));
    let sent: unknown;
    await page.route('**/api/auth/2fa/challenge', async (route) => {
      sent = route.request().postDataJSON();
      await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ ...tester, access_token: tester.token }) });
    });

    await page.goto('/oauth/github/callback?code=gh-code&state=st-p3');
    await expect(page).toHaveURL(/\/login\/two-factor$/);
    await expect(page.getByText('You signed in with GitHub.')).toBeVisible();
    await page.getByLabel('Authentication code').fill('123456');
    await page.getByRole('button', { name: 'Verify' }).click();
    await expect(page).toHaveURL(/\/chat\/new$/);
    expect(sent).toEqual({ challenge_token: 'gh-token', code: '123456' });
  });

  test('Google sign-in lands on the challenge, and an expired challenge sends you back (stubbed: no live Google; expiry needs 5 min)', async ({ page }) => {
    // A stand-in for Google's script: renders a button that hands back a credential.
    await page.route('https://accounts.google.com/gsi/client', (route) => route.fulfill({
      contentType: 'application/javascript',
      body: `window.google = { accounts: { id: {
        initialize(cfg) { window.__gcb = cfg.callback; },
        renderButton(el) { const b = document.createElement('button'); b.type = 'button'; b.textContent = 'Fake Google'; b.onclick = () => window.__gcb({ credential: 'fake-id-token' }); el.appendChild(b); },
      } } };`,
    }));
    await page.route('**/api/auth/config', (route) => route.fulfill({
      contentType: 'application/json',
      body: JSON.stringify({ googleClientId: 'fake.apps.googleusercontent.com', githubClientId: null, githubRedirectUri: null }),
    }));
    await page.route('**/api/auth/social/google', (route) => route.fulfill(challenge403('g-token')));
    await page.route('**/api/auth/2fa/challenge', (route) => route.fulfill({
      status: 410, contentType: 'application/json',
      body: JSON.stringify({ code: 'TWO_FACTOR_CHALLENGE_EXPIRED', message: 'This sign-in has expired.' }),
    }));

    await page.goto('/login');
    await page.getByRole('button', { name: 'Fake Google' }).click();
    await expect(page).toHaveURL(/\/login\/two-factor$/);
    await expect(page.getByText('You signed in with Google.')).toBeVisible();
    await page.getByRole('button', { name: 'Use a recovery code instead' }).click();
    await page.getByLabel('Recovery code').fill('abcd-efgh');
    await page.getByRole('button', { name: 'Verify' }).click();
    await expect(page.getByTestId('two-factor-expired')).toBeVisible();
    // Opening the challenge URL with no challenge just goes back to sign in.
    // (Fresh, not a same-URL goto: Chrome treats that as a reload, which rightly keeps the challenge.)
    await page.goto('/login');
    await page.goto('/login/two-factor');
    await expect(page).toHaveURL(/\/login$/);
  });

  test('an email verify link for a 2FA account goes to the challenge (stubbed: needs a fresh verify link on a 2FA account)', async ({ page }) => {
    // GET /api/auth/verify redirects like this when 2FA is on (Backend notes §1).
    await page.goto('/verify?verified=1&two_factor_challenge=email-token');
    await expect(page).toHaveURL(/\/login\/two-factor$/);
    await expect(page.getByText('You signed in with the link in your email.')).toBeVisible();

    // POST /api/auth/users/verify answers 403 TWO_FACTOR_REQUIRED; finishing gives the legacy body (access_token only).
    const tester = savedSession('tester@localtest.dev');
    await page.route('**/api/auth/users/verify', (route) => route.fulfill(challenge403('key-token')));
    await page.route('**/api/auth/2fa/challenge', (route) => route.fulfill({
      contentType: 'application/json',
      body: JSON.stringify({ access_token: tester.token, token_type: 'Bearer', user: tester.user }),
    }));
    await page.goto('/verify?key=some-key');
    await expect(page).toHaveURL(/\/login\/two-factor$/);
    await page.getByLabel('Authentication code').fill('123456');
    await page.getByRole('button', { name: 'Verify' }).click();
    await expect(page).toHaveURL(/\/chat\/new$/);
    expect(JSON.parse((await page.evaluate(() => localStorage.getItem('auth')))!).token).toBe(tester.token);
  });

  test('a signed-in browser of an account being deleted is signed out (stubbed 403 ACCOUNT_DELETED)', async ({ page }) => {
    await page.addInitScript((sess) => {
      if (sessionStorage.getItem('p3-seeded')) return;
      sessionStorage.setItem('p3-seeded', '1');
      localStorage.setItem('auth', JSON.stringify(sess));
    }, savedSession('tester@localtest.dev'));
    await page.route((url) => url.pathname === '/api/chats', (route) => route.fulfill({
      status: 403, contentType: 'application/json', body: JSON.stringify({ code: 'ACCOUNT_DELETED', message: 'x' }),
    }));
    await page.goto('/chat/new');
    await expect(page).toHaveURL(/\/login$/);
    await expect(page.getByTestId('login-notice')).toContainText('Your account is being deleted.');
    expect(await page.evaluate(() => localStorage.getItem('auth'))).toBeNull();
  });

  test('the challenge screen fits a 375px phone', async ({ page }) => {
    await page.setViewportSize({ width: 375, height: 740 });
    await page.route('**/api/auth/login', (route) => route.fulfill(challenge403()));
    await page.goto('/login');
    await page.getByLabel('Email address').fill('someone@localtest.dev');
    await page.locator('#password').fill('whatever');
    await page.getByRole('button', { name: /sign in/i }).click();
    await expect(page).toHaveURL(/\/login\/two-factor$/);
    await expect(page.getByLabel('Authentication code')).toBeVisible();
    await noSidewaysScroll(page);
  });
});

// ─── A07: sessions ──────────────────────────────────────────────────────────────

test.describe('sessions (A07)', () => {
  test('lists this browser first, signs one session out, then every other one', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p3-sess');
    const mine   = await loginSession(request, s.email);
    const other1 = await loginSession(request, s.email);
    const other2 = await loginSession(request, s.email);
    await useSession(page, mine);
    await openSettings(page, 'Security');

    const rows = page.getByTestId('session-row');
    await expect(rows.first()).toContainText('This browser');
    const before = await rows.count();
    expect(before).toBeGreaterThanOrEqual(3);
    await expect(rows.filter({ hasText: 'This browser' })).toHaveCount(1);

    await rows.nth(1).getByRole('button', { name: /^Sign out / }).click();
    await expect(rows).toHaveCount(before - 1);

    await page.getByRole('button', { name: 'Sign out of all other sessions' }).click();
    const confirm = page.getByRole('alertdialog', { name: 'Sign out everywhere else?' });
    await expect(confirm.getByRole('button', { name: 'Cancel' })).toBeFocused();
    await confirm.getByRole('button', { name: 'Sign out others' }).click();
    await expect(rows).toHaveCount(1);
    await expect(page.getByText("You're not signed in anywhere else.")).toBeVisible();

    for (const t of [other1, other2]) {
      expect((await request.get(`${API_URL}/api/user/settings`, { headers: authHeaders(t) })).status()).toBe(401);
    }
    expect((await request.get(`${API_URL}/api/user/settings`, { headers: authHeaders(mine) })).status()).toBe(200);
  });

  test('Security fits a 375px phone, and a failed sessions read offers Try again (stubbed failure)', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p3-sess');
    await useSession(page, s);
    await page.setViewportSize({ width: 375, height: 740 });
    let fail = true;
    await page.route('**/api/user/sessions', (route) => (fail
      ? route.fulfill({ status: 500, contentType: 'application/json', body: JSON.stringify({ code: 'SERVER_ERROR', message: 'x' }) })
      : route.continue()));
    await openSettings(page, 'Security');
    const section = page.getByRole('region', { name: "Where you're signed in" });
    await expect(section.getByText("Couldn't load your sessions.")).toBeVisible();
    await noSidewaysScroll(page);
    fail = false;
    await section.getByRole('button', { name: 'Try again' }).click();
    await expect(section.getByTestId('sessions-list')).toBeVisible();
    await noSidewaysScroll(page);
  });
});

// ─── A15 / F021: export and delete ──────────────────────────────────────────────

test.describe('download my data (A15)', () => {
  test('request, progress while the job runs, then a ZIP download', async ({ page, request }) => {
    test.setTimeout(150_000);
    const s = await freshVerifiedSession(request, 'e2e-p3-export');
    await apiNewChat(request, s, 'Export me');
    await useSession(page, s);
    await openSettings(page, 'Your data');

    const panel = page.getByTestId('export-panel');
    await expect(panel).toHaveAttribute('data-status', 'none');
    await panel.getByRole('button', { name: 'Request export' }).click();
    // Queued/running shows progress (it may be quick); then ready, by polling.
    await expect(panel).toHaveAttribute('data-status', /queued|running|ready/);
    await expect(panel).toHaveAttribute('data-status', 'ready', { timeout: 120_000 });

    const link = panel.getByRole('link', { name: /^Download ZIP/ });
    const href = await link.getAttribute('href');
    expect(href).toBeTruthy();
    // The link may name the frontend host; the file is served by the API either way.
    const u = new URL(href!, API_URL);
    const zip = await request.get(`${API_URL}${u.pathname}${u.search}`);
    expect(zip.status()).toBe(200);
    expect((await zip.body()).subarray(0, 2).toString()).toBe('PK');
  });

  test('a second request within 24h is explained, a failed export offers to try again (stubbed states)', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p3-export');
    await useSession(page, s);
    let status = 'failed';
    await page.route('**/api/user/export/status', (route) => route.fulfill({
      contentType: 'application/json',
      body: JSON.stringify({ export_id: 'x1', status, created_at: new Date().toISOString(), expires_at: null, size_bytes: null, download_url: null }),
    }));
    await page.route('**/api/user/export', (route) => (route.request().method() === 'POST'
      ? route.fulfill({ status: 429, contentType: 'application/json', body: JSON.stringify({ code: 'EXPORT_RECENTLY_REQUESTED', message: 'x', retry_after_seconds: 7200, export_id: 'x1' }) })
      : route.continue()));

    await openSettings(page, 'Your data');
    const panel = page.getByTestId('export-panel');
    await expect(panel.getByTestId('export-failed')).toBeVisible();
    await panel.getByRole('button', { name: 'Try the export again' }).click();
    await expect(panel.getByTestId('export-message')).toHaveText('You asked for an export in the last 24 hours. You can ask again in about 2 hours.');

    status = 'running';
    await page.reload();
    await page.getByRole('button', { name: 'Your data', exact: true }).click();
    await expect(page.getByTestId('export-working')).toContainText('Preparing your export');
  });
});

test.describe('delete account (A15)', () => {
  test('with 2FA on: a wrong code is refused, then the account is deleted and sign-in says so', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p3-del');
    const { secret } = await enable2fa(request, s);
    // Seed the session once per tab: useSession would put it back on the post-delete page load.
    await page.addInitScript((sess) => {
      if (sessionStorage.getItem('p3-seeded')) return;
      sessionStorage.setItem('p3-seeded', '1');
      localStorage.setItem('auth', JSON.stringify(sess));
    }, s);
    await openSettings(page, 'Your data');

    await page.getByRole('button', { name: 'Delete account…' }).click();
    const dialog = page.getByRole('alertdialog', { name: 'Delete your account?' });
    const submit = dialog.getByRole('button', { name: 'Delete my account' });
    await dialog.getByLabel('Password').fill(E2E_PASSWORD);
    await dialog.getByLabel('Code from your authenticator app').fill(wrongCode(secret));
    await expect(submit).toBeDisabled();
    await dialog.getByLabel('Type DELETE to confirm').fill('DELETE');
    await submit.click();
    await expect(dialog.getByText("That code didn't match")).toBeVisible();

    await dialog.getByLabel('Code from your authenticator app').fill(await freshCode(secret));
    await submit.click();
    await expect(page).toHaveURL(/\/login$/);
    await expect(page.getByTestId('login-notice')).toContainText('Your account is being deleted.');
    expect(await page.evaluate(() => localStorage.getItem('auth'))).toBeNull();

    // Every token is gone at once, and sign-in is refused with the code.
    expect((await request.get(`${API_URL}/api/user/settings`, { headers: authHeaders(s) })).status()).toBe(401);
    // 403 ACCOUNT_DELETED while the deletion job is queued; once it has run (it is quick
    // since phase 4 dropped the Stripe subscription step) the account no longer exists.
    const login = await apiLogin(request, s.email);
    const { code } = await login.json();
    expect([[403, 'ACCOUNT_DELETED'], [401, 'INVALID_CREDENTIALS']]).toContainEqual([login.status(), code]);
  });

  test('without 2FA: a wrong password is shown on the field; a stale 2FA read asks for the code (stubbed 422)', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p3-del');
    await useSession(page, s);
    await openSettings(page, 'Your data');
    await page.getByRole('button', { name: 'Delete account…' }).click();
    const dialog = page.getByRole('alertdialog', { name: 'Delete your account?' });
    await expect(dialog.getByLabel('Code from your authenticator app')).toHaveCount(0);
    await dialog.getByLabel('Password').fill('wrong-password');
    await dialog.getByLabel('Type DELETE to confirm').fill('DELETE');
    await dialog.getByRole('button', { name: 'Delete my account' }).click();
    await expect(dialog.getByText("That password isn't right.")).toBeVisible();

    await page.route('**/api/user', (route) => (route.request().method() === 'DELETE'
      ? route.fulfill({ status: 422, contentType: 'application/json', body: JSON.stringify({ code: 'TWO_FACTOR_REQUIRED_FOR_DELETE', message: 'x' }) })
      : route.continue()));
    await dialog.getByLabel('Password').fill(E2E_PASSWORD);
    await dialog.getByRole('button', { name: 'Delete my account' }).click();
    await expect(dialog.getByLabel('Code from your authenticator app')).toBeVisible();
    await expect(dialog.getByRole('button', { name: 'Delete my account' })).toBeDisabled();
    await dialog.getByRole('button', { name: 'Cancel' }).click();
    // Nothing was deleted.
    expect((await request.get(`${API_URL}/api/user/settings`, { headers: authHeaders(s) })).status()).toBe(200);
  });
});

// ─── A16 / F008: snapshot share links ───────────────────────────────────────────

async function sharedPage(context: BrowserContext, shareUrl: string): Promise<Page> {
  const viewer = await context.browser()!.newContext({ baseURL: BASE_URL });
  const p = await viewer.newPage();
  await p.goto(new URL(shareUrl).pathname);
  return p;
}

test.describe('share links (A16)', () => {
  test('create, copy, snapshot cutoff, update link, stop sharing; the viewer is noindex', async ({ page, request, context }) => {
    test.setTimeout(120_000);
    const s = await freshVerifiedSession(request, 'e2e-p3-share');
    await useSession(page, s);
    await context.grantPermissions(['clipboard-read', 'clipboard-write']);
    await page.goto('/chat/new');
    await sendAndWait(page, 'share me one', /You said: share me one/);
    const chatId = chatIdOf(page);

    await page.getByRole('button', { name: 'Share chat' }).click();
    const dialog = page.getByRole('dialog', { name: 'Share chat' });
    await expect(dialog.getByTestId('share-none')).toBeVisible();
    const post = page.waitForRequest((r) => r.method() === 'POST' && r.url().endsWith(`/api/chats/${chatId}/share`));
    await dialog.getByRole('button', { name: 'Create link' }).click();
    await post;
    await expect(dialog.getByTestId('share-status')).toContainText('Shared, last updated');
    const shareUrl = await dialog.getByLabel('Link', { exact: true }).inputValue();
    expect(shareUrl).toMatch(/\/shared\/[A-Za-z0-9_-]+$/);
    expect(shareUrl).not.toContain('potatochat.com');
    await dialog.getByRole('button', { name: 'Copy link' }).click();
    expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(shareUrl);
    await dialog.getByRole('button', { name: 'Close' }).click();

    // The chat menu says it's shared.
    await page.getByRole('button', { name: 'More chat options' }).click();
    await expect(page.getByTestId('menu-share-status')).toContainText('Shared, last updated');
    await page.keyboard.press('Escape');

    const viewer = await sharedPage(context, shareUrl);
    await expect(viewer.locator('head meta[name="robots"]')).toHaveAttribute('content', /noindex/);
    await expect(viewer.locator('[data-message-role="user"]', { hasText: 'share me one' })).toBeVisible();
    await expect(viewer.getByRole('button', { name: /Branch|Edit|Good reply/ })).toHaveCount(0);

    // A later message is not in the snapshot until the link is updated.
    await sendAndWait(page, 'after the link', /You said: after the link/);
    await viewer.reload();
    await expect(viewer.locator('[data-message-role="user"]', { hasText: 'share me one' })).toBeVisible();
    await expect(viewer.getByText('after the link')).toHaveCount(0);

    await page.getByRole('button', { name: /Share chat/ }).click();
    await dialog.getByRole('button', { name: 'Update link' }).click();
    await expect(page.getByText('Link updated to include the latest messages')).toBeVisible();
    expect(await dialog.getByLabel('Link', { exact: true }).inputValue()).toBe(shareUrl);
    await viewer.reload();
    await expect(viewer.locator('[data-message-role="user"]', { hasText: 'after the link' })).toBeVisible();

    await dialog.getByRole('button', { name: 'Stop sharing' }).click();
    await dialog.getByRole('button', { name: 'Stop sharing' }).click();
    await expect(dialog.getByTestId('share-none')).toBeVisible();
    await viewer.reload();
    await expect(viewer.getByTestId('shared-error')).toHaveAttribute('data-code', 'SHARE_REVOKED');
    await expect(viewer.getByRole('heading', { name: 'Sharing was turned off' })).toBeVisible();

    await viewer.goto('/shared/doesnotexist000');
    await expect(viewer.getByTestId('shared-error')).toHaveAttribute('data-code', 'SHARE_NOT_FOUND');
    await viewer.context().close();
  });

  test('the viewer shows a retry when offline, and the share dialog fits 375px (stubbed share read)', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p3-share');
    const chatId = await apiNewChat(request, s, 'Narrow share');
    await useSession(page, s);
    await page.setViewportSize({ width: 375, height: 740 });
    await page.route((url) => url.pathname === `/api/chats/${chatId}` && url.searchParams.get('limit') === '1', (route) => route.fulfill({
      contentType: 'application/json',
      body: JSON.stringify({ id: chatId, _id: chatId, title: 'Narrow share', messages: [], has_more: false,
        share: { token: 'tok', share_url: 'http://localhost:3000/shared/a-rather-long-token-value-for-a-narrow-screen', updated_at: new Date().toISOString() } }),
    }));
    await page.goto(`/chat/${chatId}`);
    await page.getByRole('button', { name: /Share chat/ }).click();
    await expect(page.getByRole('dialog', { name: 'Share chat' }).getByTestId('share-active')).toBeVisible();
    await noSidewaysScroll(page);

    // The viewer: a failed request offers Try again, offline says so, and back online it loads.
    await page.route('**/api/shared/**', (route) => route.abort('internetdisconnected'));
    await page.goto('/shared/anything');
    await expect(page.getByTestId('shared-error')).toHaveAttribute('data-code', 'error');
    await page.context().setOffline(true);
    await page.getByRole('button', { name: 'Try again' }).click();
    await expect(page.getByTestId('shared-error')).toHaveAttribute('data-code', 'offline');
    await expect(page.getByRole('heading', { name: "You're offline" })).toBeVisible();
    await noSidewaysScroll(page);
    await page.context().setOffline(false);
    await page.unroute('**/api/shared/**');
    await page.getByRole('button', { name: 'Try again' }).click();
    await expect(page.getByTestId('shared-error')).toHaveAttribute('data-code', 'SHARE_NOT_FOUND');
  });
});

// ─── F010: move to project ──────────────────────────────────────────────────────

test.describe('move to project (F010)', () => {
  test('move in, current one ticked, remove, and into a new project', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p3-move');
    const projectId = await apiProject(request, s, 'Alpha project');
    const chatId = await apiNewChat(request, s, 'Movable chat');
    await useSession(page, s);
    await page.goto(`/chat/${chatId}`);

    const openMove = async () => {
      await page.getByRole('button', { name: 'More chat options' }).click();
      await page.getByRole('menuitem', { name: /Move to/ }).click();
      return page.getByRole('dialog', { name: 'Move to project' });
    };

    let dialog = await openMove();
    await dialog.getByRole('button', { name: /Alpha project/ }).click();
    await expect(page.getByText('Moved to Alpha project')).toBeVisible();
    await expect.poll(async () => (await apiChat(request, s, chatId)).project_id).toBe(projectId);

    dialog = await openMove();
    await expect(dialog.getByRole('button', { name: /Alpha project/ })).toHaveAttribute('aria-current', 'true');
    await dialog.getByRole('button', { name: 'Remove from project' }).click();
    await expect(page.getByText('Removed from project')).toBeVisible();
    await expect.poll(async () => (await apiChat(request, s, chatId)).project_id).toBeNull();

    dialog = await openMove();
    await dialog.getByRole('button', { name: 'New project' }).click();
    const form = page.getByRole('dialog', { name: 'New project' });
    await form.getByLabel('Name', { exact: true }).fill('Beta project');
    await form.getByRole('button', { name: 'Create project' }).click();
    await expect(page.getByText('Moved to Beta project')).toBeVisible();
    await expect(page).toHaveURL(new RegExp(`/chat/${chatId}$`));
    await expect.poll(async () => (await apiChat(request, s, chatId)).project_id).not.toBeNull();
  });

  test('a project that is gone answers PROJECT_NOT_FOUND and the list reloads (stubbed 404)', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p3-move');
    await apiProject(request, s, 'Ghost project');
    const chatId = await apiNewChat(request, s, 'Ghost move');
    await useSession(page, s);
    await page.route(`**/api/chats/${chatId}/move`, (route) => route.fulfill({
      status: 404, contentType: 'application/json', body: JSON.stringify({ code: 'PROJECT_NOT_FOUND', message: 'x' }),
    }));
    await page.goto(`/chat/${chatId}`);
    await page.getByRole('button', { name: 'More chat options' }).click();
    await page.getByRole('menuitem', { name: /Move to/ }).click();
    const reload = page.waitForRequest((r) => r.method() === 'GET' && /\/api\/projects(\?|$)/.test(r.url()));
    await page.getByRole('dialog', { name: 'Move to project' }).getByRole('button', { name: /Ghost project/ }).click();
    await expect(page.getByText('That project no longer exists.')).toBeVisible();
    await reload;
  });

  test('another user\'s project is refused with PROJECT_NOT_FOUND by the API', async ({ request }) => {
    const owner = await freshVerifiedSession(request, 'e2e-p3-move');
    const other  = await freshVerifiedSession(request, 'e2e-p3-move');
    const theirs = await apiProject(request, other, 'Not yours');
    const chatId = await apiNewChat(request, owner, 'Mine');
    const res = await request.patch(`${API_URL}/api/chats/${chatId}/move`, { headers: authHeaders(owner), data: { project_id: theirs } });
    expect(res.status()).toBe(404);
    expect((await res.json()).code).toBe('PROJECT_NOT_FOUND');
  });
});

// ─── F006: edit and branch into a new chat ──────────────────────────────────────

test.describe('edit and branch (F006)', () => {
  test('Branch from here on a reply opens a new chat up to that reply; the original is unchanged', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p3-branch');
    await useSession(page, s);
    await page.goto('/chat/new');
    await sendAndWait(page, 'first branch turn', /You said: first branch turn/);
    await sendAndWait(page, 'second branch turn', /You said: second branch turn/);
    const original = chatIdOf(page);
    await expect(assistant(page)).toHaveCount(2);

    const firstReply = assistant(page).first();
    await firstReply.hover();
    await expect(firstReply.getByRole('button', { name: 'Branch from here' })).not.toHaveAttribute('aria-disabled', 'true');
    const branch = page.waitForRequest((r) => r.method() === 'POST' && r.url().endsWith(`/api/chats/${original}/branch`));
    await firstReply.getByRole('button', { name: 'Branch from here' }).click();
    expect((await branch).postDataJSON()).toMatchObject({ mode: 'branch', from_message_id: expect.stringMatching(/^[0-9a-f]{24}$/) });

    await expect(page).not.toHaveURL(new RegExp(`/chat/${original}$`));
    const copy = chatIdOf(page);
    await expect(assistant(page)).toHaveCount(1);
    await expect(userMsg(page)).toHaveCount(1);
    await expect(userMsg(page)).toContainText('first branch turn');
    await expect(page.getByRole('link', { name: /\(branch\)/ }).first()).toBeVisible();

    const fresh = await apiChat(request, s, copy);
    expect(fresh.branched_from?.chat_id).toBe(original);
    expect((await apiChat(request, s, original)).messages).toHaveLength(4);
  });

  test('Edit sends the changed text in a new chat (keyboard); the original keeps its text', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p3-branch');
    await useSession(page, s);
    await page.goto('/chat/new');
    await sendAndWait(page, 'keep this one', /You said: keep this one/);
    await sendAndWait(page, 'edit me please', /You said: edit me please/);
    const original = chatIdOf(page);

    const target = userMsg(page).filter({ hasText: 'edit me please' });
    await target.hover();
    // Saved (server id) before Edit is offered: right after a send it is still optimistic.
    await expect(target.getByRole('button', { name: 'Edit message' })).not.toHaveAttribute('aria-disabled', 'true');
    await target.getByRole('button', { name: 'Edit message' }).click();
    const box = page.getByRole('textbox', { name: 'Edit message' });
    await expect(box).toBeFocused();
    await expect(box).toHaveValue('edit me please');

    // Escape cancels without a request.
    await page.keyboard.press('Escape');
    await expect(box).toHaveCount(0);
    await target.hover();
    await target.getByRole('button', { name: 'Edit message' }).click();

    await box.fill('edited text here');
    const branch = page.waitForRequest((r) => r.method() === 'POST' && r.url().endsWith(`/api/chats/${original}/branch`));
    const sent   = page.waitForRequest((r) => r.method() === 'POST' && /\/api\/chats\/[0-9a-f]{24}\/messages$/.test(r.url()));
    await page.keyboard.press('Control+Enter');
    expect((await branch).postDataJSON()).toMatchObject({ mode: 'edit' });
    const msgReq = await sent;
    expect(msgReq.url()).not.toContain(original);
    expect(msgReq.postDataJSON()).toMatchObject({ content: 'edited text here', durable: true });

    await expect(assistant(page).filter({ hasText: 'You said: edited text here' })).toBeVisible();
    const copy = chatIdOf(page);
    expect(copy).not.toBe(original);
    await expect(userMsg(page)).toHaveCount(2);
    await expect(page.getByText('edit me please')).toHaveCount(0);

    // Sent once: a reload doesn't send it again.
    await page.reload();
    await expect(assistant(page)).toHaveCount(2);
    const after = await apiChat(request, s, copy);
    expect(after.messages.map((m) => m.content).filter((c) => c === 'edited text here')).toHaveLength(1);
    const before = await apiChat(request, s, original);
    expect(before.messages.map((m) => m.content)).toContain('edit me please');
    expect(before.messages).toHaveLength(4);
  });

  test('every new icon button on the chat page has a name, with the menu open', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p3-branch');
    await useSession(page, s);
    await page.goto('/chat/new');
    await sendAndWait(page, 'label sweep three', /You said: label sweep three/);
    await page.getByRole('button', { name: 'More chat options' }).click();
    await expect(page.getByRole('menu', { name: 'Chat options' })).toBeVisible();
    const unnamed = await page.evaluate(() => Array.from(document.querySelectorAll('button, [role="button"], [role="menuitem"]'))
      .filter((el) => ((el.getAttribute('aria-label') ?? '') + (el.textContent ?? '') + (el.getAttribute('title') ?? '')).trim() === '')
      .map((el) => el.outerHTML.slice(0, 160)));
    expect(unnamed).toEqual([]);
    for (const name of ['Copy message', 'Edit message', 'Branch from here']) {
      await expect(userMsg(page).first().getByRole('button', { name })).toHaveCount(1);
    }
  });
});

// ─── G04: Your data ─────────────────────────────────────────────────────────────

test.describe('your data (G04)', () => {
  test('public /data lists the processors and AI providers from the API, signed out, at 375px', async ({ page, request }) => {
    const res = await request.get(`${API_URL}/api/privacy/processors`, { headers: { Accept: 'application/json' } });
    expect(res.status(), await res.text()).toBe(200);
    const api = await res.json() as { processors: { name: string }[]; ai_providers: { provider: string }[]; training_opt_out: boolean };

    await page.setViewportSize({ width: 375, height: 740 });
    await page.goto('/data');
    await expect(page.getByRole('heading', { name: 'Your data', level: 1 })).toBeVisible();
    await expect(page.getByTestId('what-we-store')).toBeVisible();
    for (const p of api.processors) await expect(page.getByTestId('processor-list')).toContainText(p.name);
    // Slugs (`anthropic`) are shown as names (`Anthropic`).
    for (const p of api.ai_providers) await expect(page.getByTestId('ai-provider-list')).toContainText(p.provider, { ignoreCase: true });
    if (api.training_opt_out) await expect(page.getByTestId('ai-providers-intro')).toContainText('OpenRouter');
    await expect(page.getByRole('link', { name: 'Sign in to request it' })).toBeVisible();
    await noSidewaysScroll(page);
  });

  test('loading, error and retry on /data (stubbed: slow, then failing, read)', async ({ page }) => {
    let fail = true;
    await page.route('**/api/privacy/processors', async (route) => {
      await new Promise((r) => setTimeout(r, 600));
      if (fail) await route.fulfill({ status: 500, contentType: 'application/json', body: JSON.stringify({ code: 'SERVER_ERROR', message: 'x' }) });
      else await route.fulfill({ contentType: 'application/json', body: JSON.stringify({ processors: [], ai_providers: [], training_opt_out: false }) });
    });
    await page.goto('/data');
    await expect(page.getByTestId('processors-loading')).toBeVisible();
    await expect(page.getByTestId('processors-error')).toBeVisible();
    fail = false;
    await page.getByRole('button', { name: 'Try again' }).click();
    await expect(page.getByText('No outside services are listed.')).toBeVisible();
    await expect(page.getByText('No AI models are switched on right now.')).toBeVisible();
  });

  test('Settings › Your data deep link shows export, delete and the processors; fits 375px', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p3-data');
    await useSession(page, s);
    await page.setViewportSize({ width: 375, height: 740 });
    await page.goto('/settings?section=data');
    await expect(page.getByRole('heading', { name: 'Your data', level: 2 })).toBeVisible();
    await expect(page.getByRole('region', { name: 'Download your data' })).toBeVisible();
    await expect(page.getByRole('region', { name: 'Delete your account' })).toBeVisible();
    await expect(page.getByTestId('processors').or(page.getByTestId('processors-error'))).toBeVisible();
    await noSidewaysScroll(page);
  });
});
