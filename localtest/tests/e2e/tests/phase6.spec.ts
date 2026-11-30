import * as fs from 'node:fs';
import * as path from 'node:path';
import { test, expect, type Browser, type Page, type APIRequestContext, type Locator } from '@playwright/test';
import { API_URL } from '../guard';
import { authHeaders, freshVerifiedSession, savedSession, sendAndWait, useSession, type Session } from './helpers';

const TESTER = 'tester@localtest.dev';

/**
 * Replica phase 6, web: the familiar layout in our own design (U14). Contract:
 * replica/contracts/phase6.md. Real localtest API and fake AI throughout; the only stub is
 * the browser's SpeechRecognition for the voice-typing screenshot (a headless browser has
 * no microphone).
 *
 * Every layout check runs at 1440, 1024, 768 and 375 px, in light and in dark. The
 * screenshots of the six mockup states are saved for the owner to compare with the mockup
 * (screenshots/phase6/); they are not compared pixel by pixel.
 */

const SHOTS = path.resolve(__dirname, '../screenshots/phase6');
const WIDTHS = [1440, 1024, 768, 375] as const;
const THEMES = ['dark', 'light'] as const;
type Theme = typeof THEMES[number];

const assistant = (page: Page) => page.locator('[data-message-role="assistant"]');
const userMsg   = (page: Page) => page.locator('[data-message-role="user"]');
const composer  = (page: Page) => page.getByTestId('composer');
const textarea  = (page: Page) => page.locator('textarea[data-composer]');
const sidebar   = (page: Page) => page.locator('aside#app-sidebar');
const rand = () => Math.random().toString(36).slice(2, 8);

/** Contract §1, the potato scheme. */
const PAGE_BG   = { dark: 'rgb(13, 13, 13)', light: 'rgb(255, 255, 255)' };
const BUBBLE_BG = { dark: 'rgb(38, 38, 38)', light: 'rgb(241, 241, 244)' };
const SIDEBAR_BG = { dark: 'rgb(23, 23, 23)', light: 'rgb(247, 247, 248)' };

async function putSettings(request: APIRequestContext, s: Session, data: Record<string, unknown>) {
  const res = await request.put(`${API_URL}/api/user/settings`, { headers: authHeaders(s), data });
  expect(res.ok(), await res.text()).toBeTruthy();
}

async function settingsOf(request: APIRequestContext, s: Session) {
  const res = await request.get(`${API_URL}/api/user/settings`, { headers: authHeaders(s) });
  expect(res.ok(), await res.text()).toBeTruthy();
  return res.json() as Promise<Record<string, unknown>>;
}

/** A fresh account in `theme`, token counts on (the U13 cost line), notices already seen. */
async function themedSession(request: APIRequestContext, theme: Theme): Promise<Session> {
  const s = await freshVerifiedSession(request, `e2e-p6-${theme}`);
  await putSettings(request, s, { theme, show_token_count: true });
  await request.post(`${API_URL}/api/user/auto-tip-seen`, { headers: authHeaders(s) });
  const user = { ...(s.user as Record<string, unknown>), theme, show_token_count: true, auto_tip_seen_at: new Date().toISOString() };
  return { ...s, user };
}

/**
 * A computed colour as "rgb(r, g, b)" or "rgba(r, g, b, a)". The tokens are color-mix()
 * (so opacity modifiers work), which Chromium reports as color(srgb …), not rgb().
 */
async function colourOf(l: Locator, prop: 'background-color' | 'color'): Promise<string> {
  const raw = await l.evaluate((el, p) => getComputedStyle(el).getPropertyValue(p), prop);
  let parts: number[];
  const srgb = raw.match(/^color\(srgb ([^)]+)\)$/);
  if (srgb) {
    const p = srgb[1].split(/[\s/]+/).filter(Boolean).map(Number);
    parts = [p[0] * 255, p[1] * 255, p[2] * 255, p[3] ?? 1];
  } else {
    const p = (raw.match(/^rgba?\(([^)]+)\)$/)?.[1] ?? '').split(/[\s,/]+/).filter(Boolean).map(Number);
    parts = [p[0], p[1], p[2], p[3] ?? 1];
  }
  const [r, g, b] = parts.slice(0, 3).map((v) => Math.round(v));
  return parts[3] < 1 ? `rgba(${r}, ${g}, ${b}, ${Number(parts[3].toFixed(2))})` : `rgb(${r}, ${g}, ${b})`;
}

