import { test, expect, type Page, type APIRequestContext, type Request } from '@playwright/test';
import { API_URL } from '../guard';
import {
  authHeaders, freshVerifiedSession, send, sendAndWait, useSession, type Session,
} from './helpers';

/**
 * Replica phase 2, web: durable replies (F001 / F037 / U07), model transparency (G01),
 * cost before you send (F024 / G02 / U04), automatic titles (F030) and custom
 * instructions (F035). Contract: replica/contracts/phase2.md.
 *
 * Real localtest API throughout. A test stubs a response only where the backend can't
 * produce that state on demand, and says "stubbed" in its title. Message-heavy tests
 * run as a fresh verified account each (freshVerifiedSession), so they don't spend
 * tester@'s 100 messages/hour.
 */

const assistant = (page: Page) => page.locator('[data-message-role="assistant"]');
const liveReply = (page: Page) => page.getByTestId('live-reply');
const banner    = (page: Page) => page.getByTestId('reply-recovery');
const stopBtn   = (page: Page) => page.getByRole('button', { name: 'Stop generating' });
const sendBtn   = (page: Page) => page.getByRole('button', { name: 'Send message' });

/** How many `[fake:slow]` ticks a text shows ("tick1 tick2 …"). */
const ticks = (text: string) => (text.match(/tick\d+/g) ?? []).length;

const chatIdOf = (page: Page) => {
  const id = new URL(page.url()).pathname.split('/').pop() ?? '';
  expect(id).toMatch(/^[0-9a-f]{24}$/);
  return id;
};

const isPoll = (r: Request) => r.method() === 'GET'
  && /\/api\/chats\/[0-9a-f]{24}$/.test(new URL(r.url()).pathname)
  && new URL(r.url()).searchParams.get('limit') === '4';

const isStop = (r: Request) => r.method() === 'POST' && /\/api\/chats\/[0-9a-f]{24}\/stop$/.test(r.url());

interface ApiMessage {
  _id: string; role: string; content: string; status?: string; error_code?: string | null;
  model?: string | null; model_name?: string | null; requested_model?: string | null; route_reason?: string | null;
}

async function apiChat(request: APIRequestContext, s: Session, chatId: string) {
  const res = await request.get(`${API_URL}/api/chats/${chatId}`, { headers: authHeaders(s) });
  expect(res.ok(), await res.text()).toBeTruthy();
  return res.json() as Promise<{ title: string; streaming?: boolean; title_pending?: boolean; messages: ApiMessage[] }>;
}

async function apiNewChat(request: APIRequestContext, s: Session, title: string): Promise<string> {
  const res = await request.post(`${API_URL}/api/chats`, { headers: authHeaders(s), data: { title, model: 'auto' } });
  expect(res.ok(), await res.text()).toBeTruthy();
  const chat = await res.json();
  return chat.id ?? chat._id;
}

/**
 * Starts a durable reply straight against the API and reads up to its `started` frame,
 * then drops the connection: the reply keeps being written server-side.
 */
async function startDurableReply(s: Session, chatId: string, content: string): Promise<string> {
  const ctl = new AbortController();
  const res = await fetch(`${API_URL}/api/chats/${chatId}/messages`, {
    method: 'POST',
    headers: { ...authHeaders(s), 'Content-Type': 'application/json', Accept: 'text/event-stream' },
    body: JSON.stringify({ content, model: 'auto', durable: true, client_message_id: `e2e-p2-${Date.now()}` }),
    signal: ctl.signal,
  });
  expect(res.status).toBe(200);
  const reader = res.body!.getReader();
  const decoder = new TextDecoder();
  let buf = '';
  for (;;) {
    const { done, value } = await reader.read();
    if (done) throw new Error('stream ended before `started`');
    buf += decoder.decode(value, { stream: true });
    const m = buf.match(/data: (\{[^\n]*"type":"started"[^\n]*\})/);
    if (m) {
      ctl.abort();
      return JSON.parse(m[1]).assistant_message_id as string;
    }
  }
}

async function apiStop(request: APIRequestContext, s: Session, chatId: string) {
  await request.post(`${API_URL}/api/chats/${chatId}/stop`, { headers: authHeaders(s), data: {} }).catch(() => undefined);
}

/** A 1x1 PNG, for attachment tests. */
const PNG = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==', 'base64');

async function attachPng(page: Page, name = 'pixel.png') {
  await page.locator('input[type="file"]').setInputFiles({ name, mimeType: 'image/png', buffer: PNG });
}

