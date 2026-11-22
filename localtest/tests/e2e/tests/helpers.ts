import * as fs from 'node:fs';
import * as path from 'node:path';
import { expect, type Page, type APIRequestContext } from '@playwright/test';
import { API_URL, FAKEAI_URL } from '../guard';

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