async function expectColour(l: Locator, prop: 'background-color' | 'color', want: string) {
  await expect.poll(() => colourOf(l, prop), { message: `${prop}` }).toBe(want);
}

async function noSidewaysScroll(page: Page) {
  const { scrollWidth, innerWidth } = await page.evaluate(() => ({
    scrollWidth: document.documentElement.scrollWidth, innerWidth: window.innerWidth,
  }));
  expect(scrollWidth, 'no horizontal scroll').toBeLessThanOrEqual(innerWidth);
}

async function box(l: Locator) {
  const b = await l.boundingBox();
  expect(b, 'element has a box').not.toBeNull();
  return b!;
}

/** ≥44 px touch target (contract §2). `rowOnly`: full-width rows only need the height. */
async function atLeast44(l: Locator, name: string, rowOnly = false) {
  const b = await box(l);
  expect(b.height, `${name} height`).toBeGreaterThanOrEqual(43.5);
  if (!rowOnly) expect(b.width, `${name} width`).toBeGreaterThanOrEqual(43.5);
}

/** The memory notice is not part of these layouts; dismiss it if it shows. */
async function dismissNotices(page: Page) {
  const notice = page.getByTestId('memory-notice');
  if (await notice.isVisible().catch(() => false)) {
    await notice.getByRole('button', { name: 'Got it' }).click();
    await expect(notice).toHaveCount(0);
  }
  const tip = page.getByTestId('auto-tip');
  if (await tip.isVisible().catch(() => false)) {
    await tip.getByRole('button', { name: 'Got it' }).click();
    await expect(tip).toHaveCount(0);
  }
}

/**
 * Every visible text on the page against the background it is drawn on, as WCAG computes
 * it: ≥4.5:1. Disabled controls are exempt (WCAG 1.4.3), as is the hidden screen-reader text.
 */
async function contrastFailures(page: Page): Promise<string[]> {
  return page.evaluate(() => {
    type RGBA = [number, number, number, number];
    const parse = (c: string): RGBA | null => {
      let m = c.match(/^rgba?\(([^)]+)\)$/);
      if (m) {
        const p = m[1].split(/[\s,/]+/).filter(Boolean).map(Number);
        return [p[0], p[1], p[2], p[3] ?? 1];
      }
      m = c.match(/^color\(srgb ([^)]+)\)$/);
      if (m) {
        const p = m[1].split(/[\s/]+/).filter(Boolean).map(Number);
        return [p[0] * 255, p[1] * 255, p[2] * 255, p[3] ?? 1];
      }
      return null;
    };
    const over = (top: RGBA, under: RGBA): RGBA => {
      const a = top[3];
      return [top[0] * a + under[0] * (1 - a), top[1] * a + under[1] * (1 - a), top[2] * a + under[2] * (1 - a), 1];
    };
    const lum = (c: RGBA) => {
      const f = (v: number) => { const s = v / 255; return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4; };
      return 0.2126 * f(c[0]) + 0.7152 * f(c[1]) + 0.0722 * f(c[2]);
    };
    const ratio = (a: RGBA, b: RGBA) => {
      const [x, y] = [lum(a), lum(b)];
      return (Math.max(x, y) + 0.05) / (Math.min(x, y) + 0.05);
    };
    /** The colour behind `el`: its own and its ancestors' backgrounds, composited. */
    const backdrop = (el: Element | null): RGBA => {
      const layers: RGBA[] = [];
      for (let n = el; n; n = n.parentElement) {
        const bg = parse(getComputedStyle(n).backgroundColor);
        if (bg && bg[3] > 0) { layers.push(bg); if (bg[3] >= 1) break; }
      }
      let c: RGBA = parse(getComputedStyle(document.body).backgroundColor) ?? [255, 255, 255, 1];
      for (let i = layers.length - 1; i >= 0; i--) c = over(layers[i], c);
      return c;
    };
    const fails: string[] = [];
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    const seen = new Set<Element>();
    for (let t = walker.nextNode(); t; t = walker.nextNode()) {
      const el = t.parentElement;
      if (!el || seen.has(el) || !t.textContent?.trim()) continue;
      seen.add(el);
      if (el.closest('[disabled], [aria-disabled="true"], .sr-only, svg, .katex')) continue;
      const r = el.getBoundingClientRect();
      if (r.width < 1 || r.height < 1 || r.bottom < 0 || r.top > innerHeight || r.right < 0 || r.left > innerWidth) continue;
      const cs = getComputedStyle(el);
      if (cs.visibility !== 'visible') continue;
      let hidden = false;
      for (let n: Element | null = el; n; n = n.parentElement) {
        if (Number(getComputedStyle(n).opacity) < 0.99) { hidden = true; break; }
      }
      if (hidden) continue; // fading in/out (hover-revealed actions): measured when shown
      const fg = parse(cs.color);
      if (!fg) continue;
      const bg = backdrop(el);
      const c = ratio(over(fg, bg), bg);
      if (c < 4.5) fails.push(`${c.toFixed(2)}:1 "${t.textContent.trim().slice(0, 40)}" ${cs.color} on rgb(${bg.slice(0, 3).map(Math.round).join(',')})`);
    }
    return fails;
  });
}