async function pickModel(page: Page, name: RegExp) {
  await page.getByRole('button', { name: /^Model:/ }).click();
  const listbox = page.getByRole('listbox');
  const option = listbox.getByRole('option', { name });
  if (!(await option.count())) {
    const all = listbox.getByRole('button', { name: /all models|more/i });
    if (await all.count()) await all.first().click();
  }
  await listbox.getByRole('option', { name }).first().click();
  await expect(page.getByRole('button', { name: /^Model:/ })).toHaveAttribute('aria-label', name);
}

// Routes still in flight when a test ends would otherwise fail the next test.
test.afterEach(async ({ page }) => { await page.unrouteAll({ behavior: 'ignoreErrors' }); });

// ─── F001 / F037 / U07: durable replies ─────────────────────────────────────────

test.describe('durable replies (F001, F037, U07)', () => {
  test('sends durable: true, and Stop calls the stop endpoint and keeps the partial reply (keyboard)', async ({ page, request }) => {
    const s = await freshVerifiedSession(request);
    await useSession(page, s);
    const polls: string[] = [];
    page.on('request', (r) => { if (isPoll(r)) polls.push(r.url()); });
    await page.goto('/chat/new');

    const sent = page.waitForRequest((r) => r.method() === 'POST' && /\/api\/chats\/[0-9a-f]{24}\/messages$/.test(r.url()));
    await send(page, 'stop me [fake:slow]');
    expect((await sent).postDataJSON()).toMatchObject({ durable: true, content: 'stop me [fake:slow]' });

    await expect(liveReply(page)).toContainText('tick2', { timeout: 15_000 });

    // Keyboard only: focus Stop and press Enter.
    const stopped = page.waitForRequest(isStop);
    await stopBtn(page).focus();
    await page.keyboard.press('Enter');
    const stopReq = await stopped;
    expect(stopReq.postDataJSON()).toMatchObject({ assistant_message_id: expect.stringMatching(/^[0-9a-f]{24}$/) });
    expect((await stopReq.response())?.status()).toBe(200);

    // The stream ends with its own `done` within the 5s grace: no hand-over to polling.
    await expect(sendBtn(page)).toBeVisible({ timeout: 8_000 });
    await expect(banner(page)).toHaveCount(0);
    await expect(page.getByTestId('chat-error')).toHaveCount(0);
    const shown = await assistant(page).last().innerText();
    expect(ticks(shown)).toBeGreaterThanOrEqual(2);
    expect(polls).toEqual([]);

    // Saved as 'stopped', with what was on screen.
    const chat = await apiChat(request, s, chatIdOf(page));
    const last = chat.messages.at(-1)!;
    expect(last.role).toBe('assistant');
    expect(last.status).toBe('stopped');
    expect(ticks(last.content)).toBeGreaterThanOrEqual(ticks(shown));

    // It stays stopped: wait past a few would-be ticks, then reload.
    await page.waitForTimeout(3_000);
    expect(ticks((await apiChat(request, s, chatIdOf(page))).messages.at(-1)!.content)).toBe(ticks(last.content));
    await page.reload();
    await expect(assistant(page).last()).toContainText('tick1');
    await expect(liveReply(page)).toHaveCount(0);
    await expect(banner(page)).toHaveCount(0);
  });

  test('offline mid-stream: the banner shows, polling renders the growing reply, and Stop works while polling', async ({ page, context, request }) => {
    test.setTimeout(120_000);
    const s = await freshVerifiedSession(request);
    await useSession(page, s);
    await page.goto('/chat/new');

    await send(page, 'drop me [fake:slow]');
    await expect(liveReply(page)).toContainText('tick2', { timeout: 15_000 });

    await context.setOffline(true);
    await expect(banner(page)).toBeVisible();
    await expect(banner(page)).toHaveAttribute('data-reason', 'dropped');
    await expect(banner(page)).toContainText('Connection lost. Your reply is still being written.');
    await expect(banner(page)).toContainText("It will appear here when you're back online.");
    await expect(stopBtn(page)).toBeVisible();
    await expect(page.getByTestId('chat-error')).toHaveCount(0);

    // The server keeps writing while we're away.
    const whileOffline = ticks(await liveReply(page).innerText());
    await page.waitForTimeout(4_000);
    const polled = page.waitForResponse((r) => isPoll(r.request()) && r.ok());
    await context.setOffline(false);
    await polled;
    await expect.poll(async () => ticks(await liveReply(page).innerText()), { timeout: 10_000 })
      .toBeGreaterThanOrEqual(whileOffline + 4);
    await expect(banner(page)).toContainText('Connection lost. Your reply is still being written.');
    // And it keeps growing, poll by poll.
    const grown = ticks(await liveReply(page).innerText());
    await expect.poll(async () => ticks(await liveReply(page).innerText()), { timeout: 10_000 }).toBeGreaterThan(grown);

    // Stop while polling: the stop endpoint, then polls until 'stopped'.
    const stopped = page.waitForRequest(isStop);
    await stopBtn(page).click();
    expect((await stopped).postDataJSON()).toMatchObject({ assistant_message_id: expect.stringMatching(/^[0-9a-f]{24}$/) });
    await expect(banner(page)).toHaveCount(0, { timeout: 10_000 });
    await expect(sendBtn(page)).toBeVisible();
    await expect(liveReply(page)).toHaveCount(0);
    await expect(page.getByTestId('chat-error')).toHaveCount(0);

    const last = (await apiChat(request, s, chatIdOf(page))).messages.at(-1)!;
    expect(last.status).toBe('stopped');
    await expect(assistant(page).last()).toContainText(`tick${ticks(last.content)}`);
    expect(ticks(last.content)).toBeLessThan(60);
  });

  test('a reload mid-stream picks the reply back up by polling and shows the final text', async ({ page, request }) => {
    const s = await freshVerifiedSession(request);
    await useSession(page, s);
    await page.goto('/chat/new');

    await send(page, 'reload me [fake:long]');
    await expect(liveReply(page).locator('.prose')).toBeVisible({ timeout: 15_000 });
    const chatId = chatIdOf(page);

    const polled = page.waitForRequest(isPoll);
    await page.reload();
    await polled;
    // The reply in progress is drawn once, as the live reply, with the "still being written" banner.
    await expect(banner(page)).toHaveAttribute('data-reason', 'resumed');
    await expect(banner(page)).toHaveText('Your reply is still being written.');
    await expect(liveReply(page)).toBeVisible();
    await expect(stopBtn(page)).toBeVisible();

    // [fake:long] runs about 10s; the banner clears when it finishes.
    await expect(banner(page)).toHaveCount(0, { timeout: 30_000 });
    await expect(liveReply(page)).toHaveCount(0);
    await expect(sendBtn(page)).toBeVisible();
    await expect(page.getByTestId('chat-error')).toHaveCount(0);

    const last = (await apiChat(request, s, chatId)).messages.at(-1)!;
    expect(last.status).toBe('done');
    await expect(assistant(page)).toHaveCount(1);
    const shown = await assistant(page).last().innerText();
    // Markdown renders it, so compare the words rather than the raw source.
    const words = last.content.replace(/[^A-Za-z0-9 ]+/g, ' ').split(/\s+/).filter(Boolean);
    expect(words.length).toBeGreaterThan(100);
    expect(shown).toContain(words.slice(-5).join(' '));
  });

  test('409 REPLY_IN_PROGRESS on a send switches to polling that reply (stubbed 409, real reply)', async ({ page, request }) => {
    const s = await freshVerifiedSession(request);
    const chatId = await apiNewChat(request, s, 'in progress');
    await useSession(page, s);
    await page.goto(`/chat/${chatId}`);
    await expect(page.locator('textarea')).toBeVisible();

    // A real durable reply, started elsewhere, that the UI's send collides with. The 409
    // itself is stubbed: the UI only resends a turn's client_message_id from "Try again".
    const assistantId = await startDurableReply(s, chatId, 'elsewhere [fake:slow]');
    try {
      await page.route(`**/api/chats/${chatId}/messages`, (route) => (route.request().method() === 'POST'
        ? route.fulfill({
          status: 409, contentType: 'application/json',
          body: JSON.stringify({ code: 'REPLY_IN_PROGRESS', message: 'A reply to this message is still being written.', assistant_message_id: assistantId }),
        })
        : route.continue()));
      await send(page, 'elsewhere [fake:slow]');

      await expect(banner(page)).toHaveAttribute('data-reason', 'dropped');
      await expect(page.getByTestId('chat-error')).toHaveCount(0);
      await expect(liveReply(page)).toContainText('tick', { timeout: 10_000 });
      const first = ticks(await liveReply(page).innerText());
      await expect.poll(async () => ticks(await liveReply(page).innerText()), { timeout: 10_000 }).toBeGreaterThan(first);

      const stopped = page.waitForRequest(isStop);
      await stopBtn(page).click();
      expect((await stopped).postDataJSON()).toEqual({ assistant_message_id: assistantId });
      await expect(banner(page)).toHaveCount(0, { timeout: 10_000 });
      await expect(assistant(page).last()).toContainText('tick');
      const last = (await apiChat(request, s, chatId)).messages.at(-1)!;
      expect(last._id).toBe(assistantId);
      expect(last.status).toBe('stopped');
    } finally {
      await apiStop(request, s, chatId);
    }
  });

  test('a polled reply that ends in STREAM_INTERRUPTED shows the error notice with Try again (stubbed final state)', async ({ page, request }) => {
    const s = await freshVerifiedSession(request);
    const chatId = await apiNewChat(request, s, 'interrupted');
    const assistantId = await startDurableReply(s, chatId, 'interrupt me [fake:slow]');
    try {
      // STREAM_INTERRUPTED needs a reply stuck for 10 minutes. The chat's first read is
      // real (the reply is 'streaming', so polling starts); every read after it, the polls
      // included, reports the reply as interrupted, as the server would once it marks it.
      let reads = 0;
      await page.route((url) => url.pathname === `/api/chats/${chatId}`, async (route) => {
        const res = await route.fetch();
        if (reads++ === 0) return route.fulfill({ response: res });
        const body = await res.json();
        for (const m of body.messages) {
          if ((m._id ?? m.id) === assistantId) { m.status = 'error'; m.error_code = 'STREAM_INTERRUPTED'; }
        }
        await route.fulfill({ response: res, json: body });
      });
      await useSession(page, s);
      await page.goto(`/chat/${chatId}`);

      const notice = page.getByTestId('chat-error');
      await expect(notice).toHaveAttribute('data-code', 'STREAM_INTERRUPTED');
      await expect(notice).toContainText('The reply was interrupted before it finished.');
      await expect(notice.getByRole('button', { name: 'Try again' })).toBeVisible();
      await expect(banner(page)).toHaveCount(0);
      await expect(liveReply(page)).toHaveCount(0);
      await expect(sendBtn(page)).toBeVisible();
      // Settled: no more polling once the reply is final.
      const pollsAfter = page.waitForRequest(isPoll, { timeout: 5_000 }).then(() => true, () => false);
      expect(await pollsAfter).toBe(false);
    } finally {
      await apiStop(request, s, chatId);
    }
  });
});

