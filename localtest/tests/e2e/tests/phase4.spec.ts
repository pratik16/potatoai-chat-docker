import { createHmac, randomUUID } from 'node:crypto';
import { test, expect, type Page, type APIRequestContext, type Route } from '@playwright/test';
import { API_URL } from '../guard';
import {
  authHeaders, freshVerifiedSession, send, sendAndWait, useSession, type Session,
} from './helpers';

/**
 * Replica phase 4, web: search across chats (F003), temporary chat (F007), more file
 * types with drop and paste (F013), the context notice and summary (G03), memory (F011),
 * credit packs (F038), and the web-only items A10/U11 (lazy renderer) and U08 (scroll).
 * Contract: replica/contracts/phase4.md.
 *
 * Real localtest API wherever the backend can produce the state. A test stubs a response
 * only where it can't on demand (Stripe is unreachable locally; a context window that
 * overflows; an async memory job), and says "stubbed" in its title. Every test that
 * changes an account uses a fresh verified one.
 */

const assistant = (page: Page) => page.locator('[data-message-role="assistant"]');
const userMsg   = (page: Page) => page.locator('[data-message-role="user"]');
const rand = () => Math.random().toString(36).slice(2, 8);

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

const json = (status: number, body: unknown) => ({ status, contentType: 'application/json', body: JSON.stringify(body) });

async function apiNewChat(request: APIRequestContext, s: Session, title: string, extra: Record<string, unknown> = {}): Promise<string> {
  const res = await request.post(`${API_URL}/api/chats`, { headers: authHeaders(s), data: { title, model: 'auto', ...extra } });
  expect(res.ok(), await res.text()).toBeTruthy();
  const chat = await res.json();
  return chat.id ?? chat._id;
}

async function apiChat(request: APIRequestContext, s: Session, chatId: string) {
  const res = await request.get(`${API_URL}/api/chats/${chatId}`, { headers: authHeaders(s) });
  expect(res.ok(), await res.text()).toBeTruthy();
  return res.json() as Promise<{
    id: string; title: string; temporary?: boolean;
    messages: { _id: string; role: string; content: string; attachments?: { filename: string; truncated?: boolean; extracted_chars?: number }[] }[];
  }>;
}

/** A saved transcript, as `GET /chats/{id}` returns it, for the stubbed renderer tests. */
function transcript(chatId: string, messages: Array<Partial<Record<string, unknown>> & { role: string; content: string }>, extra: Record<string, unknown> = {}) {
  const now = new Date().toISOString();
  return {
    id: chatId, _id: chatId, title: 'Stub chat', model: 'auto', project_id: null, starred: false,
    last_message_at: now, message_count: messages.length, created_at: now, system_prompt: null,
    share_token: null, share: null, has_more: false, streaming: false, ...extra,
    messages: messages.map((m, i) => {
      const id = (i + 1).toString(16).padStart(24, 'a');
      return {
        id, _id: id, chat_id: chatId, model: 'auto', thinking_content: null, artifacts: [], attachments: [],
        input_tokens: null, output_tokens: null, credits_deducted: null, edited_at: null, is_branch_root: false,
        created_at: now, status: 'done', ...m,
      };
    }),
  };
}

/** Routes `GET /api/chats/{id}` (any query) to a fixed transcript. */
async function stubChat(page: Page, chatId: string, body: unknown) {
  await page.route((url) => url.pathname === `/api/chats/${chatId}`, (route) => (
    route.request().method() === 'GET' ? route.fulfill(json(200, body)) : route.continue()
  ));
}

test.afterEach(async ({ page }) => { await page.unrouteAll({ behavior: 'ignoreErrors' }); });

// ─── §1 F003 / A08: search across chats ─────────────────────────────────────────