// ─── Layout at every width, light and dark ─────────────────────────────────────────

for (const theme of THEMES) {
  test.describe(`layout, ${theme}`, () => {
    let s: Session;
    test.beforeAll(async ({ request }) => { s = await themedSession(request, theme); });

    for (const width of WIDTHS) {
      const phone = width < 768;

      test(`${width}px: sidebar, centred composer that docks, bubbles, actions, cost line, 44px targets`, async ({ page }) => {
        test.setTimeout(120_000);
        await page.setViewportSize({ width, height: phone ? 812 : 900 });
        await useSession(page, s);
        await page.goto('/chat/new');
        await dismissNotices(page);

        // The potato scheme in the chosen mode.
        await expect(page.locator('html')).toHaveAttribute('data-color-scheme', 'potato');
        await expect(page.locator('html')).toHaveClass(theme === 'dark' ? /\bdark\b/ : /^(?!.*\bdark\b).*$/);
        await expectColour(page.locator('body'), 'background-color', PAGE_BG[theme]);

        // Sidebar: 260px column on a wide screen, an overlay drawer under 768px.
        if (phone) {
          await expect(sidebar(page)).toBeHidden();
          const open = page.getByRole('button', { name: 'Open sidebar' });
          await atLeast44(open, 'Open sidebar');
          await open.click();
          await expect(sidebar(page)).toBeVisible();
          await expect.poll(async () => (await box(sidebar(page))).x, { message: 'drawer slid in' }).toBe(0);
          const d = await box(sidebar(page));
          expect(d.width).toBeLessThanOrEqual(Math.min(318, width * 0.85) + 0.5);
          await expect(page.getByTestId('sidebar-backdrop')).toBeVisible();
          await expectColour(sidebar(page), 'background-color', SIDEBAR_BG[theme]);
          await atLeast44(page.getByRole('button', { name: 'Close sidebar' }), 'Close sidebar');
          await atLeast44(sidebar(page).getByRole('link', { name: 'New chat' }), 'New chat', true);
          await atLeast44(page.getByTestId('sidebar-credits'), 'credits row', true);
          await atLeast44(page.getByTestId('account-button'), 'account button', true);
          await expect(page.getByTestId('sidebar-credits')).toHaveAttribute('href', '/usage#buy-credits');
          await noSidewaysScroll(page);
          await page.keyboard.press('Escape');
          await expect(sidebar(page)).toBeHidden();
          await expect(open).toBeFocused();
        } else {
          await expect(sidebar(page)).toBeVisible();
          const d = await box(sidebar(page));
          expect(d.x).toBe(0);
          expect(Math.round(d.width)).toBe(260);
          await expectColour(sidebar(page), 'background-color', SIDEBAR_BG[theme]);
          await expect(page.getByRole('button', { name: 'Open sidebar' })).toHaveCount(0);
          await atLeast44(page.getByRole('button', { name: 'Close sidebar' }), 'Close sidebar');
          await atLeast44(sidebar(page).getByRole('link', { name: 'New chat' }), 'New chat', true);
          await atLeast44(page.getByTestId('sidebar-credits'), 'credits row', true);
          await atLeast44(page.getByTestId('account-button'), 'account button', true);
          await expect(page.getByTestId('sidebar-credits')).toHaveAttribute('href', '/usage#buy-credits');
        }

        // Empty new chat: greeting, the composer centred under it, the 4 starter cards 2×2 below.
        const main = await box(page.locator('main'));
        const heading = page.getByRole('heading', { level: 1, name: 'What are we working on today?' });
        await expect(heading).toBeVisible();
        await expect(composer(page)).toHaveAttribute('data-variant', 'hero');
        const hero = await box(composer(page));
        const mainCentre = main.x + main.width / 2;
        expect(Math.abs(hero.x + hero.width / 2 - mainCentre), 'composer centred').toBeLessThanOrEqual(2);
        expect(hero.width).toBeLessThanOrEqual(768 + 0.5);
        expect((await box(heading)).y + (await box(heading)).height).toBeLessThanOrEqual(hero.y);
        const cards = page.getByTestId('starter-card');
        await expect(cards).toHaveCount(4);
        // The card is the list item; its whole area is the button's click target (stretched link).
        const c = await Promise.all([0, 1, 2, 3].map((i) => box(cards.nth(i).locator('xpath=ancestor::li[1]'))));
        // The button's ::after really does cover the card: a click at the card's corner reaches it.
        const hit = await cards.first().evaluate((btn) => {
          const r = btn.closest('li')!.getBoundingClientRect();
          return btn === document.elementFromPoint(r.left + 6, r.bottom - 6);
        });
        expect(hit, 'the whole card is clickable').toBe(true);
        expect(c[0].y).toBeGreaterThanOrEqual(hero.y + hero.height);
        expect(Math.abs(c[0].y - c[1].y), 'two cards per row').toBeLessThanOrEqual(1);
        expect(c[1].x).toBeGreaterThan(c[0].x + c[0].width - 1);
        expect(c[2].y).toBeGreaterThanOrEqual(c[0].y + c[0].height);
        expect(Math.abs(c[2].x - c[0].x)).toBeLessThanOrEqual(1);
        for (let i = 0; i < 4; i++) expect(c[i].height, `starter card ${i}`).toBeGreaterThanOrEqual(43.5);
        // Vertically, the hero group sits in the middle of the space (not pinned to the top).
        if (!phone) {
          const above = hero.y - main.y;
          const below = main.y + main.height - (hero.y + hero.height);
          expect(above, 'composer not at the top').toBeGreaterThan(120);
          expect(below, 'composer not at the bottom').toBeGreaterThan(120);
        }

        // Composer controls: + at the left, mic and round send at the right, 44px each.
        const attach = composer(page).getByRole('button', { name: 'Attach files' });
        const sendBtn = composer(page).getByRole('button', { name: 'Send message' });
        for (const [l, n] of [[attach, 'Attach files'], [composer(page).getByRole('button', { name: 'Prompt library' }), 'Prompt library'], [sendBtn, 'Send message']] as const) {
          await atLeast44(l, n);
        }
        expect((await box(attach)).x).toBeLessThan((await box(sendBtn)).x);
        await expect(sendBtn).toHaveCSS('border-radius', /^(22px|50%|9999px)$/);
        await atLeast44(page.getByTestId('model-picker'), 'model picker', true);
        await atLeast44(page.getByTestId('temporary-toggle'), 'Temporary chat', true);
        await expect(page.getByTestId('model-picker')).toHaveCSS('font-size', '17px');
        await expect(textarea(page)).toHaveCSS('font-size', '16px');
        await noSidewaysScroll(page);

        // The cost line sits inside the composer while something is typed.
        await textarea(page).fill('what will this cost');
        const hint = page.getByTestId('cost-hint');
        await expect(hint).toBeVisible();
        const h = await box(hint);
        const comp = await box(composer(page));
        expect(h.y).toBeGreaterThanOrEqual(comp.y);
        expect(h.y + h.height).toBeLessThanOrEqual(comp.y + comp.height);
        await expect(page.getByTestId('cost-hint-cost')).toHaveText(/^(About [\d.]+–[\d.]+ credits|Up to about [\d.]+ credits?)$/);
        await textarea(page).fill('');

        // The first message opens the chat; the composer docks at the bottom.
        const word = `layout ${width} ${theme} ${rand()}`;
        await sendAndWait(page, word, new RegExp(`You said: ${word}`));
        await expect(page).toHaveURL(/\/chat\/[0-9a-f]{24}$/);
        await expect(composer(page)).toHaveAttribute('data-variant', 'docked');
        const docked = await box(composer(page));
        const vh = page.viewportSize()!.height;
        expect(docked.y + docked.height, 'composer docked at the bottom').toBeGreaterThan(vh - 110);
        await expect(page.getByText('Replies can be wrong. Double-check anything important.')).toBeVisible();

        // User message: a soft bubble on the right of the reading column.
        const bubble = userMsg(page).getByTestId('user-bubble');
        await expectColour(bubble, 'background-color', BUBBLE_BG[theme]);
        await expect(bubble).toHaveCSS('border-top-left-radius', '22px');
        const col = await box(userMsg(page));
        const b = await box(bubble);
        expect(Math.abs(b.x + b.width - (col.x + col.width)), 'bubble on the right').toBeLessThanOrEqual(1);
        expect(b.width).toBeLessThanOrEqual(col.width * (width < 640 ? 0.85 : 0.7) + 1);
        expect(col.width).toBeLessThanOrEqual(768 + 0.5);

        // Reply: no bubble, the full reading column, the Auto line above it.
        const reply = assistant(page).first();
        await expectColour(reply, 'background-color', 'rgba(0, 0, 0, 0)');
        await expectColour(reply.locator('.prose').first(), 'background-color', 'rgba(0, 0, 0, 0)');
        const r = await box(reply);
        expect(Math.abs(r.width - col.width), 'reply spans the column').toBeLessThanOrEqual(1);
        await expect(reply.getByTestId('reply-model-auto')).toHaveText('Auto picked');
        await expect(reply.getByTestId('reply-model-name')).not.toBeEmpty();
        await expect(reply.getByTestId('reply-model')).toContainText('for this question');

        // Actions under the reply, icon-only and named, in the contract's order, then the cost text.
        await reply.hover();
        const actions = reply.getByTestId('reply-actions');
        await expect(actions).toHaveCSS('opacity', '1');
        const labels = await actions.getByRole('button').evaluateAll((els) => els.map((e) => e.getAttribute('aria-label') ?? ''));
        const order = ['Copy reply', 'Good reply', 'Bad reply', 'Regenerate reply'].map((n) => labels.indexOf(n));
        expect(order.every((i) => i >= 0), labels.join(', ')).toBe(true);
        expect([...order].sort((x, y) => x - y)).toEqual(order);
        const readAloud = labels.findIndex((l) => /read aloud/i.test(l));
        if (readAloud >= 0) expect(readAloud > order[2] && readAloud < order[3], 'read aloud between bad and regenerate').toBe(true);
        for (const n of ['Copy reply', 'Good reply', 'Bad reply', 'Regenerate reply']) {
          const btn = actions.getByRole('button', { name: n });
          await expect(btn).toHaveText('');
          await atLeast44(btn, n);
        }
        const cost = reply.getByTestId('token-count');
        await expect(cost).toHaveText(/^\d+ tokens · (<1 credit|\d+ credits?)$/);
        // After the icons in reading order: to their right, or on the next row when a phone wraps them.
        const cb = await box(cost);
        const bad = await box(actions.getByRole('button', { name: 'Bad reply' }));
        expect(cb.y >= bad.y + bad.height - 1 || (cb.x > bad.x && Math.abs(cb.y + cb.height / 2 - (bad.y + bad.height / 2)) < bad.height / 2),
          'cost text follows the actions').toBe(true);

        // Top bar of a conversation: Share pill and More.
        await atLeast44(page.getByRole('button', { name: /^Share chat/ }), 'Share', true);
        await atLeast44(page.getByRole('button', { name: 'More chat options' }), 'More');
        await noSidewaysScroll(page);

        // Contrast of every visible text, with the reply actions shown.
        expect(await contrastFailures(page)).toEqual([]);
        if (phone) {
          await page.getByRole('button', { name: 'Open sidebar' }).click();
          await expect(sidebar(page)).toBeVisible();
          await expect.poll(async () => (await box(sidebar(page))).x).toBe(0);
          expect(await contrastFailures(page)).toEqual([]);
        }
      });
    }

    test('new chat, settings and usage: every text passes 4.5:1', async ({ page }) => {
      await page.setViewportSize({ width: 1440, height: 900 });
      await useSession(page, s);
      for (const url of ['/chat/new', '/settings?section=appearance', '/usage', '/projects']) {
        await page.goto(url);
        await page.waitForLoadState('networkidle');
        expect(await contrastFailures(page), url).toEqual([]);
      }
    });
  });
}