// ─── G01: never switch models silently ──────────────────────────────────────────

test.describe('model transparency (G01)', () => {
  test('an Auto reply names the routed model with an Auto label, live and after a reload; regenerate is durable too', async ({ page, request }) => {
    const s = await freshVerifiedSession(request);
    await useSession(page, s);
    await page.goto('/chat/new');

    await send(page, 'route me [fake:long]');
    // Live, from `model_route`: before the reply finishes.
    const live = liveReply(page);
    await expect(live.getByTestId('reply-model-auto')).toBeVisible({ timeout: 15_000 });
    await expect(live.getByTestId('reply-model-name')).toHaveText(/\S/);
    const liveName = (await live.getByTestId('reply-model-name').innerText()).trim();
    await expect(stopBtn(page)).toHaveCount(0, { timeout: 30_000 });

    const last = (await apiChat(request, s, chatIdOf(page))).messages.at(-1)!;
    expect(last.route_reason).toBe('auto');
    expect(last.requested_model).toBe('auto');
    expect(last.model_name).toBe(liveName);

    const reply = assistant(page).last();
    await expect(reply.getByTestId('reply-model-name')).toHaveText(liveName);
    await expect(reply.getByTestId('reply-model-auto')).toBeVisible();
    await expect(reply.getByTestId('reply-route-note')).toHaveCount(0);

    await page.reload();
    await expect(assistant(page).last().getByTestId('reply-model-name')).toHaveText(liveName);
    await expect(assistant(page).last().getByTestId('reply-model-auto')).toBeVisible();

    // Regenerate (the last reply: no confirmation) sends durable too.
    const patch = page.waitForRequest((r) => r.method() === 'PATCH' && /\/messages\/[0-9a-f]{24}$/.test(r.url()));
    await assistant(page).last().getByRole('button', { name: 'Regenerate reply' }).click();
    expect((await patch).postDataJSON()).toMatchObject({ durable: true });
    await expect(stopBtn(page)).toHaveCount(0, { timeout: 30_000 });
    await expect(assistant(page).last().getByTestId('reply-model-name')).toHaveText(/\S/);
  });

  test('a manual pick names that model, with no Auto label and no note', async ({ page, request }) => {
    const s = await freshVerifiedSession(request);
    await useSession(page, s);
    await page.goto('/chat/new');
    await pickModel(page, /GPT-4o/);

    await sendAndWait(page, 'manual pick', /You said: manual pick/);
    const reply = assistant(page).last();
    await expect(reply.getByTestId('reply-model-name')).toHaveText('GPT-4o');
    await expect(reply.getByTestId('reply-model-auto')).toHaveCount(0);
    await expect(reply.getByTestId('reply-route-note')).toHaveCount(0);

    const last = (await apiChat(request, s, chatIdOf(page))).messages.at(-1)!;
    expect(last).toMatchObject({ model: 'gpt-4o', route_reason: 'manual', requested_model: 'gpt-4o' });
  });

  test('vision_swap: an image sent to a model that can\'t read it says which model answered and why', async ({ page, request }) => {
    const s = await freshVerifiedSession(request);
    await useSession(page, s);
    await page.goto('/chat/new');
    await pickModel(page, /Qwen Max/);
    await attachPng(page);
    await send(page, 'what is in this picture');

    const note = assistant(page).last().getByTestId('reply-route-note');
    await expect(note).toBeVisible({ timeout: 30_000 });
    await expect(note).toHaveAttribute('role', 'note');
    await expect(note).toHaveAttribute('data-reason', 'vision_swap');
    await expect(note).toHaveText(/^Answered by .+, which reads the image in this message, instead of Qwen Max\.$/);

    const last = (await apiChat(request, s, chatIdOf(page))).messages.at(-1)!;
    expect(last.route_reason).toBe('vision_swap');
    expect(last.requested_model).toBe('qwen-max');
    await expect(assistant(page).last().getByTestId('reply-model-name')).toHaveText(last.model_name!);

    await page.reload();
    await expect(assistant(page).last().getByTestId('reply-route-note'))
      .toHaveText(`Answered by ${last.model_name}, which reads the image in this message, instead of Qwen Max.`);
  });

  test('a fallback reply shows its note from the saved fields (stubbed: no text reply falls back today)', async ({ page, request }) => {
    const s = await freshVerifiedSession(request);
    await useSession(page, s);
    await page.goto('/chat/new');
    await sendAndWait(page, 'fallback please', /You said: fallback please/);
    const chatId = chatIdOf(page);

    // Backend notes §2: only the in-chat image edit can be `fallback` today, and its image
    // job can't finish in localtest. Rewrite the saved reply's fields on the way in.
    await page.route((url) => url.pathname === `/api/chats/${chatId}`, async (route) => {
      const res = await route.fetch();
      const body = await res.json();
      const reply = body.messages.at(-1);
      Object.assign(reply, { route_reason: 'fallback', requested_model: 'gpt-4o', model: 'gemini-2-5-flash', model_name: 'Gemini 2.5 Flash' });
      await route.fulfill({ response: res, json: body });
    });
    await page.reload();
    const note = assistant(page).last().getByTestId('reply-route-note');
    await expect(note).toHaveText("Answered by Gemini 2.5 Flash instead of GPT-4o, which can't handle this request.");
    await expect(assistant(page).last().getByTestId('reply-model-name')).toHaveText('Gemini 2.5 Flash');
    await expect(assistant(page).last().getByTestId('reply-model-auto')).toHaveCount(0);
  });
});