test.describe('search across chats (F003)', () => {
  test('title and message matches with a highlighted snippet; a message match opens there and is highlighted', async ({ page, request }) => {
    test.setTimeout(120_000);
    const s = await freshVerifiedSession(request, 'e2e-p4-search');
    const word = `quokka${rand()}`;
    const titleWord = `wombat${rand()}`;
    await apiNewChat(request, s, `Planning ${titleWord} trip`);
    await useSession(page, s);
    await page.goto('/chat/new');
    await sendAndWait(page, `tell me about the ${word} please`, new RegExp(`You said: tell me about the ${word}`));
    const chatId = chatIdOf(page);
    await page.goto('/chat/new');

    // One character never reaches the server; two or more do, once typing stops (300ms).
    let searches = 0;
    page.on('request', (r) => { if (r.url().includes('/api/chats/search')) searches++; });
    const box = page.getByRole('searchbox', { name: 'Search chats and messages' });
    await box.fill('q');
    await page.waitForTimeout(700);
    expect(searches).toBe(0);

    await box.fill(titleWord);
    const titleHit = page.getByTestId('search-result').filter({ hasText: titleWord });
    await expect(titleHit).toHaveAttribute('data-match', 'title');
    await expect(titleHit.locator('mark')).toHaveText(titleWord);

    await box.fill(word);
    const hit = page.getByTestId('search-result').filter({ hasText: word });
    await expect(hit).toHaveCount(1);
    await expect(hit).toHaveAttribute('data-match', 'message');
    await expect(hit.locator('mark').first()).toHaveText(new RegExp(word, 'i'));
    await expect(hit).toHaveAttribute('href', new RegExp(`/chat/${chatId}\\?m=[0-9a-f]{24}$`));

    await hit.click();
    await expect(page).toHaveURL(new RegExp(`/chat/${chatId}$`));
    const marked = page.locator('[data-highlighted="true"]');
    await expect(marked).toHaveCount(1);
    await expect(marked).toContainText(word);
    await expect(marked).toBeInViewport();
    // The ring fades after a few seconds.
    await expect(marked).toHaveCount(0, { timeout: 8_000 });

    // No results, then clearing the box brings the chat list back.
    await box.fill(`nothing${rand()}zz`);
    await expect(page.getByTestId('search-empty')).toBeVisible();
    await page.getByRole('button', { name: 'Clear search' }).click();
    await expect(page.getByTestId('search-results')).toHaveCount(0);
  });

  test('another account never finds my chats (real API isolation)', async ({ page, request }) => {
    const owner = await freshVerifiedSession(request, 'e2e-p4-iso-a');
    const other = await freshVerifiedSession(request, 'e2e-p4-iso-b');
    const word = `platypus${rand()}`;
    await apiNewChat(request, owner, `Secret ${word}`);
    await useSession(page, other);
    await page.goto('/chat/new');
    await page.getByRole('searchbox', { name: 'Search chats and messages' }).fill(word);
    await expect(page.getByTestId('search-empty')).toBeVisible();
    const res = await request.get(`${API_URL}/api/chats/search?q=${word}`, { headers: authHeaders(other) });
    expect((await res.json()).results).toEqual([]);
  });

  test('loading, error with retry, rate limit, offline title filter, 375px (stubbed failures)', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p4-search-err');
    const titleWord = `kiwi${rand()}`;
    await apiNewChat(request, s, `About ${titleWord}`);
    await useSession(page, s);
    await page.setViewportSize({ width: 375, height: 740 });
    await page.goto('/chat/new');
    await page.getByRole('button', { name: 'Open sidebar' }).click();

    let mode: 'slow' | 'fail' | '429' | 'real' = 'slow';
    let release: () => void = () => {};
    const held = new Promise<void>((r) => { release = r; });
    await page.route('**/api/chats/search**', async (route: Route) => {
      if (mode === 'slow') { await held; return route.continue(); }
      if (mode === 'fail') return route.fulfill(json(500, { code: 'SERVER_ERROR', message: 'x' }));
      if (mode === '429') return route.fulfill(json(429, { code: 'RATE_LIMIT_EXCEEDED', message: 'x', retry_after_seconds: 20 }));
      return route.continue();
    });

    const box = page.getByRole('searchbox', { name: 'Search chats and messages' });
    await box.fill(titleWord);
    await expect(page.getByText('Searching…')).toBeVisible();
    await noSidewaysScroll(page);
    release();
    await expect(page.getByTestId('search-result').first()).toBeVisible();

    mode = 'fail';
    await box.fill(`${titleWord}x`);
    await expect(page.getByTestId('search-error')).toContainText("Search isn't working right now.");
    mode = 'real';
    await page.getByTestId('search-error').getByRole('button', { name: 'Retry' }).click();
    await expect(page.getByTestId('search-empty')).toBeVisible();

    mode = '429';
    await box.fill(`${titleWord}y`);
    await expect(page.getByTestId('search-error')).toContainText('Too many searches.');

    // Offline: titles already loaded are filtered here, and the box says so.
    mode = 'real';
    await page.context().setOffline(true);
    await box.fill(titleWord);
    await expect(page.getByTestId('search-offline')).toBeVisible();
    await expect(page.getByRole('link', { name: new RegExp(titleWord) })).toBeVisible();
    await page.context().setOffline(false);
    await noSidewaysScroll(page);
  });
});

// ─── §2 F007: temporary chat ────────────────────────────────────────────────────

test.describe('temporary chat (F007)', () => {
  test('the toggle starts a temporary chat: banner, not listed, not searchable, no share/move/branch', async ({ page, request }) => {
    test.setTimeout(120_000);
    const s = await freshVerifiedSession(request, 'e2e-p4-temp');
    await useSession(page, s);
    await page.goto('/chat/new');
    const toggle = page.getByRole('switch', { name: 'Temporary chat' });
    await expect(toggle).toHaveAttribute('aria-checked', 'false');
    await toggle.click();
    await expect(toggle).toHaveAttribute('aria-checked', 'true');
    await expect(page.getByTestId('temporary-banner')).toContainText('not saved to your history, not used for memory, deleted after 24 hours');

    const word = `ghost${rand()}`;
    const created = page.waitForRequest((r) => r.method() === 'POST' && new URL(r.url()).pathname === '/api/chats');
    await sendAndWait(page, `a ${word} message`, new RegExp(`You said: a ${word}`));
    expect((await created).postDataJSON()).toMatchObject({ temporary: true });
    const chatId = chatIdOf(page);

    await expect(page.getByTestId('temporary-banner')).toBeVisible();
    expect((await apiChat(request, s, chatId)).temporary).toBe(true);
    // Not in the sidebar list (nor the API's), not searchable.
    await expect(page.locator(`aside a[href="/chat/${chatId}"]`)).toHaveCount(0);
    const list = await (await request.get(`${API_URL}/api/chats`, { headers: authHeaders(s) })).json();
    expect(list.data.map((c: { id?: string; _id?: string }) => c.id ?? c._id)).not.toContain(chatId);
    const found = await (await request.get(`${API_URL}/api/chats/search?q=${word}`, { headers: authHeaders(s) })).json();
    expect(found.results).toEqual([]);
    // No share, move, branch or edit on a temporary chat; the API refuses them too.
    await expect(page.getByRole('button', { name: 'Share chat' })).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'More chat options' })).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Branch from here' })).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Edit message' })).toHaveCount(0);
    const share = await request.post(`${API_URL}/api/chats/${chatId}/share`, { headers: authHeaders(s) });
    expect(share.status()).toBe(409);
    expect((await share.json()).code).toBe('TEMPORARY_CHAT');

    // It stays on for the next new chat this session, until switched off.
    await page.getByRole('link', { name: 'New chat' }).click();
    const again = page.getByRole('switch', { name: 'Temporary chat' });
    await expect(again).toHaveAttribute('aria-checked', 'true');
    await again.click();
    await expect(again).toHaveAttribute('aria-checked', 'false');
    await expect(page.getByTestId('temporary-banner')).toHaveCount(0);
  });
});

