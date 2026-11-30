import { test, expect, type Page, type Locator } from '@playwright/test';
import { API_URL } from '../guard';
import {
  savedSession, useSession, useSessionOnce, authHeaders, send, sendAndWait, fakeChatCallsSince,
} from './helpers';

/**
 * Replica phase 1, web: reply actions (A02 / F004 / F005, U01, U02), placebo settings
 * (A03) and the open-stream cap notice (A04). Real localtest API unless a test says
 * "stubbed". Contract: replica/contracts/phase1.md.
 */

const TESTER = 'tester@localtest.dev';

const assistant = (page: Page) => page.locator('[data-message-role="assistant"]');
const userBubbles = (page: Page) => page.locator('[data-message-role="user"]');
const actionsOf = (bubble: Locator) => bubble.getByTestId('reply-actions');

/** Regenerate on `bubble`, once the transcript refetch has given its user message a server id. */
async function regenerateButton(bubble: Locator): Promise<Locator> {
  const btn = bubble.getByRole('button', { name: 'Regenerate reply' });
  await expect(btn).not.toHaveAttribute('aria-disabled', 'true');
  return btn;
}

async function openAiSettings(page: Page) {
  await page.goto('/settings');
  await page.getByRole('button', { name: 'AI Models' }).click();
  await expect(page.getByRole('heading', { name: 'AI Preferences' })).toBeVisible();
}

/** Flips a settings switch through the UI and waits until the API has saved it. */
async function setSwitch(page: Page, name: string, on: boolean) {
  const sw = page.getByRole('switch', { name });
  if ((await sw.getAttribute('aria-checked')) === String(on)) return;
  const saved = page.waitForResponse((r) => r.url().endsWith('/api/user/settings') && r.request().method() === 'PUT');
  await sw.click();
  expect((await saved).status()).toBe(200);
  await expect(sw).toHaveAttribute('aria-checked', String(on));
}

/** Puts tester@'s display settings back to the API defaults, whatever a test did. */
async function resetDisplaySettings(request: import('@playwright/test').APIRequestContext) {
  const res = await request.put(`${API_URL}/api/user/settings`, {
    headers: authHeaders(savedSession(TESTER)),
    data: { show_token_count: false, math_rendering: true },
  });
  expect(res.status(), await res.text()).toBe(200);
}