// ─── F024 / G02 / U04: cost before you send ─────────────────────────────────────

test.describe('cost hint (F024, G02, U04)', () => {
  const isEstimate = (r: Request) => r.method() === 'POST' && r.url().endsWith('/api/chats/estimate');

  test('debounced, follows the model and attachments, Auto shows its range, and the balance matches the credit pill', async ({ page, request }) => {
    const s = await freshVerifiedSession(request);
    await useSession(page, s);
    const bodies: Array<Record<string, unknown>> = [];
    page.on('request', (r) => { if (isEstimate(r)) bodies.push(r.postDataJSON()); });

    await page.goto('/chat/new');
    await sendAndWait(page, 'first turn', /You said: first turn/);
    const chatId = chatIdOf(page);
    await page.waitForLoadState('networkidle');
    bodies.length = 0;

    // Typing at ~25 keys/s fires one request, 400ms after the last key.
    const first = page.waitForResponse((r) => isEstimate(r.request()));
    await page.locator('textarea').pressSequentially('how much will this cost', { delay: 40 });
    const res = await first;
    expect(res.status()).toBe(200);
    const est = await res.json();
    await page.waitForTimeout(800);
    expect(bodies).toHaveLength(1);
    expect(bodies[0]).toMatchObject({ model: 'auto', content: 'how much will this cost', chat_id: chatId });

    const hint = page.getByTestId('cost-hint');
    await expect(hint).toBeVisible();
    if (est.is_range && est.credits_max > est.credits_min) {
      await expect(page.getByTestId('cost-hint-cost')).toHaveText(/^About [\d.]+–[\d.]+ credits$/);
    } else {
      await expect(page.getByTestId('cost-hint-cost')).toHaveText(/^Up to about [\d.]+ credits?$/);
    }
    await expect(page.getByTestId('cost-hint-short')).toHaveCount(est.affordable === false ? 1 : 0);
    // The sidebar's credits row and the hint read the same balance, from the same number
    // (Phase 6: both group thousands, "1,000").
    const balance = Math.round(est.balance).toLocaleString('en-US');
    await expect(page.getByTestId('cost-hint-balance')).toHaveText(`${balance} credits left`);
    await expect(page.getByText(`${balance} credits`, { exact: true })).toBeVisible();
    if (est.free_topup) {
      await expect(page.getByTestId('cost-hint-topup')).toHaveText(/^\+[\d.k]+ free at .+/);
    } else {
      await expect(page.getByTestId('cost-hint-topup')).toHaveCount(0);
    }
    // The textarea points at the hint for screen readers.
    const describedBy = await page.locator('textarea').getAttribute('aria-describedby');
    await expect(page.locator(`[id="${describedBy}"]`)).toHaveAttribute('data-testid', 'cost-hint');

    // A model change re-estimates; a manual pick is a single number.
    const second = page.waitForResponse((r) => isEstimate(r.request()) && r.request().postDataJSON()?.model === 'gpt-4o');
    await pickModel(page, /GPT-4o/);
    const manual = await (await second).json();
    expect(manual.is_range).toBe(false);
    await expect(page.getByTestId('cost-hint-cost')).toHaveText(/^Up to about [\d.]+ credits?$/);

    // So does an attachment, sent as mime + size only.
    const third = page.waitForResponse((r) => isEstimate(r.request()) && Array.isArray(r.request().postDataJSON()?.attachments));
    await attachPng(page);
    // Phase 4 §3: estimate attachments are typed as well ({type, size_bytes} beside mime/size).
    expect((await third).request().postDataJSON().attachments).toEqual([{ mime: 'image/png', size: PNG.length, type: 'image', size_bytes: PNG.length }]);

    // Nothing typed or attached: no estimate, the usual disclaimer.
    await page.getByRole('button', { name: 'Remove pixel.png' }).click();
    await page.locator('textarea').fill('');
    await expect(hint).toHaveCount(0);
    await expect(page.getByText('Replies can be wrong. Double-check anything important.')).toBeVisible();
  });

  test('stays quiet on a real 429 and on an error: the last estimate stays, no toast', async ({ page, request }) => {
    test.setTimeout(150_000);
    const s = await freshVerifiedSession(request);
    await useSession(page, s);
    await page.goto('/chat/new');

    const ok = page.waitForResponse((r) => isEstimate(r.request()) && r.ok());
    await page.locator('textarea').fill('first estimate');
    await ok;
    const cost = page.getByTestId('cost-hint-cost');
    await expect(cost).toHaveText(/credits?$/);
    const shown = await cost.innerText();

    // Use up this account's estimate budget (about 60/min) for real. The window is fixed:
    // if it is about to reset, wait for the new one and use that up instead, so the
    // page's next request still lands inside a spent window.
    const burn = async (): Promise<number | null> => {
      // In parallel: one at a time, ~60 estimates take most of a minute on this stack.
      const statuses = await Promise.all(Array.from({ length: 75 }, (_, i) => request
        .post(`${API_URL}/api/chats/estimate`, { headers: authHeaders(s), data: { model: 'auto', content: `burn ${i}` } })
        .then(async (r) => (r.status() === 429 ? (await r.json()) as { code: string; retry_after_seconds?: number } : null))));
      const refused = statuses.find((x) => x !== null);
      if (!refused) return null;
      expect(refused.code).toBe('RATE_LIMIT_EXCEEDED');
      return Number(refused.retry_after_seconds ?? 60);
    };
    let resetIn = await burn();
    expect(resetIn).not.toBeNull();
    if (resetIn! < 15) {
      await page.waitForTimeout((resetIn! + 1) * 1000);
      resetIn = await burn();
      expect(resetIn).not.toBeNull();
    }

    const refused = page.waitForResponse((r) => isEstimate(r.request()));
    await page.locator('textarea').fill('first estimate, then a much longer message that would cost more');
    expect((await refused).status()).toBe(429);
    await page.waitForTimeout(500);
    await expect(cost).toHaveText(shown);
    await expect(page.getByTestId('toast')).toHaveCount(0);
    await expect(page.getByTestId('chat-error')).toHaveCount(0);

    // A server error (stubbed: can't be caused on demand) is just as quiet.
    await page.route('**/api/chats/estimate', (route) => route.fulfill({
      status: 500, contentType: 'application/json', body: JSON.stringify({ code: 'SERVER_ERROR', message: 'Server error' }),
    }));
    const failed = page.waitForResponse((r) => isEstimate(r.request()));
    await page.locator('textarea').fill('and once more');
    expect((await failed).status()).toBe(500);
    await page.waitForTimeout(500);
    await expect(cost).toHaveText(shown);
    await expect(page.getByTestId('toast')).toHaveCount(0);
  });
});