// ─── §3 F013: file types, drop, paste ───────────────────────────────────────────

test.describe('files (F013)', () => {
  test('the picker accepts docx/xlsx/csv; a long CSV is sent, priced and marked truncated', async ({ page, request }) => {
    test.setTimeout(120_000);
    const s = await freshVerifiedSession(request, 'e2e-p4-files');
    await useSession(page, s);
    await page.goto('/chat/new');
    const accept = await page.getByTestId('file-input').getAttribute('accept');
    for (const ext of ['.docx', '.xlsx', '.csv', '.pdf', '.md', '.txt']) expect(accept).toContain(ext);

    // 3,000 rows, 120,000+ characters: over both caps (500 rows for CSV, 50,000 characters).
    const rows = Array.from({ length: 3000 }, (_, i) => `row${i},value ${i},another column`).join('\n');
    const estimate = page.waitForRequest((r) => r.url().endsWith('/api/chats/estimate')
      && JSON.stringify(r.postDataJSON()?.attachments ?? []).includes('"type":"csv"'));
    await page.getByTestId('file-input').setInputFiles({ name: 'big.csv', mimeType: 'text/csv', buffer: Buffer.from(rows) });
    const chip = page.getByTestId('file-chip');
    await expect(chip).toContainText('big.csv');
    await expect(chip).toContainText('CSV');
    const body = (await estimate).postDataJSON();
    expect(body.attachments[0]).toMatchObject({ type: 'csv', size_bytes: Buffer.byteLength(rows) });

    await sendAndWait(page, 'summarise this table', /You said: summarise this table/);
    const chatId = chatIdOf(page);
    const saved = await apiChat(request, s, chatId);
    const att = saved.messages.find((m) => m.role === 'user')!.attachments![0];
    expect(att).toMatchObject({ filename: 'big.csv', truncated: true });
    expect(att.extracted_chars).toBeLessThanOrEqual(50_000);
    await page.reload();
    await expect(userMsg(page).getByTestId('attachment-truncated')).toBeVisible();
  });

  test('drop files anywhere and paste a screenshot; a refused type is explained', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p4-drop');
    await useSession(page, s);
    await page.goto('/chat/new');

    const dt = await page.evaluateHandle(() => {
      const d = new DataTransfer();
      d.items.add(new File(['name,age\nAda,36\n'], 'people.csv', { type: 'text/csv' }));
      return d;
    });
    await page.dispatchEvent('main', 'dragenter', { dataTransfer: dt });
    await expect(page.getByTestId('drop-zone')).toContainText('Drop files to attach');
    await page.dispatchEvent('main', 'drop', { dataTransfer: dt });
    await expect(page.getByTestId('drop-zone')).toHaveCount(0);
    await expect(page.getByTestId('file-chip')).toContainText('people.csv');

    // A pasted screenshot (no text on the clipboard) attaches as an image.
    await page.locator('textarea').evaluate((el) => {
      const d = new DataTransfer();
      const png = Uint8Array.from(atob('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=='), (c) => c.charCodeAt(0));
      d.items.add(new File([png], 'image.png', { type: 'image/png' }));
      el.dispatchEvent(new ClipboardEvent('paste', { clipboardData: d, bubbles: true, cancelable: true }));
    });
    await expect(page.locator('img[alt^="pasted-"]')).toBeVisible();

    // An executable never leaves the browser.
    await page.getByTestId('file-input').setInputFiles({ name: 'setup.exe', mimeType: 'application/octet-stream', buffer: Buffer.from('MZ') });
    await expect(page.getByText(/setup\.exe: attach PDF, Word/)).toBeVisible();
    await expect(page.getByTestId('file-chip')).toHaveCount(1);
  });

  test('a file the server cannot read is explained by code (stubbed 422 ATTACHMENT_UNREADABLE)', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p4-unread');
    await useSession(page, s);
    const chatId = await apiNewChat(request, s, 'unreadable');
    await page.route(`**/api/chats/${chatId}/messages`, (route) => route.fulfill(json(422, { code: 'ATTACHMENT_UNREADABLE', message: '' })));
    await page.goto(`/chat/${chatId}`);
    await page.getByTestId('file-input').setInputFiles({ name: 'locked.docx', mimeType: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document', buffer: Buffer.from('not a zip') });
    await send(page, 'read this');
    const notice = page.getByTestId('chat-error');
    await expect(notice).toHaveAttribute('data-code', 'ATTACHMENT_UNREADABLE');
    await expect(notice).toContainText("We couldn't read that file.");
  });
});

// ─── §4 G03: context notice and summary ─────────────────────────────────────────