test.describe('reply actions (F005 feedback, U02 labels)', () => {
  test('every reply action is labelled, thumbs are toggle buttons, and a rating survives reload', async ({ page }) => {
    await useSession(page, savedSession(TESTER));
    await page.goto('/chat/new');
    await sendAndWait(page, 'rate me', /You said: rate me/);

    const reply = assistant(page).first();
    const up    = reply.getByRole('button', { name: 'Good reply' });
    const down  = reply.getByRole('button', { name: 'Bad reply' });
    for (const name of ['Copy reply', 'Good reply', 'Bad reply', 'Regenerate reply']) {
      const btn = reply.getByRole('button', { name });
      await expect(btn).toHaveCount(1);
      await expect(btn).toHaveAttribute('title', /.+/);
    }
    await expect(up).toHaveAttribute('aria-pressed', 'false');
    await expect(down).toHaveAttribute('aria-pressed', 'false');

    // Waits for the feedback POST carrying exactly this vote, and returns the stored vote.
    const voteSaved = (vote: 'up' | 'down' | null) => page.waitForResponse((r) =>
      /\/feedback$/.test(r.url()) && r.request().postDataJSON()?.vote === vote,
    ).then(async (r) => { expect(r.status()).toBe(200); return (await r.json()).vote; });

    // Rate up: selected straight away (optimistic), and the API stored it.
    const upSaved = voteSaved('up');
    await up.click();
    await expect(up).toHaveAttribute('aria-pressed', 'true');
    expect(await upSaved).toBe('up');

    await page.reload();
    const r2 = assistant(page).first();
    await expect(r2.getByRole('button', { name: 'Good reply' })).toHaveAttribute('aria-pressed', 'true');

    // Switch to down: up clears.
    const downSaved = voteSaved('down');
    await r2.getByRole('button', { name: 'Bad reply' }).click();
    await expect(r2.getByRole('button', { name: 'Bad reply' })).toHaveAttribute('aria-pressed', 'true');
    await expect(r2.getByRole('button', { name: 'Good reply' })).toHaveAttribute('aria-pressed', 'false');
    expect(await downSaved).toBe('down');

    // Click the selected one again: cleared (vote null), and still cleared after reload.
    const cleared = voteSaved(null);
    await r2.getByRole('button', { name: 'Bad reply' }).click();
    await expect(r2.getByRole('button', { name: 'Bad reply' })).toHaveAttribute('aria-pressed', 'false');
    expect(await cleared).toBeNull();
    await page.reload();
    const r3 = assistant(page).first();
    await expect(r3.getByRole('button', { name: 'Bad reply' })).toHaveAttribute('aria-pressed', 'false');
    await expect(r3.getByRole('button', { name: 'Good reply' })).toHaveAttribute('aria-pressed', 'false');
  });

  test('a failed rating rolls back and says so (stubbed failure)', async ({ page }) => {
    await useSession(page, savedSession(TESTER));
    await page.goto('/chat/new');
    await sendAndWait(page, 'rate me badly', /You said: rate me badly/);

    await page.route('**/api/chats/*/messages/*/feedback', (route) => route.fulfill({
      status: 500, contentType: 'application/json', body: JSON.stringify({ code: 'SERVER_ERROR', message: 'Server error' }),
    }));
    const up = assistant(page).first().getByRole('button', { name: 'Good reply' });
    await up.click();
    await expect(page.getByText("Couldn't save your rating. Please try again.")).toBeVisible();
    await expect(up).toHaveAttribute('aria-pressed', 'false');
  });

  test('icon-only buttons on the chat surface all have an accessible name', async ({ page }) => {
    await useSession(page, savedSession(TESTER));
    await page.goto('/chat/new');
    await sendAndWait(page, 'label sweep', /You said: label sweep/);

    const unnamed = await page.evaluate(() => {
      const nameOf = (el: Element) => {
        const labelledBy = el.getAttribute('aria-labelledby');
        const byRef = labelledBy
          ? labelledBy.split(/\s+/).map((id) => document.getElementById(id)?.textContent ?? '').join(' ')
          : '';
        return (el.getAttribute('aria-label') ?? '') + byRef + (el.textContent ?? '') + (el.getAttribute('title') ?? '');
      };
      return Array.from(document.querySelectorAll('button, [role="button"], [role="switch"]'))
        .filter((el) => nameOf(el).trim() === '')
        .map((el) => el.outerHTML.slice(0, 160));
    });
    expect(unnamed).toEqual([]);

    // The composer's icon buttons specifically.
    for (const name of ['Attach files', 'Prompt library', 'Send message']) {
      await expect(page.getByRole('button', { name })).toHaveCount(1);
    }
    await expect(page.getByRole('button', { name: 'Prompt library' })).toHaveAttribute('aria-pressed', 'false');
  });
});