// ─── F030: automatic chat titles ────────────────────────────────────────────────

test.describe('automatic titles (F030)', () => {
  test('a new chat gets its generated title in the sidebar and the header without a reload', async ({ page, request }) => {
    const s = await freshVerifiedSession(request);
    await useSession(page, s);
    await page.goto('/chat/new');
    await sendAndWait(page, 'plan a mountain trip for next spring', /You said: plan a mountain trip/);
    const chatId = chatIdOf(page);

    // The fake AI titles a chat "Fake Title <first 3 words>".
    const titled = /^Fake Title plan a mountain/;
    const sidebarLink = page.locator(`a[href="/chat/${chatId}"]`);
    await expect(sidebarLink).toHaveText(titled, { timeout: 30_000 });
    await expect(page.getByRole('heading', { level: 1 })).toHaveText(titled);
    await expect(page).toHaveTitle(/^Fake Title plan a mountain/);
    expect((await apiChat(request, s, chatId)).title).toMatch(titled);
    // The transcript wasn't reloaded for it.
    await expect(assistant(page)).toHaveCount(1);
  });
});

// ─── F035: custom instructions ──────────────────────────────────────────────────

async function openInstructions(page: Page) {
  await page.goto('/settings');
  await page.getByRole('button', { name: 'Custom instructions' }).click();
  await expect(page.getByRole('heading', { name: 'Custom instructions' })).toBeVisible();
  await expect(page.getByRole('switch', { name: 'Use custom instructions' })).toBeVisible();
}