test.describe('context notice (G03)', () => {
  test('the notice under the latest reply, Summarise and continue opens the summary chat (stubbed: a context overflow and the summary)', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p4-ctx');
    await useSession(page, s);
    const chatId = await apiNewChat(request, s, 'Long chat');
    const nextId = await apiNewChat(request, s, 'Long chat (continued)');
    await stubChat(page, chatId, transcript(chatId, [
      { role: 'user', content: 'first' },
      { role: 'assistant', content: 'older reply' },
      { role: 'user', content: 'latest' },
      { role: 'assistant', content: 'latest reply', context_dropped_turns: 3, context_dropped_messages: 6 },
    ]));
    await stubChat(page, nextId, transcript(nextId, [
      { role: 'assistant', kind: 'summary', content: 'You were planning a **trip**.' },
    ], { title: 'Long chat (continued)' }));
    let calls = 0;
    await page.route(`**/api/chats/${chatId}/continue-summary`, (route) => {
      calls++;
      return calls === 1
        ? route.fulfill(json(429, { code: 'RATE_LIMIT_EXCEEDED', message: 'x', retry_after_seconds: 600 }))
        : route.fulfill(json(201, { chat: { id: nextId, _id: nextId, title: 'Long chat (continued)', model: 'auto', project_id: null, starred: false, last_message_at: null, message_count: 1, created_at: new Date().toISOString() } }));
    });

    await page.goto(`/chat/${chatId}`);
    const notice = page.getByTestId('context-notice');
    await expect(notice).toHaveCount(1);
    await expect(notice).toContainText('The model can no longer see the first 6 messages of this chat.');
    const go = notice.getByRole('button', { name: 'Summarise and continue in a new chat' });
    await go.click();
    await expect(page.getByText('Try again in 10 minutes.')).toBeVisible();
    await go.click();
    await expect(page).toHaveURL(`/chat/${nextId}`);
    const card = page.getByTestId('summary-card');
    await expect(card.getByRole('heading', { name: 'Summary of the previous chat' })).toBeVisible();
    await expect(card.locator('strong')).toHaveText('trip');
  });
});

test.describe('context notice (G03), real summary', () => {
  test('Summarise and continue writes a real summary into a new chat (stubbed only: the overflow flag on the reply)', async ({ page, request }) => {
    test.setTimeout(120_000);
    const s = await freshVerifiedSession(request, 'e2e-p4-ctx-real');
    await useSession(page, s);
    await page.goto('/chat/new');
    await sendAndWait(page, 'first question about tides', /You said: first question about tides/);
    const chatId = chatIdOf(page);
    // Forcing a real overflow means shrinking the shared model's context window, which
    // would race other suites; mark the saved reply as having dropped two messages instead.
    await page.route((url) => url.pathname === `/api/chats/${chatId}`, async (route) => {
      if (route.request().method() !== 'GET') return route.continue();
      const res = await route.fetch();
      const body = await res.json();
      const last = [...body.messages].reverse().find((m: { role: string }) => m.role === 'assistant');
      if (last) Object.assign(last, { context_dropped_turns: 1, context_dropped_messages: 2 });
      return route.fulfill({ response: res, json: body });
    });
    await page.reload();
    const notice = page.getByTestId('context-notice');
    await expect(notice).toContainText('The model can no longer see the first 2 messages of this chat.');
    await notice.getByRole('button', { name: 'Summarise and continue in a new chat' }).click();
    await expect(page).not.toHaveURL(new RegExp(`/chat/${chatId}$`), { timeout: 30_000 });
    await expect(page).toHaveURL(/\/chat\/[0-9a-f]{24}$/);
    const card = page.getByTestId('summary-card');
    await expect(card.getByRole('heading', { name: 'Summary of the previous chat' })).toBeVisible();
    await expect(card).toContainText(/Fake summary of \d+ messages/);
    // The new chat is an ordinary one: listed, and the old one is still there.
    await expect(page.locator(`aside a[href="${new URL(page.url()).pathname}"]`)).toHaveCount(1);
    await expect(page.locator(`aside a[href="/chat/${chatId}"]`)).toHaveCount(1);
  });
});

// ─── §5 F011: memory ────────────────────────────────────────────────────────────

interface StubMemory { id: string; text: string; created_at: string; source_chat_id: string | null }

/** An in-page memory store behind the §5 routes, for the stubbed memory tests. */
async function stubMemories(page: Page, initial: StubMemory[], opts: { enabled?: boolean; noticeSeen?: boolean } = {}) {
  const state = { enabled: opts.enabled ?? true, notice_seen: opts.noticeSeen ?? false, memories: [...initial] };
  const calls: string[] = [];
  await page.route('**/api/user/memories**', async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname;
    calls.push(`${req.method()} ${path}`);
    if (path === '/api/user/memories' && req.method() === 'GET') return route.fulfill(json(200, state));
    if (path === '/api/user/memories' && req.method() === 'DELETE') { state.memories = []; return route.fulfill(json(200, { deleted: true })); }
    if (path === '/api/user/memories/settings') { state.enabled = req.postDataJSON().enabled; return route.fulfill(json(200, { enabled: state.enabled })); }
    if (path === '/api/user/memories/notice-seen') { state.notice_seen = true; return route.fulfill(json(200, { notice_seen: true })); }
    const id = path.split('/').pop()!;
    if (req.method() === 'DELETE') { state.memories = state.memories.filter((m) => m.id !== id); return route.fulfill(json(200, { deleted: true })); }
    if (req.method() === 'PATCH') {
      const text: string = req.postDataJSON().text;
      if (text.length > 300) return route.fulfill(json(422, { code: 'MEMORY_TEXT_INVALID', message: 'x' }));
      const m = state.memories.find((x) => x.id === id)!;
      m.text = text;
      return route.fulfill(json(200, m));
    }
    return route.continue();
  });
  return { state, calls };
}

