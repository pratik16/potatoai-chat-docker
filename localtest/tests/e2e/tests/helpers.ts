import * as fs from 'node:fs';
import * as path from 'node:path';
import { expect, type Page, type APIRequestContext } from '@playwright/test';
import { API_URL, FAKEAI_URL, MAILHOG_URL } from '../guard';

export const PASSWORD = 'Admin@321';
const AUTH_DIR = path.resolve(__dirname, '../.auth');

export interface Session { token: string; user: unknown }

/** A session saved by global-setup (one real login per account per run). */
export function savedSession(email: string): Session {
  return JSON.parse(fs.readFileSync(path.join(AUTH_DIR, `${email}.json`), 'utf8')) as Session;
}

/** Signs the browser in the way the app persists it: localStorage `auth`. */
export async function useSession(page: Page, session: Session): Promise<void> {
  await page.addInitScript((s) => {
    window.localStorage.setItem('auth', JSON.stringify(s));
  }, session);
}

/** A unique throwaway address, so reruns never collide on "email taken". */
export function uniqueEmail(prefix: string): string {
  return `${prefix}-${Date.now()}-${Math.floor(Math.random() * 1e6)}@localtest.dev`;
}

/**
 * A random TEST-NET-3 (203.0.113.0/24) client address. The localtest API trusts the
 * Docker hop's X-Forwarded-For, and every host request without one shares a single IP,
 * so specs that register users or burn login attempts send their own. That keeps them
 * off the shared per-IP buckets (register: 20/hour, login: 30/min) other users rely on.
 */
export function randomClientIp(): string {
  return `203.0.113.${1 + Math.floor(Math.random() * 254)}`;
}

/** Sends a random X-Forwarded-For on every request this page makes (through the preview proxy). */
export async function useOwnClientIp(page: Page): Promise<string> {
  const ip = randomClientIp();
  await page.setExtraHTTPHeaders({ 'X-Forwarded-For': ip });
  return ip;
}

/** Registers a fresh (unverified) account through the API and returns its session. */
export async function registerViaApi(request: APIRequestContext, email: string): Promise<Session & { requires_verification?: boolean }> {
  const res = await request.post(`${API_URL}/api/auth/users/register`, {
    headers: { Accept: 'application/json', 'X-Forwarded-For': randomClientIp() },
    data: { name: 'E2E', email, password: 'E2e-pass-123', password_confirmation: 'E2e-pass-123' },
  });
  expect(res.status(), await res.text()).toBe(201);
  return res.json();
}

export async function send(page: Page, text: string): Promise<void> {
  const box = page.locator('textarea');
  await box.fill(text);
  await box.press('Enter');
}

interface FakeCall { marker?: string | null; status?: number | string; mode?: string; stream?: boolean; ts: number }

/**
 * Chat calls the fake AI received since `sinceMs` (Date.now() at test start). The log
 * is shared with other users of the stack, so it is filtered by time, never reset.
 */
export async function fakeChatCallsSince(request: APIRequestContext, sinceMs: number, marker?: string): Promise<FakeCall[]> {
  const res = await request.get(`${FAKEAI_URL}/__calls`);
  expect(res.ok()).toBeTruthy();
  const calls = (await res.json()) as FakeCall[];
  return calls.filter((c) => c.mode === 'chat' && c.ts * 1000 >= sinceMs && (marker === undefined || c.marker === marker));
}

/**
 * Like useSession, but only seeds localStorage when it is empty, so what the app
 * itself writes there (a settings change, say) survives page.goto() and reload.
 */
export async function useSessionOnce(page: Page, session: Session): Promise<void> {
  await page.addInitScript((s) => {
    if (!window.localStorage.getItem('auth')) window.localStorage.setItem('auth', JSON.stringify(s));
  }, session);
}

/** Bearer headers for direct API calls as a saved session. */
export function authHeaders(session: Session): Record<string, string> {
  return { Authorization: `Bearer ${session.token}`, Accept: 'application/json' };
}

/** Sends `text` and waits for the fake AI's echo of it to finish streaming. */
export async function sendAndWait(page: Page, text: string, echo: RegExp): Promise<void> {
  await send(page, text);
  await expect(page.locator('[data-message-role="assistant"]', { hasText: echo })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Stop generating' })).toHaveCount(0);
}

/**
 * A brand-new, verified account (50 free credits) with its own 100 messages/hour budget,
 * so message-heavy specs don't eat tester@'s. Registers through the API from a random
 * client IP, follows the verification link from Mailhog, and returns the session the
 * verify endpoint hands back. Adds one e2e-* user per call.
 */
export async function freshVerifiedSession(request: APIRequestContext, prefix = 'e2e-p2'): Promise<Session & { email: string }> {
  const email = uniqueEmail(prefix);
  await registerViaApi(request, email);

  let key: string | undefined;
  await expect.poll(async () => {
    const res = await request.get(`${MAILHOG_URL}/api/v2/search?kind=to&query=${encodeURIComponent(email)}`);
    if (!res.ok()) return undefined;
    const body = await res.json() as { items: Array<{ Content: { Body: string } }> };
    // Quoted-printable: undo soft line breaks and "=3D" before looking for the key.
    const text = (body.items[0]?.Content.Body ?? '').replace(/=\r?\n/g, '').replace(/=3D/g, '=');
    key = text.match(/verify\?key=([A-Za-z0-9._%-]+)/)?.[1];
    return key;
  }, { timeout: 20_000, message: `verification email for ${email}` }).toBeTruthy();

  const res = await request.post(`${API_URL}/api/auth/users/verify`, {
    headers: { Accept: 'application/json' },
    data: { key },
  });
  expect(res.status(), await res.text()).toBe(200);
  const body = await res.json() as { access_token: string; user: unknown };
  return { token: body.access_token, user: body.user, email };
}