test.describe('regenerate (F004)', () => {
  test('the last reply regenerates straight away, streamed, with no confirmation', async ({ page, request }) => {
    const t0 = Date.now();
    await useSession(page, savedSession(TESTER));
    await page.goto('/chat/new');
    await sendAndWait(page, 'regen last', /You said: regen last/);

    const patch = page.waitForRequest((r) => r.method() === 'PATCH' && /\/api\/chats\/[0-9a-f]{24}\/messages\/[0-9a-f]{24}$/.test(r.url()));
    await (await regenerateButton(assistant(page).first())).click();
    await expect(page.getByRole('alertdialog')).toHaveCount(0);
    const req = await patch;
    expect(req.postDataJSON()).toMatchObject({ content: 'regen last' });
    expect((await req.response())?.status()).toBe(200);

    await expect(assistant(page)).toHaveCount(1);
    await expect(assistant(page).first()).toContainText('You said: regen last');
    await expect(page.getByRole('button', { name: 'Stop generating' })).toHaveCount(0);
    await expect(page.getByTestId('chat-error')).toHaveCount(0);
    // One provider call for the send, one for the regenerate.
    await expect.poll(async () => (await fakeChatCallsSince(request, t0)).filter((c) => c.stream).length).toBe(2);

    await page.reload();
    await expect(userBubbles(page)).toHaveCount(1);
    await expect(assistant(page)).toHaveCount(1);
  });

  test('an earlier reply asks first: Cancel keeps everything, Regenerate deletes the later messages (keyboard)', async ({ page }) => {
    await useSession(page, savedSession(TESTER));
    await page.goto('/chat/new');
    await sendAndWait(page, 'first question', /You said: first question/);
    await sendAndWait(page, 'second question', /You said: second question/);
    await expect(assistant(page)).toHaveCount(2);

    let patches = 0;
    page.on('request', (r) => { if (r.method() === 'PATCH' && /\/messages\/[0-9a-f]{24}$/.test(r.url())) patches++; });

    // Keyboard only: focus the first reply's Regenerate, Enter opens the dialog.
    const regen = await regenerateButton(assistant(page).first());
    await regen.focus();
    await expect(actionsOf(assistant(page).first())).toHaveCSS('opacity', '1');
    await page.keyboard.press('Enter');
    const dialog = page.getByRole('alertdialog', { name: 'Regenerate this reply?' });
    await expect(dialog).toBeVisible();
    await expect(dialog).toContainText('Regenerating replaces this reply and deletes the 2 messages after it.');
    await expect(dialog.getByRole('button', { name: 'Cancel' })).toBeFocused();

    // Escape cancels and hands focus back; nothing was sent or removed.
    await page.keyboard.press('Escape');
    await expect(dialog).toHaveCount(0);
    await expect(regen).toBeFocused();
    await expect(userBubbles(page)).toHaveCount(2);
    await expect(assistant(page)).toHaveCount(2);

    // Cancel button: same.
    await regen.click();
    await dialog.getByRole('button', { name: 'Cancel' }).click();
    await expect(dialog).toHaveCount(0);
    expect(patches).toBe(0);
    await expect(assistant(page)).toHaveCount(2);

    // Confirm: the second exchange goes, the first reply is replaced.
    await regen.click();
    await dialog.getByRole('button', { name: 'Regenerate' }).click();
    await expect(page.getByText('You said: second question')).toHaveCount(0);
    await expect(assistant(page)).toHaveCount(1);
    await expect(assistant(page).first()).toContainText('You said: first question');
    await expect(page.getByRole('button', { name: 'Stop generating' })).toHaveCount(0);
    expect(patches).toBe(1);

    await page.reload();
    await expect(userBubbles(page)).toHaveCount(1);
    await expect(userBubbles(page).first()).toContainText('first question');
    await expect(assistant(page)).toHaveCount(1);
  });

  test('regenerate is off while a reply streams, and Stop ends a regenerate mid-stream', async ({ page }) => {
    await useSession(page, savedSession(TESTER));
    await page.goto('/chat/new');
    await sendAndWait(page, 'hello there', /You said: hello there/);
    const earlierRegen = await regenerateButton(assistant(page).first());

    await send(page, 'count slowly [fake:slow]');
    const stop = page.getByRole('button', { name: 'Stop generating' });
    await expect(stop).toBeVisible();
    await expect(earlierRegen).toHaveAttribute('aria-disabled', 'true');
    await expect(earlierRegen).toHaveAttribute('title', 'Wait for the current reply to finish');
    let patches = 0;
    page.on('request', (r) => { if (r.method() === 'PATCH') patches++; });
    await earlierRegen.click({ force: true });
    await expect(page.getByRole('alertdialog')).toHaveCount(0);
    expect(patches).toBe(0);

    await expect(page.getByText(/tick\s*\d+.*tick\s*\d+/s).first()).toBeVisible({ timeout: 15_000 });
    await stop.click();
    await expect(stop).toHaveCount(0);
    await page.waitForLoadState('networkidle');

    // Regenerate the (stopped) slow reply: it is the last one, so no confirmation.
    const slowReply = assistant(page).last();
    await expect(slowReply).toContainText('tick');
    await (await regenerateButton(slowReply)).click();
    await expect(page.getByRole('alertdialog')).toHaveCount(0);
    await expect(stop).toBeVisible();
    await expect(page.getByText(/tick\s*\d+.*tick\s*\d+/s).first()).toBeVisible({ timeout: 15_000 });

    // The composer's Stop aborts a regenerate started from the reply's actions, and the
    // partial reply stays on screen (it used to vanish until a reload).
    // Wait for the transcript load that carries the saved reply (the chat's first load can
    // still be in flight when Stop is pressed, and early refetches may predate the save).
    let stopAt = Number.POSITIVE_INFINITY;
    const settled = page.waitForResponse(async (r) => r.request().method() === 'GET'
      && /\/api\/chats\/[0-9a-f]{24}(\?|$)/.test(r.url()) && Date.now() > stopAt
      && (await r.json().catch(() => null))?.messages?.at(-1)?.role === 'assistant', { timeout: 20_000 });
    stopAt = Date.now();
    await stop.click();
    await expect(stop).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Send message' })).toBeVisible();
    await expect(assistant(page).last()).toContainText('tick');
    await settled;
    await page.waitForLoadState('networkidle');
    await expect(assistant(page).last()).toContainText('tick');
    const before = await page.locator('main').innerText();
    await page.waitForTimeout(3_000);
    expect(await page.locator('main').innerText()).toBe(before);
    await expect(page.getByTestId('chat-error')).toHaveCount(0);
    expect(patches).toBe(1);
  });

  test('a regenerate refused before streaming keeps the reply and offers the fix (stubbed 402 and STREAM_LIMIT)', async ({ page }) => {
    await useSession(page, savedSession(TESTER));
    await page.goto('/chat/new');
    await sendAndWait(page, 'keep me', /You said: keep me/);
    const reply = assistant(page).first();
    const regen = await regenerateButton(reply);

    // 402: nothing changes, "View credits" is offered.
    await page.route('**/api/chats/*/messages/*', (route) => (route.request().method() === 'PATCH'
      ? route.fulfill({
        status: 402, contentType: 'application/json',
        body: JSON.stringify({ code: 'INSUFFICIENT_CREDITS', message: 'Insufficient credits.' }),
      })
      : route.continue()));
    await regen.click();
    const notice = page.getByTestId('chat-error');
    await expect(notice).toHaveAttribute('data-code', 'INSUFFICIENT_CREDITS');
    await expect(notice.getByRole('link', { name: 'View credits' })).toBeVisible();
    await page.waitForLoadState('networkidle');
    await expect(assistant(page)).toHaveCount(1);
    await expect(assistant(page).first()).toContainText('You said: keep me');
    await page.unroute('**/api/chats/*/messages/*');

    // STREAM_LIMIT: the server's message, "Try again" repeats the same regenerate.
    const limitMsg = 'You already have 2 replies generating. Wait for one to finish or stop it.';
    const bodies: Array<Record<string, unknown>> = [];
    let refused = false;
    await page.route('**/api/chats/*/messages/*', (route) => {
      if (route.request().method() !== 'PATCH') return route.continue();
      bodies.push(route.request().postDataJSON());
      if (refused) return route.continue();
      refused = true;
      return route.fulfill({
        status: 429, contentType: 'application/json',
        body: JSON.stringify({ code: 'STREAM_LIMIT', message: limitMsg, limit: 2 }),
      });
    });
    await regenerateButton(assistant(page).first()).then((b) => b.click());
    await expect(notice).toHaveAttribute('data-code', 'STREAM_LIMIT');
    await expect(notice).toContainText(limitMsg);
    await expect(assistant(page)).toHaveCount(1);

    await notice.getByRole('button', { name: 'Try again' }).click();
    await expect(page.getByTestId('chat-error')).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Stop generating' })).toHaveCount(0);
    await expect(assistant(page)).toHaveCount(1);
    await expect(assistant(page).first()).toContainText('You said: keep me');
    expect(bodies).toHaveLength(2);
    expect(bodies[1].client_message_id).toBe(bodies[0].client_message_id);
  });
});