test.describe('memory (F011)', () => {
  test('real: the one-time notice, a fact remembered from a message, its marker, and Settings > Memory', async ({ page, request }) => {
    test.setTimeout(120_000);
    const s = await freshVerifiedSession(request, 'e2e-p4-mem-real');
    await useSession(page, s);
    await page.goto('/chat/new');
    const notice = page.getByTestId('memory-notice');
    await expect(notice).toBeVisible();
    await notice.getByRole('button', { name: 'Got it' }).click();
    await expect(notice).toHaveCount(0);
    await expect.poll(async () => (await (await request.get(`${API_URL}/api/user/memories`, { headers: authHeaders(s) })).json()).notice_seen).toBe(true);

    await sendAndWait(page, 'I live in Hobart. What are the tides like?', /You said: I live in Hobart/);
    // Extraction runs on the light queue after the reply; the marker arrives on a re-read.
    await expect.poll(async () => {
      const r = await (await request.get(`${API_URL}/api/user/memories`, { headers: authHeaders(s) })).json();
      return r.memories.map((m: { text: string }) => m.text).join('|');
    }, { timeout: 30_000 }).toMatch(/Hobart/);
    await expect(async () => {
      await page.reload();
      await expect(assistant(page).getByTestId('memory-updated')).toHaveText('Memory updated', { timeout: 3_000 });
    }).toPass({ timeout: 30_000 });

    await assistant(page).getByTestId('memory-updated').click();
    await expect(page).toHaveURL(/\/settings\?section=memory$/);
    const row = page.getByTestId('memory-row').filter({ hasText: 'Hobart' });
    await expect(row).toHaveCount(1);
    await page.getByRole('button', { name: /^Delete memory: .*Hobart/ }).click();
    await expect(page.getByTestId('memory-empty')).toBeVisible();
    await expect.poll(async () => (await (await request.get(`${API_URL}/api/user/memories`, { headers: authHeaders(s) })).json()).memories).toEqual([]);
    await page.reload();
    await expect(page.getByTestId('memory-notice')).toHaveCount(0);
  });

  test('Settings > Memory: list, edit, delete, turn off, delete all with confirm, empty state (stubbed memory API)', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p4-mem');
    await useSession(page, s);
    const now = new Date().toISOString();
    const { state, calls } = await stubMemories(page, [
      { id: 'm1', text: 'Works as a nurse in Perth', created_at: now, source_chat_id: null },
      { id: 'm2', text: 'Prefers metric units', created_at: now, source_chat_id: null },
    ], { noticeSeen: true });

    await page.goto('/settings?section=memory');
    await expect(page.getByRole('heading', { name: 'Memory', level: 2 })).toBeVisible();
    const rows = page.getByTestId('memory-row');
    await expect(rows).toHaveCount(2);
    await expect(page.getByText('(2 of 100)')).toBeVisible();

    await page.getByRole('button', { name: 'Edit memory: Works as a nurse in Perth' }).click();
    const edit = page.getByLabel('Edit memory', { exact: true });
    await edit.fill('x'.repeat(301));
    await expect(page.getByRole('button', { name: 'Save' })).toBeDisabled();
    await edit.fill('Works as a nurse in Fremantle');
    await page.getByRole('button', { name: 'Save' }).click();
    await expect(rows.first()).toContainText('Fremantle');
    expect(state.memories[0].text).toBe('Works as a nurse in Fremantle');

    await page.getByRole('button', { name: 'Delete memory: Prefers metric units' }).click();
    await expect(rows).toHaveCount(1);

    const sw = page.getByRole('switch', { name: 'Use memory' });
    await expect(sw).toHaveAttribute('aria-checked', 'true');
    await sw.click();
    await expect(sw).toHaveAttribute('aria-checked', 'false');
    expect(state.enabled).toBe(false);

    await page.getByRole('button', { name: 'Delete all' }).click();
    const confirm = page.getByRole('alertdialog', { name: 'Delete all memories?' });
    await expect(confirm.getByRole('button', { name: 'Cancel' })).toBeFocused();
    await confirm.getByRole('button', { name: 'Delete all' }).click();
    await expect(page.getByTestId('memory-empty')).toContainText('No memories yet.');
    expect(calls).toContain('DELETE /api/user/memories');
  });

  test('the one-time notice: Got it hides it for good; Manage opens Settings > Memory (stubbed memory API)', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p4-notice');
    await useSession(page, s);
    const { state } = await stubMemories(page, []);
    await page.goto('/chat/new');
    const notice = page.getByTestId('memory-notice');
    await expect(notice).toContainText('Memory is on: the assistant remembers useful facts across chats. Manage or turn off in Settings.');
    await notice.getByRole('button', { name: 'Got it' }).click();
    await expect(notice).toHaveCount(0);
    expect(state.notice_seen).toBe(true);
    await page.reload();
    await expect(page.getByTestId('memory-notice')).toHaveCount(0);

    state.notice_seen = false;
    await page.reload();
    await page.getByTestId('memory-notice').getByRole('link', { name: 'Manage' }).click();
    await expect(page).toHaveURL(/\/settings\?section=memory$/);
    await expect(page.getByTestId('memory-empty')).toBeVisible();
  });

  test('a reply that saved a memory shows Memory updated, linking to Settings (stubbed transcript)', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p4-marker');
    await useSession(page, s);
    await stubMemories(page, [], { noticeSeen: true });
    const chatId = await apiNewChat(request, s, 'marker');
    await stubChat(page, chatId, transcript(chatId, [
      { role: 'user', content: 'remember that I live in Hobart' },
      { role: 'assistant', content: 'Noted.', memory_updated: true },
    ]));
    await page.goto(`/chat/${chatId}`);
    const marker = assistant(page).getByTestId('memory-updated');
    await expect(marker).toHaveText('Memory updated');
    await marker.click();
    await expect(page).toHaveURL(/\/settings\?section=memory$/);
  });

  test('Memory settings: load error with Try again, and 375px (stubbed failure)', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p4-mem-err');
    await useSession(page, s);
    await page.setViewportSize({ width: 375, height: 740 });
    let fail = true;
    await page.route('**/api/user/memories', (route) => (fail
      ? route.fulfill(json(500, { code: 'SERVER_ERROR', message: 'x' }))
      : route.fulfill(json(200, { enabled: true, notice_seen: true, memories: [] }))));
    await page.goto('/settings?section=memory');
    await expect(page.getByText("Couldn't load your memories.")).toBeVisible();
    fail = false;
    await page.getByRole('button', { name: 'Try again' }).click();
    await expect(page.getByTestId('memory-empty')).toBeVisible();
    await noSidewaysScroll(page);
  });
});