// ─── The Claude scheme is switched off ──────────────────────────────────────────

test.describe('the Claude scheme behind CLAUDE_THEME_ENABLED=false', () => {
  test('the theme picker offers Light, Dark and System only', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p6-picker');
    await useSession(page, s);
    await page.goto('/settings?section=appearance');
    const modes = page.getByTestId('theme-modes');
    await expect(modes.getByRole('button')).toHaveText(['Light', 'Dark', 'System']);
    await expect(page.getByTestId('colour-schemes')).toHaveCount(0);
    await expect(page.getByText(/claude/i)).toHaveCount(0);
    for (const b of await modes.getByRole('button').all()) await atLeast44(b, 'theme choice');

    // Choosing a mode still saves it (theme only, never ui_theme).
    const put = page.waitForRequest((r) => r.method() === 'PUT' && r.url().endsWith('/api/user/settings'));
    await modes.getByRole('button', { name: 'Light' }).click();
    expect((await put).postDataJSON()).toEqual({ theme: 'light' });
    await expect(modes.getByRole('button', { name: 'Light' })).toHaveAttribute('aria-pressed', 'true');
    await expect(page.locator('html')).toHaveAttribute('data-theme', 'light');
  });

  test('a saved `claude` user renders the default scheme, and nothing is written back', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p6-claude');
    await putSettings(request, s, { ui_theme: 'claude', theme: 'light' });
    expect((await settingsOf(request, s)).ui_theme).toBe('claude');
    // The browser holds what the API returned at sign-in: ui_theme claude.
    await useSession(page, { ...s, user: { ...(s.user as Record<string, unknown>), ui_theme: 'claude', theme: 'light' } });
    await page.addInitScript(() => localStorage.setItem('potatochat_ui_theme', 'claude'));

    const writes: string[] = [];
    page.on('request', (r) => {
      if (['PUT', 'PATCH', 'POST'].includes(r.method()) && /\/api\/user(\/settings|\/profile)?$/.test(new URL(r.url()).pathname)) {
        writes.push(`${r.method()} ${r.url()} ${r.postData() ?? ''}`);
      }
    });

    for (const url of ['/chat/new', '/settings?section=appearance']) {
      await page.goto(url);
      await page.waitForLoadState('networkidle');
      await expect(page.locator('html')).toHaveAttribute('data-color-scheme', 'potato');
      await expect(page.locator('html')).toHaveAttribute('data-theme', 'light');
      await expectColour(page.locator('body'), 'background-color', PAGE_BG.light);
    }
    // The pre-paint script agrees with the app (no flash of the Claude palette).
    const boot = await page.evaluate(() => {
      document.documentElement.removeAttribute('data-color-scheme');
      const el = document.createElement('script');
      el.src = '/theme-boot.js';
      return new Promise<string | null>((done) => {
        el.onload = () => done(document.documentElement.getAttribute('data-color-scheme'));
        document.head.appendChild(el);
      });
    });
    expect(boot).toBe('potato');

    expect(writes).toEqual([]);
    expect((await settingsOf(request, s)).ui_theme).toBe('claude');
  });
});