test.describe('custom instructions (F035)', () => {
  test('switch and two labelled textareas with live counters, saved and still there after a reload (keyboard only)', async ({ page, request }) => {
    const s = await freshVerifiedSession(request);
    await useSession(page, s);
    await page.goto('/settings');

    // Keyboard: reach the section's nav button and open it.
    const navBtn = page.getByRole('button', { name: 'Custom instructions' });
    await navBtn.focus();
    await page.keyboard.press('Enter');
    await expect(navBtn).toHaveAttribute('aria-current', 'page');

    const sw = page.getByRole('switch', { name: 'Use custom instructions' });
    const about = page.getByLabel('About you');
    const style = page.getByLabel('How should it respond');
    const save  = page.getByRole('button', { name: 'Save' });
    await expect(sw).toHaveAttribute('aria-checked', 'false');
    await expect(page.getByTestId('ci-about-counter')).toHaveText('0/1500 characters');
    await expect(save).toBeDisabled();

    await sw.focus();
    await page.keyboard.press('Space');
    await expect(sw).toHaveAttribute('aria-checked', 'true');
    await page.keyboard.press('Tab');
    await expect(about).toBeFocused();
    await page.keyboard.type('I build web apps in TypeScript.');
    await expect(page.getByTestId('ci-about-counter')).toHaveText('31/1500 characters');
    await page.keyboard.press('Tab');
    await expect(style).toBeFocused();
    await page.keyboard.type('Short answers 🙂');
    // Counted as the API counts: the emoji is one character.
    await expect(page.getByTestId('ci-style-counter')).toHaveText('15/1500 characters');

    const put = page.waitForRequest((r) => r.method() === 'PUT' && r.url().endsWith('/api/user/settings'));
    await page.keyboard.press('Tab');
    await expect(save).toBeFocused();
    await page.keyboard.press('Enter');
    const req = await put;
    expect(req.postDataJSON()).toEqual({
      custom_instructions: { enabled: true, about_you: 'I build web apps in TypeScript.', response_style: 'Short answers 🙂' },
    });
    expect((await req.response())?.status()).toBe(200);
    await expect(page.getByTestId('ci-saved')).toBeVisible();

    await page.reload();
    await openInstructions(page);
    await expect(page.getByRole('switch', { name: 'Use custom instructions' })).toHaveAttribute('aria-checked', 'true');
    await expect(page.getByLabel('About you')).toHaveValue('I build web apps in TypeScript.');
    await expect(page.getByLabel('How should it respond')).toHaveValue('Short answers 🙂');

    const settings = await (await request.get(`${API_URL}/api/user/settings`, { headers: authHeaders(s) })).json();
    expect(settings.custom_instructions).toEqual({
      enabled: true, about_you: 'I build web apps in TypeScript.', response_style: 'Short answers 🙂',
    });
  });

  test('over 1500 characters the counter warns, and the server\'s 422 is shown inline under the field', async ({ page, request }) => {
    const s = await freshVerifiedSession(request);
    await useSession(page, s);
    await openInstructions(page);

    const about = page.getByLabel('About you');
    // 1500 emoji is exactly at the limit (code points, as the API counts).
    await about.fill('🙂'.repeat(1500));
    await expect(page.getByTestId('ci-about-counter')).toHaveText('1500/1500 characters');
    await expect(about).not.toHaveAttribute('aria-invalid', 'true');

    await about.fill('a'.repeat(1501));
    await expect(page.getByTestId('ci-about-counter')).toHaveText('1501/1500 characters');
    await expect(about).toHaveAttribute('aria-invalid', 'true');
    await expect(page.getByTestId('ci-about-error')).toHaveText('1 characters over the limit.');

    const put = page.waitForResponse((r) => r.request().method() === 'PUT' && r.url().endsWith('/api/user/settings'));
    await page.getByRole('button', { name: 'Save' }).click();
    const res = await put;
    expect(res.status()).toBe(422);
    const body = await res.json();
    expect(body.code).toBe('VALIDATION_ERROR');
    const serverMsg = body.errors['custom_instructions.about_you'][0] as string;
    await expect(page.getByTestId('ci-about-error')).toHaveText(serverMsg);
    await expect(page.getByTestId('toast')).toHaveCount(0);
    // The error is wired to the field for screen readers.
    const describedBy = (await about.getAttribute('aria-describedby')) ?? '';
    const errorId = await page.getByTestId('ci-about-error').getAttribute('id');
    expect(describedBy.split(' ')).toContain(errorId);

    // Nothing was saved.
    const settings = await (await request.get(`${API_URL}/api/user/settings`, { headers: authHeaders(s) })).json();
    expect(settings.custom_instructions?.about_you ?? '').toBe('');
  });

  test('loading and load-error states (stubbed: slow, then failing, settings read)', async ({ page, request }) => {
    const s = await freshVerifiedSession(request);
    await useSession(page, s);
    let fail = true;
    await page.route('**/api/user/settings', async (route) => {
      if (route.request().method() !== 'GET') return route.continue();
      await new Promise((r) => setTimeout(r, 1_000));
      if (fail) return route.fulfill({ status: 500, contentType: 'application/json', body: JSON.stringify({ code: 'SERVER_ERROR', message: 'Server error' }) });
      return route.continue();
    });
    await page.goto('/settings');
    await page.getByRole('button', { name: 'Custom instructions' }).click();
    await expect(page.getByRole('status', { name: 'Loading custom instructions' })).toBeVisible();
    await expect(page.getByRole('alert')).toContainText("Couldn't load your instructions.");

    fail = false;
    await page.getByRole('button', { name: 'Try again' }).click();
    await expect(page.getByRole('switch', { name: 'Use custom instructions' })).toBeVisible();
  });
});