// ─── §6 F038: credit packs ──────────────────────────────────────────────────────

const PACKS = { packs: [
  { code: 'pack_5',  name: 'Starter', credits: 3000,  price_cents: 500,  currency: 'AUD' },
  { code: 'pack_10', name: 'Regular', credits: 6500,  price_cents: 1000, currency: 'AUD' },
  { code: 'pack_20', name: 'Large',   credits: 14000, price_cents: 2000, currency: 'AUD' },
] };
const inAYear = new Date(Date.now() + 365 * 86_400_000).toISOString();

interface Expiring { purchased_remaining: number; lots: { credits_remaining: number; expires_at: string }[]; next_expiry_at: string | null }

async function stubBilling(page: Page, purchases: unknown[] = [], expiring: Expiring = { purchased_remaining: 0, lots: [], next_expiry_at: null }) {
  await page.route('**/api/billing/packs', (route) => route.fulfill(json(200, PACKS)));
  await page.route('**/api/billing/purchases', (route) => route.fulfill(json(200, { purchases })));
  await page.route('**/api/billing/credits/expiring', (route) => route.fulfill(json(200, expiring)));
}

/** The localtest-only Stripe webhook secret (backend/.env.localtest; also in tests/phase4.py). */
const WEBHOOK_SECRET = 'whsec_localtest_phase4_only';

/** Posts a signed checkout.session.completed to the real webhook, as Stripe would after payment. */
async function paidWebhook(request: APIRequestContext, userId: number, sessionId: string) {
  const payload = JSON.stringify({
    id: `evt_${randomUUID().replace(/-/g, '').slice(0, 20)}`, object: 'event', type: 'checkout.session.completed',
    api_version: '2024-06-20', created: Math.floor(Date.now() / 1000),
    data: { object: {
      id: sessionId, object: 'checkout.session', mode: 'payment', payment_status: 'paid', status: 'complete',
      client_reference_id: String(userId), customer: `cus_fake_${userId}`, payment_intent: `pi_${randomUUID().slice(0, 16)}`,
      amount_total: 500, currency: 'aud', metadata: { user_id: String(userId), pack_code: 'pack_5', credits: '3000' },
    } },
  });
  const ts = Math.floor(Date.now() / 1000);
  const sig = createHmac('sha256', WEBHOOK_SECRET).update(`${ts}.${payload}`).digest('hex');
  const res = await request.post(`${API_URL}/api/billing/webhook`, {
    headers: { 'Stripe-Signature': `t=${ts},v1=${sig}`, 'Content-Type': 'application/json' }, data: payload,
  });
  expect(res.ok(), await res.text()).toBeTruthy();
}