// ─── The six mockup states, for the owner to compare ────────────────────────────

/** A fake webkitSpeechRecognition (the voice-typing screenshot only). */
async function stubRecognition(page: Page) {
  await page.addInitScript(() => {
    const w = window as unknown as Record<string, unknown>;
    Object.defineProperty(window, 'SpeechRecognition', { configurable: true, writable: true, value: undefined });
    type Handler = ((e: unknown) => void) | null;
    class FakeRecognition {
      lang = ''; continuous = false; interimResults = false;
      onresult: Handler = null; onerror: Handler = null; onend: Handler = null; onstart: Handler = null;
      start() { w.__rec = this; }
      stop() { setTimeout(() => this.onend?.(null), 10); }
      abort() { setTimeout(() => this.onend?.(null), 10); }
    }
    Object.defineProperty(window, 'webkitSpeechRecognition', { configurable: true, writable: true, value: FakeRecognition });
    w.__emit = (items: { t: string; final?: boolean }[]) => {
      const results = items.map((i) => Object.assign([{ transcript: i.t }], { isFinal: !!i.final }));
      (w.__rec as FakeRecognition).onresult?.({ resultIndex: 0, results });
    };
  });
}

/**
 * The screenshots use tester@ (a realistic balance and chat list). Its theme is set in this
 * browser only, never written to the server, so other specs see tester@'s settings unchanged.
 */