// ─── 375px ──────────────────────────────────────────────────────────────────────

test.describe('phone width (375px)', () => {
  test.use({ viewport: { width: 375, height: 740 }, isMobile: true, hasTouch: true });

  const noSidewaysScroll = async (page: Page) => {
    const { scrollWidth, innerWidth } = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth, innerWidth: window.innerWidth,
    }));
    expect(scrollWidth).toBeLessThanOrEqual(innerWidth);
  };

  test('custom instructions and the composer\'s cost hint and banner fit, with no sideways scroll', async ({ page, request, context }) => {
    const s = await freshVerifiedSession(request);
    await useSession(page, s);

    await openInstructions(page);
    await noSidewaysScroll(page);
    for (const loc of [page.getByLabel('About you'), page.getByLabel('How should it respond'), page.getByRole('button', { name: 'Save' })]) {
      const box = await loc.boundingBox();
      expect(box).not.toBeNull();
      expect(box!.x).toBeGreaterThanOrEqual(0);
      expect(box!.x + box!.width).toBeLessThanOrEqual(375);
    }

    await page.goto('/chat/new');
    await send(page, 'phone [fake:slow]');
    await expect(liveReply(page)).toContainText('tick1', { timeout: 15_000 });
    await page.locator('textarea').fill('what would this cost on a phone');
    await expect(page.getByTestId('cost-hint')).toBeVisible();
    await context.setOffline(true);
    await expect(banner(page)).toBeVisible();
    const box = await banner(page).boundingBox();
    expect(box!.x + box!.width).toBeLessThanOrEqual(375);
    await noSidewaysScroll(page);
    await context.setOffline(false);
    await stopBtn(page).click();
    await expect(sendBtn(page)).toBeVisible({ timeout: 15_000 });
  });
});