test.describe('buy credits (F038)', () => {
  test('real: packs from the API, checkout refused without Stripe, then a signed webhook lands the purchase with its expiry', async ({ page, request }) => {
    test.setTimeout(90_000);
    const s = await freshVerifiedSession(request, 'e2e-p4-buy-real');
    const me = await (await request.get(`${API_URL}/api/auth/me`, { headers: authHeaders(s) })).json();
    await useSession(page, s);
    await page.goto('/usage');
    const cards = page.getByTestId('pack-card');
    await expect(cards).toHaveCount(3);
    await expect(cards.nth(0)).toContainText('3,000');
    await expect(cards.nth(0)).toContainText('A$5');
    await expect(cards.nth(1)).toContainText('6,500');
    await expect(cards.nth(2)).toContainText('A$20');
    await expect(cards.first()).toContainText('Credits expire 12 months after purchase');
    await expect(page.getByTestId('purchases-empty')).toBeVisible();

    // Local Stripe keys are unset: the real API answers 503 BILLING_UNAVAILABLE.
    await page.getByRole('button', { name: 'Buy 3,000 credits for A$5' }).click();
    await page.getByRole('button', { name: 'Continue to payment' }).click();
    await expect(page.getByRole('alert')).toContainText("Buying credits isn't available right now.");
    await page.keyboard.press('Escape');

    // Back from a (simulated) payment: the signed webhook grants the pack; the page finds it.
    const sid = `cs_test_${randomUUID().replace(/-/g, '').slice(0, 16)}`;
    await paidWebhook(request, me.id, sid);
    await page.goto(`/usage?purchase=success&session_id=${sid}`);
    await expect(page.getByTestId('purchase-success')).toContainText('3,000 credits added.', { timeout: 20_000 });
    await expect(page.getByTestId('purchased-remaining')).toHaveText('3,000');
    const expiry = new Date(Date.now() + 365 * 86_400_000).getFullYear().toString();
    await expect(page.getByTestId('next-expiry')).toContainText(expiry);
    const row = page.getByTestId('purchase-row');
    await expect(row).toHaveCount(1);
    await expect(row).toContainText('A$5');
    await expect(row).toContainText('Paid');
    await expect(row).toContainText(expiry);
  });

  test('pack cards in AUD with the 12-month expiry, confirm, then the redirect to Stripe Checkout (stubbed: Stripe is unreachable)', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p4-buy');
    await useSession(page, s);
    await stubBilling(page);
    let checkoutBody: unknown = null;
    await page.route('**/api/billing/packs/pack_10/checkout', (route) => {
      checkoutBody = route.request().method();
      return route.fulfill(json(200, { checkout_url: 'https://checkout.stripe.com/c/pay/cs_test_e2e' }));
    });
    await page.route('https://checkout.stripe.com/**', (route) => route.fulfill({ status: 200, contentType: 'text/html', body: '<title>Stripe Checkout (stub)</title><h1>Stripe stub</h1>' }));

    await page.goto('/usage');
    const cards = page.getByTestId('pack-card');
    await expect(cards).toHaveCount(3);
    await expect(cards.nth(0)).toContainText('3,000');
    await expect(cards.nth(0)).toContainText('A$5');
    await expect(cards.nth(2)).toContainText('14,000');
    for (let i = 0; i < 3; i++) await expect(cards.nth(i)).toContainText('Credits expire 12 months after purchase');
    await expect(page.getByTestId('purchases-empty')).toHaveText('No purchases yet.');
    await expect(page.getByTestId('next-expiry')).toContainText('No purchased credits');

    await page.getByRole('button', { name: 'Buy 6,500 credits for A$10' }).click();
    const confirm = page.getByTestId('checkout-confirm');
    await expect(confirm).toContainText('A$10');
    await expect(confirm).toContainText('Credits expire 12 months after purchase.');
    await expect(confirm).toContainText('No subscription.');
    await page.getByRole('button', { name: 'Continue to payment' }).click();
    await expect(page).toHaveURL('https://checkout.stripe.com/c/pay/cs_test_e2e');
    expect(checkoutBody).toBe('POST');
  });

  test('back from Stripe: polls until the purchase lands, then shows the credits and their expiry (stubbed webhook timing)', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p4-paid');
    await useSession(page, s);
    await stubBilling(page, [], { purchased_remaining: 3000, lots: [{ credits_remaining: 3000, expires_at: inAYear }], next_expiry_at: inAYear });
    let polls = 0;
    await page.route('**/api/billing/purchases', (route) => {
      polls++;
      const paid = { id: 1, created_at: new Date().toISOString(), pack_code: 'pack_5', pack_name: 'Starter', credits: 3000, amount_cents: 500, currency: 'AUD', status: 'paid', credits_remaining: 3000, expires_at: inAYear, session_id: 'cs_test_paid' };
      return route.fulfill(json(200, { purchases: polls < 2 ? [] : [paid] }));
    });
    await page.goto('/usage?purchase=success&session_id=cs_test_paid');
    await expect(page.getByTestId('purchase-pending')).toContainText('Payment received. Adding your credits…');
    await expect(page.getByTestId('purchase-success')).toContainText('3,000 credits added.', { timeout: 15_000 });
    await expect(page.getByTestId('purchase-success')).toContainText('These credits expire on');
    await expect(page.getByTestId('purchased-remaining')).toHaveText('3,000');
    const row = page.getByTestId('purchase-row');
    await expect(row).toContainText('Starter');
    await expect(row).toContainText('A$5');
    await expect(row).toContainText('Paid');
    await page.getByTestId('purchase-success').getByRole('button', { name: 'Dismiss' }).click();
    await expect(page).toHaveURL(/\/usage$/);
  });

  test('cancelled checkout, BILLING_UNAVAILABLE, history at 375px (stubbed)', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p4-cancel');
    await useSession(page, s);
    await page.setViewportSize({ width: 375, height: 740 });
    await stubBilling(page, [
      { id: 2, created_at: new Date().toISOString(), pack_code: 'pack_20', pack_name: 'Large', credits: 14000, amount_cents: 2000, currency: 'AUD', status: 'paid', credits_remaining: 9000, expires_at: inAYear },
      { id: 1, created_at: new Date(Date.now() - 86_400_000).toISOString(), pack_code: 'pack_5', pack_name: 'Starter', credits: 3000, amount_cents: 500, currency: 'AUD', status: 'refunded', credits_remaining: 0, expires_at: inAYear },
    ], { purchased_remaining: 9000, lots: [{ credits_remaining: 9000, expires_at: inAYear }], next_expiry_at: inAYear });
    await page.route('**/api/billing/packs/*/checkout', (route) => route.fulfill(json(503, { code: 'BILLING_UNAVAILABLE', message: 'x' })));

    await page.goto('/usage?purchase=cancelled');
    await expect(page.getByTestId('purchase-cancelled')).toContainText("Checkout cancelled. You weren't charged.");
    await expect(page.getByTestId('purchased-remaining')).toHaveText('9,000');
    await expect(page.getByLabel('Purchases')).toContainText('9,000 left');
    await expect(page.getByLabel('Purchases')).toContainText('Refunded');
    await noSidewaysScroll(page);

    await page.getByRole('button', { name: 'Buy 3,000 credits for A$5' }).click();
    await page.getByRole('button', { name: 'Continue to payment' }).click();
    await expect(page.getByRole('alert')).toContainText("Buying credits isn't available right now.");
    await noSidewaysScroll(page);
  });

  test('out of credits: the cost hint leads to Buy credits on /usage (stubbed estimate)', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p4-broke');
    await useSession(page, s);
    await stubBilling(page);
    await page.route('**/api/chats/estimate', (route) => route.fulfill(json(200, {
      credits_min: 9, credits_max: 9, is_range: false, model_resolved: null, balance: 0, affordable: false, free_topup: null,
    })));
    await page.goto('/chat/new');
    await page.locator('textarea').fill('how much would this cost');
    const short = page.getByTestId('cost-hint-short');
    await expect(short).toContainText('Not enough credits for this message.');
    await short.getByRole('link', { name: 'Buy credits' }).click();
    await expect(page).toHaveURL(/\/usage$/);
    await expect(page.getByRole('heading', { name: 'Buy credits' })).toBeVisible();
  });
});