test.describe('U01: reply actions on touch screens', () => {
  test.use({ viewport: { width: 375, height: 740 }, isMobile: true, hasTouch: true });

  test('always visible with 44px targets at phone width, no sideways scroll', async ({ page }) => {
    await useSession(page, savedSession(TESTER));
    await page.goto('/chat/new');
    await sendAndWait(page, 'phone check', /You said: phone check/);

    const actions = actionsOf(assistant(page).first());
    await expect(actions).toHaveCSS('opacity', '1');
    for (const name of ['Copy reply', 'Good reply', 'Bad reply', 'Regenerate reply']) {
      const box = await actions.getByRole('button', { name }).boundingBox();
      expect(box, name).not.toBeNull();
      expect(box!.width, name).toBeGreaterThanOrEqual(44);
      expect(box!.height, name).toBeGreaterThanOrEqual(44);
      expect(box!.x + box!.width, name).toBeLessThanOrEqual(375);
    }
    const { scrollWidth, innerWidth } = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth, innerWidth: window.innerWidth,
    }));
    expect(scrollWidth).toBeLessThanOrEqual(innerWidth);
  });
});

test.describe('U01: reply actions on desktop', () => {
  test('hidden until hover or keyboard focus', async ({ page }) => {
    await useSession(page, savedSession(TESTER));
    await page.goto('/chat/new');
    await sendAndWait(page, 'desktop check', /You said: desktop check/);
    await page.mouse.move(0, 0);

    const reply   = assistant(page).first();
    const actions = actionsOf(reply);
    await expect(actions).toHaveCSS('opacity', '0');
    await reply.hover();
    await expect(actions).toHaveCSS('opacity', '1');
    await page.mouse.move(0, 0);
    await expect(actions).toHaveCSS('opacity', '0');
    await actions.getByRole('button', { name: 'Copy reply' }).focus();
    await expect(actions).toHaveCSS('opacity', '1');
  });
});