async function shotPage(browser: Browser, theme: Theme, width: number, height: number, voice = false): Promise<{ page: Page; close: () => Promise<void> }> {
  const ctx = await browser.newContext({ viewport: { width, height } });
  const page = await ctx.newPage();
  const t = savedSession(TESTER);
  await useSession(page, { ...t, user: { ...(t.user as Record<string, unknown>), theme } });
  if (voice) await stubRecognition(page);
  return { page, close: () => ctx.close() };
}

/** Ready to photograph: models loaded, no one-time notices over the layout. */
async function settle(page: Page) {
  await expect(page.getByTestId('model-picker')).toBeVisible();
  await dismissNotices(page);
}

test.describe('mockup states (screenshots for the owner)', () => {
  test.beforeAll(() => { fs.mkdirSync(SHOTS, { recursive: true }); });

  test('web: new chat dark, conversation dark and light (1440); phone: new chat dark, conversation light with voice typing, drawer dark (390)', async ({ browser }) => {
    test.setTimeout(240_000);
    const shot = (page: Page, name: string) => page.screenshot({ path: path.join(SHOTS, name) });

    // The conversation the chat screenshots show.
    let { page, close } = await shotPage(browser, 'dark', 1440, 900);
    await page.goto('/chat/new');
    await settle(page);
    await sendAndWait(page, 'Plan a 3-day trip to Kyoto', /You said: Plan a 3-day trip to Kyoto/);
    await sendAndWait(page, 'Make day two less rushed', /You said: Make day two less rushed/);
    const chatUrl = new URL(page.url()).pathname;

    // 1. Main.dc.html: web new chat, dark.
    await page.goto('/chat/new');
    await settle(page);
    await expect(page.getByTestId('starter-card')).toHaveCount(4);
    await shot(page, '1-web-new-chat-dark-1440.png');

    // 2. Web-Chat.dc.html: web conversation, dark, the last reply's actions shown.
    const openChat = async (p: Page) => {
      await p.goto(chatUrl);
      await settle(p);
      await expect(assistant(p)).toHaveCount(2);
      await assistant(p).last().hover();
      await expect(assistant(p).last().getByTestId('reply-actions')).toHaveCSS('opacity', '1');
    };
    await openChat(page);
    await shot(page, '2-web-chat-dark-1440.png');

    // 4. Phone-NewChat.dc.html: phone new chat, dark.
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto('/chat/new');
    await settle(page);
    await expect(page.getByTestId('starter-card')).toHaveCount(4);
    await shot(page, '4-phone-new-chat-dark-390.png');

    // 6. Phone-Drawer.dc.html: the drawer open over the conversation, dark.
    await page.goto(chatUrl);
    await settle(page);
    await expect(assistant(page)).toHaveCount(2);
    await page.getByRole('button', { name: 'Open sidebar' }).click();
    await expect.poll(async () => (await box(sidebar(page))).x).toBe(0);
    await shot(page, '6-phone-drawer-dark-390.png');
    await close();

    // 3. Web-Chat-Light.dc.html: the same conversation, light.
    ({ page, close } = await shotPage(browser, 'light', 1440, 900, true));
    await openChat(page);
    await expect(page.locator('html')).toHaveAttribute('data-theme', 'light');
    await shot(page, '3-web-chat-light-1440.png');

    // 5. Phone-Chat.dc.html: phone conversation, light, while voice typing.
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(chatUrl);
    await settle(page);
    await expect(assistant(page)).toHaveCount(2);
    await page.getByTestId('voice-button').click();
    await expect(page.getByTestId('voice-listening')).toBeVisible();
    await page.evaluate(() => (window as unknown as { __emit: (x: unknown) => void }).__emit([
      { t: 'Can we swap the tea ceremony', final: true }, { t: ' to the morning' },
    ]));
    await expect(page.getByTestId('voice-interim')).toHaveText(' to the morning');
    const note = page.getByTestId('voice-note');
    if (await note.isVisible()) await note.getByRole('button', { name: 'Got it' }).click();
    await shot(page, '5-phone-chat-light-voice-390.png');
    await close();

    for (const f of ['1-web-new-chat-dark-1440.png', '2-web-chat-dark-1440.png', '3-web-chat-light-1440.png',
      '4-phone-new-chat-dark-390.png', '5-phone-chat-light-voice-390.png', '6-phone-drawer-dark-390.png']) {
      expect(fs.statSync(path.join(SHOTS, f)).size, f).toBeGreaterThan(10_000);
    }
  });
});