// ─── §7 A10/U11 and U08 ─────────────────────────────────────────────────────────

test.describe('lighter renderer (A10/U11)', () => {
  test('KaTeX and Prism load only for a reply with maths or code (stubbed transcripts)', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p4-lazy');
    await useSession(page, s);
    const plainId = await apiNewChat(request, s, 'plain');
    const richId  = await apiNewChat(request, s, 'rich');
    await stubChat(page, plainId, transcript(plainId, [
      { role: 'user', content: 'hi' }, { role: 'assistant', content: 'Just **words** here.' },
    ]));
    await stubChat(page, richId, transcript(richId, [
      { role: 'user', content: 'show me' },
      { role: 'assistant', content: 'Euler: $e^{i\\pi} + 1 = 0$\n\n```python\ndef add(a, b):\n    return a + b\n```' },
    ]));
    const chunks: string[] = [];
    page.on('request', (r) => { if (/\/assets\/(katexPlugin|prismHighlight|mathPlugin)-/.test(r.url())) chunks.push(r.url()); });

    await page.goto(`/chat/${plainId}`);
    await expect(assistant(page).locator('strong')).toHaveText('words');
    expect(chunks).toEqual([]);

    await page.goto(`/chat/${richId}`);
    await expect(assistant(page).locator('.katex').first()).toBeVisible();
    await expect(assistant(page).locator('code.language-python .token.keyword').first()).toHaveText('def');
    expect(chunks.some((u) => u.includes('katexPlugin'))).toBe(true);
    expect(chunks.some((u) => u.includes('prismHighlight'))).toBe(true);
  });
});

test.describe('keep the reader\'s scroll (U08)', () => {
  test('scrolling up during a reply stops following and shows Jump to latest; pressing it follows again', async ({ page, request }) => {
    test.setTimeout(120_000);
    const s = await freshVerifiedSession(request, 'e2e-p4-scroll');
    await useSession(page, s);
    await page.setViewportSize({ width: 1000, height: 600 });
    await page.goto('/chat/new');
    await send(page, '[fake:long] write a lot');
    await expect(page.getByRole('button', { name: 'Stop generating' })).toBeVisible();
    // The new chat's own first message stays on screen while the reply is written.
    await expect(userMsg(page)).toHaveCount(1);
    const scroller = page.getByTestId('chat-scroll');
    const distance = () => scroller.evaluate((el) => el.scrollHeight - el.scrollTop - el.clientHeight);
    // Following: the view keeps up with the reply while it grows past a screen.
    await expect.poll(async () => scroller.evaluate((el) => el.scrollHeight > el.clientHeight * 1.5), { timeout: 30_000 }).toBe(true);
    await expect.poll(distance).toBeLessThan(40);
    await expect(page.getByTestId('jump-to-latest')).toHaveCount(0);

    await scroller.hover();
    await page.mouse.wheel(0, -600);
    const jump = page.getByRole('button', { name: 'Jump to latest' });
    await expect(jump).toBeVisible();
    const top = await scroller.evaluate((el) => el.scrollTop);
    await page.waitForTimeout(1_500);
    // The reply kept growing, and the reader stayed where they were.
    expect(Math.abs((await scroller.evaluate((el) => el.scrollTop)) - top)).toBeLessThan(5);
    expect(await distance()).toBeGreaterThan(100);

    await jump.click();
    await expect(jump).toHaveCount(0);
    await expect.poll(distance).toBeLessThan(40);
    await expect(page.getByRole('button', { name: 'Stop generating' })).toHaveCount(0, { timeout: 30_000 });
    await expect.poll(distance).toBeLessThan(40);
  });

  test('a reader who scrolled up stays on their text when the reply finishes', async ({ page, request }) => {
    test.setTimeout(120_000);
    const s = await freshVerifiedSession(request, 'e2e-p4-scroll-end');
    await useSession(page, s);
    await page.setViewportSize({ width: 1000, height: 600 });
    await page.goto('/chat/new');
    await send(page, '[fake:long] write a lot');
    const scroller = page.getByTestId('chat-scroll');
    await expect.poll(async () => scroller.evaluate((el) => el.scrollHeight > el.clientHeight * 3), { timeout: 30_000 }).toBe(true);
    await scroller.hover();
    await page.mouse.wheel(0, -800);
    await expect(page.getByTestId('jump-to-latest')).toBeVisible();
    const top = await scroller.evaluate((el) => el.scrollTop);

    // The live reply settles into the transcript and the chat is re-read: no jump.
    await expect(page.getByRole('button', { name: 'Stop generating' })).toHaveCount(0, { timeout: 30_000 });
    await expect(assistant(page)).toHaveCount(1);
    await page.waitForTimeout(1_000);
    expect(Math.abs((await scroller.evaluate((el) => el.scrollTop)) - top)).toBeLessThan(40);
    await expect(page.getByTestId('jump-to-latest')).toBeVisible();
    await expect(userMsg(page)).toHaveCount(1);
  });
});