test.describe('A03: AI preferences that do something', () => {
  test.afterEach(async ({ request }) => { await resetDisplaySettings(request); });

  test('only working switches are shown', async ({ page }) => {
    await useSession(page, savedSession(TESTER));
    await openAiSettings(page);
    const switches = page.getByRole('switch');
    await expect(switches).toHaveCount(3);
    for (const name of ['Lightweight model for images', 'Show token count', 'Math rendering']) {
      await expect(page.getByRole('switch', { name })).toHaveCount(1);
    }
    // Phase 4 (F011): memory is real now, with its own Settings > Memory section (and nav
    // entry), so here only its old do-nothing switch must be gone.
    await expect(page.getByRole('switch', { name: /Memory/ })).toHaveCount(0);
    for (const gone of [/Extended thinking/, /Mermaid|Diagram rendering/, /^Streaming$/]) {
      await expect(page.getByText(gone)).toHaveCount(0);
    }
  });

  test('"Show token count" shows and hides the per-reply count', async ({ page, request }) => {
    await resetDisplaySettings(request);
    await useSessionOnce(page, { ...savedSession(TESTER), user: { ...(savedSession(TESTER).user as object), show_token_count: false } });
    await page.goto('/chat/new');
    await sendAndWait(page, 'count my tokens', /You said: count my tokens/);
    const chatUrl = page.url();
    await expect(page.getByTestId('token-count')).toHaveCount(0);

    await openAiSettings(page);
    await setSwitch(page, 'Show token count', true);
    await page.goto(chatUrl);
    await expect(assistant(page).first().getByTestId('token-count')).toHaveText(/^\d+ tokens · (<1 credit|\d+ credits?)$/);

    await openAiSettings(page);
    await setSwitch(page, 'Show token count', false);
    await page.goto(chatUrl);
    await expect(assistant(page).first()).toContainText('You said: count my tokens');
    await expect(page.getByTestId('token-count')).toHaveCount(0);
  });

  test('"Math rendering" off shows the LaTeX source instead of KaTeX', async ({ page, request }) => {
    await resetDisplaySettings(request);
    await useSessionOnce(page, { ...savedSession(TESTER), user: { ...(savedSession(TESTER).user as object), math_rendering: true } });
    await page.goto('/chat/new');
    await sendAndWait(page, String.raw`$\frac{a}{b}$ please`, /You said:/);
    const chatUrl = page.url();
    const reply = assistant(page).first();
    await expect(reply.locator('.katex')).toHaveCount(1);

    await openAiSettings(page);
    await setSwitch(page, 'Math rendering', false);
    await page.goto(chatUrl);
    await expect(assistant(page).first()).toContainText('You said:');
    await expect(assistant(page).first().locator('.katex')).toHaveCount(0);
    await expect(assistant(page).first().locator('code', { hasText: String.raw`\frac{a}{b}` })).toBeVisible();

    await openAiSettings(page);
    await setSwitch(page, 'Math rendering', true);
    await page.goto(chatUrl);
    await expect(assistant(page).first().locator('.katex')).toHaveCount(1);
  });
});

test.describe('A04: open-stream cap notice (U03)', () => {
  test('STREAM_LIMIT on a send shows the server message, and "Try again" reuses the turn (stubbed 429)', async ({ page }) => {
    await useSession(page, savedSession(TESTER));
    const limitMsg = 'You already have 2 replies generating. Wait for one to finish or stop it.';
    const bodies: Array<Record<string, unknown>> = [];
    await page.route('**/api/chats/*/messages', (route) => {
      bodies.push(route.request().postDataJSON());
      if (bodies.length > 1) return route.continue();
      return route.fulfill({
        status: 429, contentType: 'application/json',
        body: JSON.stringify({ code: 'STREAM_LIMIT', message: limitMsg, limit: 2 }),
      });
    });
    await page.goto('/chat/new');

    await send(page, 'one too many');
    const notice = page.getByTestId('chat-error');
    await expect(notice).toHaveAttribute('data-code', 'STREAM_LIMIT');
    await expect(notice).toContainText(limitMsg);
    await page.waitForLoadState('networkidle');

    await notice.getByRole('button', { name: 'Try again' }).click();
    await expect(page.getByText(/You said: one too many/)).toBeVisible();
    await expect(page.getByTestId('chat-error')).toHaveCount(0);
    await expect(userBubbles(page).filter({ hasText: 'one too many' })).toHaveCount(1);
    expect(bodies).toHaveLength(2);
    expect(bodies[1].client_message_id).toBe(bodies[0].client_message_id);
  });

  test('a third open stream is refused with STREAM_LIMIT, and "Try again" works once one ends (real API)', async ({ page, request }) => {
    const session = savedSession(TESTER);
    // Two slow streams held open straight against the API (60s each unless aborted).
    const holders: AbortController[] = [];
    try {
      for (let i = 0; i < 2; i++) {
        const chat = await request.post(`${API_URL}/api/chats`, { headers: authHeaders(session), data: { title: `hold ${i}`, model: 'auto' } });
        expect(chat.ok(), await chat.text()).toBeTruthy();
        const { id, _id } = await chat.json();
        const ctl = new AbortController();
        holders.push(ctl);
        const res = await fetch(`${API_URL}/api/chats/${id ?? _id}/messages`, {
          method: 'POST',
          headers: { ...authHeaders(session), 'Content-Type': 'application/json', Accept: 'text/event-stream' },
          body: JSON.stringify({ content: `hold [fake:slow] ${i}`, model: 'auto', client_message_id: `e2e-hold-${Date.now()}-${i}` }),
          signal: ctl.signal,
        });
        expect(res.status).toBe(200);
        // Read the first frame so the stream is really open server-side.
        await res.body!.getReader().read();
      }

      await useSession(page, session);
      await page.goto('/chat/new');
      await send(page, 'third stream');
      const notice = page.getByTestId('chat-error');
      await expect(notice).toHaveAttribute('data-code', 'STREAM_LIMIT');
      await expect(notice).toContainText(/2 replies generating/);
      await expect(notice.getByRole('button', { name: 'Try again' })).toBeVisible();
    } finally {
      holders.forEach((c) => c.abort());
    }

    // Aborted clients release their slots (the backend notices on its next write, about 1s).
    const notice = page.getByTestId('chat-error');
    await expect.poll(async () => {
      if (await notice.count()) await notice.getByRole('button', { name: 'Try again' }).click();
      await page.waitForTimeout(2_000);
      return page.getByText(/You said: third stream/).count();
    }, { timeout: 30_000, intervals: [500] }).toBeGreaterThan(0);
    await expect(userBubbles(page).filter({ hasText: 'third stream' })).toHaveCount(1);
  });
});
