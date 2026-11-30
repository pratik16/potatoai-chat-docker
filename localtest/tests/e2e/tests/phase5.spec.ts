import { test, expect, type Page, type APIRequestContext, type Request } from '@playwright/test';
import { API_URL } from '../guard';
import {
  authHeaders, freshVerifiedSession, send, sendAndWait, useSession, type Session,
} from './helpers';
// Pure, dependency-free web modules, unit-tested here (no test runner in web/).
import { chunkForSpeech, toSpeakableText, MAX_SPEECH_CHUNK } from '../../../../../web/src/utils/speakableText';
import { formatReplyCost, replyUsageLabel } from '../../../../../web/src/utils/formatReplyCost';

/**
 * Replica phase 5, web: reply cost (U13), the Auto tip (U10), keyboard shortcuts (U05),
 * starter prompts (U09), read aloud (U12), voice typing (F014) and the public status page
 * (F025). Contract: replica/contracts/phase5.md.
 *
 * Real localtest API and fake AI wherever the backend can produce the state. The browser's
 * speech APIs are stubbed (a headless browser has no voice or microphone), and so are the
 * status states the local stack can't produce on demand (an outage, an incident, a failing
 * status endpoint); those tests say "stubbed" in the title. Every account-changing test uses
 * a fresh verified account. The whole file runs at 375px wide.
 */

test.use({ viewport: { width: 375, height: 812 } });

const assistant = (page: Page) => page.locator('[data-message-role="assistant"]');
const userMsg   = (page: Page) => page.locator('[data-message-role="user"]');
const composer  = (page: Page) => page.locator('textarea[data-composer]');
const rand = () => Math.random().toString(36).slice(2, 8);
const json = (status: number, body: unknown) => ({ status, contentType: 'application/json', body: JSON.stringify(body) });
const isStop = (r: Request) => r.method() === 'POST' && /\/api\/chats\/[0-9a-f]{24}\/stop$/.test(r.url());
const isSend = (r: Request) => r.method() === 'POST' && /\/api\/chats\/[0-9a-f]{24}\/messages$/.test(r.url());
const TOKENS_AND_COST = /^\d+ tokens · (<1 credit|\d+ credits?)$/;

async function noSidewaysScroll(page: Page) {
  const { scrollWidth, innerWidth } = await page.evaluate(() => ({
    scrollWidth: document.documentElement.scrollWidth, innerWidth: window.innerWidth,
  }));
  expect(scrollWidth).toBeLessThanOrEqual(innerWidth);
}

const chatIdOf = (page: Page) => {
  const id = new URL(page.url()).pathname.split('/').pop() ?? '';
  expect(id).toMatch(/^[0-9a-f]{24}$/);
  return id;
};

async function apiChat(request: APIRequestContext, s: Session, chatId: string) {
  const res = await request.get(`${API_URL}/api/chats/${chatId}`, { headers: authHeaders(s) });
  expect(res.ok(), await res.text()).toBeTruthy();
  return res.json() as Promise<{ messages: { _id: string; role: string; output_tokens: number | null; credits_deducted: number | null }[] }>;
}

async function settingsOf(request: APIRequestContext, s: Session) {
  const res = await request.get(`${API_URL}/api/user/settings`, { headers: authHeaders(s) });
  expect(res.ok(), await res.text()).toBeTruthy();
  return res.json() as Promise<Record<string, unknown>>;
}

/** A saved transcript, as `GET /chats/{id}` returns it, for the stubbed tests. */
function transcript(chatId: string, messages: Array<Record<string, unknown> & { role: string; content: string }>) {
  const now = new Date().toISOString();
  return {
    id: chatId, _id: chatId, title: 'Stub chat', model: 'auto', project_id: null, starred: false,
    last_message_at: now, message_count: messages.length, created_at: now, system_prompt: null,
    share_token: null, share: null, has_more: false, streaming: false,
    messages: messages.map((m, i) => {
      const id = (i + 1).toString(16).padStart(24, 'b');
      return {
        id, _id: id, chat_id: chatId, model: 'auto', thinking_content: null, artifacts: [], attachments: [],
        input_tokens: null, output_tokens: null, credits_deducted: null, edited_at: null, is_branch_root: false,
        created_at: now, status: 'done', ...m,
      };
    }),
  };
}

async function stubChat(page: Page, chatId: string, body: unknown) {
  await page.route((url) => url.pathname === `/api/chats/${chatId}`, (route) => (
    route.request().method() === 'GET' ? route.fulfill(json(200, body)) : route.continue()
  ));
}

const randomChatId = () => Array.from({ length: 24 }, () => '0123456789abcdef'[Math.floor(Math.random() * 16)]).join('');

/** A session whose stored user has these settings (the web reads display settings from it). */
const withUser = (s: Session, extra: Record<string, unknown>): Session => ({ ...s, user: { ...(s.user as object), ...extra } });

test.afterEach(async ({ page }) => { await page.unrouteAll({ behavior: 'ignoreErrors' }); });

// ─── §1 U13: what the reply cost ────────────────────────────────────────────────

test.describe('reply cost (U13)', () => {
  test('unit: credit formatting', () => {
    expect(formatReplyCost(null)).toBeNull();
    expect(formatReplyCost(undefined)).toBeNull();
    expect(formatReplyCost(0)).toBe('0 credits');
    expect(formatReplyCost(0.0004)).toBe('<1 credit');
    expect(formatReplyCost(0.99)).toBe('<1 credit');
    expect(formatReplyCost(1)).toBe('1 credit');
    expect(formatReplyCost(1.4)).toBe('1 credit');
    expect(formatReplyCost(9.5)).toBe('10 credits');
    expect(formatReplyCost(1234)).toBe('1.2k credits');
    expect(replyUsageLabel(412, 9)).toBe('412 tokens · 9 credits');
    expect(replyUsageLabel(412, null)).toBe('412 tokens');
    expect(replyUsageLabel(null, 4)).toBe('4 credits');
    expect(replyUsageLabel(0, null)).toBeNull();
  });

  test('on: the live reply shows tokens and credits from done, the same as the stored reply; off hides it', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p5-cost');
    const put = await request.put(`${API_URL}/api/user/settings`, { headers: authHeaders(s), data: { show_token_count: true } });
    expect(put.ok(), await put.text()).toBeTruthy();
    await useSession(page, withUser(s, { show_token_count: true }));
    await page.goto('/chat/new');

    const word = `cost${rand()}`;
    await sendAndWait(page, `what does ${word} cost`, new RegExp(`You said: what does ${word}`));
    const live = assistant(page).last().getByTestId('token-count');
    await expect(live).toHaveText(TOKENS_AND_COST);
    const liveText = await live.innerText();

    // The stored reply carries the same number the done event did.
    const chat = await apiChat(request, s, chatIdOf(page));
    const stored = chat.messages.filter((m) => m.role === 'assistant').at(-1)!;
    expect(typeof stored.credits_deducted).toBe('number');
    expect(liveText).toBe(replyUsageLabel(stored.output_tokens, stored.credits_deducted));

    await page.reload();
    await expect(assistant(page).last().getByTestId('token-count')).toHaveText(liveText);
    await noSidewaysScroll(page);

    // Off (Settings > AI Models): no count, no cost.
    const chatUrl = page.url();
    await page.goto('/settings?section=ai');
    const sw = page.getByRole('switch', { name: 'Show token count' });
    await expect(sw).toHaveAttribute('aria-checked', 'true');
    const saved = page.waitForResponse((r) => r.url().endsWith('/api/user/settings') && r.request().method() === 'PUT');
    await sw.click();
    await saved;
    await page.evaluate((url) => { window.history.pushState({}, '', url); window.dispatchEvent(new PopStateEvent('popstate')); }, new URL(chatUrl).pathname);
    await expect(assistant(page).last()).toContainText(`You said: what does ${word}`);
    await expect(page.getByTestId('token-count')).toHaveCount(0);
  });

  test('old replies without a cost show tokens only; a free reply says 0 credits (stubbed transcript)', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p5-cost-old');
    await useSession(page, withUser(s, { show_token_count: true }));
    const chatId = randomChatId();
    await stubChat(page, chatId, transcript(chatId, [
      { role: 'user', content: 'one' },
      { role: 'assistant', content: 'Old reply', output_tokens: 50, credits_deducted: null },
      { role: 'user', content: 'two' },
      { role: 'assistant', content: 'Free reply', output_tokens: 40, credits_deducted: 0 },
      { role: 'user', content: 'three' },
      { role: 'assistant', content: 'Cheap reply', output_tokens: 30, credits_deducted: 0.4 },
      { role: 'user', content: 'four' },
      { role: 'assistant', content: 'Auto reply', output_tokens: 412, credits_deducted: 9.25 },
    ]));
    await page.goto(`/chat/${chatId}`);
    const counts = assistant(page).getByTestId('token-count');
    await expect(counts).toHaveText(['50 tokens', '40 tokens · 0 credits', '30 tokens · <1 credit', '412 tokens · 9 credits']);
  });
});

// ─── §2 U10: explain Auto once ──────────────────────────────────────────────────

test.describe('Auto tip (U10)', () => {
  test('shows once with Auto selected; Got it hides it after reload and for the same user in a new browser', async ({ page, request, browser }) => {
    const s = await freshVerifiedSession(request, 'e2e-p5-tip');
    expect((await settingsOf(request, s)).auto_tip_seen_at).toBeNull();
    await useSession(page, s);
    await page.goto('/chat/new');

    const tip = page.getByTestId('auto-tip');
    await expect(tip).toContainText('Auto picks a cheaper model for simple questions and a stronger one for hard ones. You can choose a model yourself any time.');
    await expect(page.getByRole('button', { name: /^Model: Auto/ })).toBeVisible();
    await noSidewaysScroll(page);

    // 375px: with the temporary-chat banner on, the tip and the banner never overlap.
    await page.getByTestId('temporary-toggle').click();
    const banner = await page.getByTestId('temporary-banner').boundingBox();
    const box = await tip.boundingBox();
    expect(banner && box).toBeTruthy();
    expect(box!.y >= banner!.y + banner!.height || box!.y + box!.height <= banner!.y).toBeTruthy();
    await page.getByTestId('temporary-toggle').click();

    const seen = page.waitForResponse((r) => r.url().endsWith('/api/user/auto-tip-seen') && r.request().method() === 'POST');
    await tip.getByRole('button', { name: 'Got it' }).click();
    await expect(tip).toHaveCount(0);
    expect((await seen).status()).toBe(204);
    expect((await settingsOf(request, s)).auto_tip_seen_at).toEqual(expect.any(String));

    // Reload (the stored session still says "not seen": the server's flag wins).
    const read = page.waitForResponse((r) => r.url().endsWith('/api/user/settings') && r.request().method() === 'GET');
    await page.reload();
    await read;
    await expect(page.getByTestId('starter-prompts')).toBeVisible();
    await expect(tip).toHaveCount(0);

    // Same user, a different browser (another device).
    const ctx = await browser.newContext({ baseURL: test.info().project.use.baseURL, viewport: { width: 375, height: 812 } });
    const other = await ctx.newPage();
    await useSession(other, s);
    const read2 = other.waitForResponse((r) => r.url().endsWith('/api/user/settings') && r.request().method() === 'GET');
    await other.goto('/chat/new');
    await read2;
    await expect(other.getByTestId('starter-prompts')).toBeVisible();
    await expect(other.getByTestId('auto-tip')).toHaveCount(0);
    await ctx.close();
  });

  test('hidden when another model is selected; a failed save stays dismissed for the session (stubbed POST)', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p5-tip-fail');
    await useSession(page, s);
    await page.route((url) => url.pathname === '/api/user/auto-tip-seen', (route) => route.fulfill(json(500, { code: 'SERVER_ERROR', message: 'x' })));
    await page.goto('/chat/new');
    const tip = page.getByTestId('auto-tip');
    await expect(tip).toBeVisible();

    await page.getByRole('button', { name: /^Model: Auto/ }).click();
    const options = page.getByRole('option');
    await options.nth(1).click();
    await expect(tip).toHaveCount(0);
    await page.getByRole('button', { name: /^Model: / }).click();
    await page.getByRole('option').first().click();
    await expect(tip).toBeVisible();

    await tip.getByRole('button', { name: 'Got it' }).click();
    await expect(tip).toHaveCount(0);
    await expect(page.getByRole('alert')).toHaveCount(0);
    // In-app navigation (same session): still dismissed.
    await page.keyboard.press('Control+Shift+O');
    await expect(page.getByTestId('starter-prompts')).toBeVisible();
    await expect(tip).toHaveCount(0);
  });
});

// ─── §3 U05: keyboard shortcuts ─────────────────────────────────────────────────

test.describe('keyboard shortcuts (U05)', () => {
  test('Esc stops a real streaming reply from the composer, but not from the search box', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p5-esc');
    await useSession(page, s);
    await page.goto('/chat/new');
    await send(page, 'stop me with esc [fake:slow]');
    const stopBtn = page.getByRole('button', { name: 'Stop generating' });
    await expect(stopBtn).toBeVisible();
    await expect(page.getByText(/tick\s*\d+.*tick\s*\d+/s).first()).toBeVisible({ timeout: 15_000 });

    // In the search box Esc clears the search and nothing else.
    let stops = 0;
    page.on('request', (r) => { if (isStop(r)) stops++; });
    await page.keyboard.press('Control+k');
    const search = page.getByRole('searchbox', { name: 'Search chats and messages' });
    await expect(search).toBeFocused();
    await search.fill('x');
    await search.press('Escape');
    await expect(search).toHaveValue('');
    await page.waitForTimeout(400);
    expect(stops).toBe(0);
    await expect(stopBtn).toBeVisible();

    // In the composer, Esc is Stop.
    await composer(page).focus();
    const stopped = page.waitForRequest(isStop);
    await page.keyboard.press('Escape');
    expect((await (await stopped).response())?.status()).toBe(200);
    await expect(page.getByRole('button', { name: 'Send message' })).toBeVisible({ timeout: 10_000 });
    const chat = await apiChat(request, s, chatIdOf(page));
    expect(chat.messages.at(-1)).toMatchObject({ role: 'assistant' });
  });

  test('Up arrow in the empty composer opens the last message editor; Esc closes it and returns to the composer', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p5-up');
    await useSession(page, s);
    await page.goto('/chat/new');
    const word = `edit${rand()}`;
    await sendAndWait(page, `first ${word}`, new RegExp(`You said: first ${word}`));
    await sendAndWait(page, `second ${word}`, new RegExp(`You said: second ${word}`));
    // The last message has its saved id once the transcript is re-read.
    await expect(userMsg(page).last().getByRole('button', { name: 'Edit message' })).not.toHaveAttribute('aria-disabled', 'true');

    // Not with text in the box.
    await composer(page).fill('draft');
    await composer(page).press('ArrowUp');
    await expect(page.getByTestId('message-editor')).toHaveCount(0);
    await composer(page).fill('');

    await composer(page).press('ArrowUp');
    const editor = page.getByTestId('message-editor');
    await expect(editor).toBeVisible();
    await expect(editor.getByRole('textbox', { name: 'Edit message' })).toHaveValue(`second ${word}`);
    await expect(editor.getByRole('textbox', { name: 'Edit message' })).toBeFocused();
    await expect(userMsg(page).last().getByTestId('message-editor')).toHaveCount(1);

    await page.keyboard.press('Escape');
    await expect(editor).toHaveCount(0);
    await expect(composer(page)).toBeFocused();
    // Nothing was sent or branched.
    await expect(userMsg(page)).toHaveCount(2);
  });

  test('Ctrl+K focuses search (opening the sidebar at 375px), Ctrl+Shift+O starts a new chat, ? and Ctrl+/ open the dialog', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p5-keys');
    await useSession(page, s);
    await page.goto('/chat/new');
    await sendAndWait(page, 'keys please', /You said: keys please/);
    const chatUrl = page.url();

    // 375px: the sidebar starts closed.
    const search = page.getByRole('searchbox', { name: 'Search chats and messages' });
    await expect(page.getByRole('button', { name: 'Open sidebar' })).toBeVisible();
    await page.evaluate(() => (document.activeElement as HTMLElement | null)?.blur());
    await page.keyboard.press('Control+k');
    await expect(search).toBeFocused();
    await expect(search).toBeInViewport();
    expect(page.url()).toBe(chatUrl); // Ctrl+K no longer starts a new chat

    // Not during an IME composition.
    await page.getByRole('button', { name: 'Close sidebar' }).click();
    await page.evaluate(() => {
      (document.activeElement as HTMLElement | null)?.blur();
      window.dispatchEvent(new KeyboardEvent('keydown', { key: 'k', ctrlKey: true, isComposing: true, bubbles: true }));
    });
    // Phase 6: the closed drawer is hidden from the accessibility tree, so find the input by its label.
    await expect(page.locator('input[aria-label="Search chats and messages"]')).not.toBeFocused();

    await page.keyboard.press('Control+Shift+O');
    await expect(page).toHaveURL(/\/chat\/new$/);

    // "?" outside a text field opens the dialog; inside the composer it is just a character.
    await composer(page).fill('');
    await composer(page).press('?');
    await expect(composer(page)).toHaveValue('?');
    await expect(page.getByRole('dialog', { name: 'Keyboard shortcuts' })).toHaveCount(0);
    await composer(page).fill('');
    await composer(page).blur();
    await page.keyboard.press('?');
    const dialog = page.getByRole('dialog', { name: 'Keyboard shortcuts' });
    await expect(dialog).toBeVisible();
    await expect(dialog.getByTestId('shortcut-label')).toHaveText([
      'Search chats', 'New chat', 'Stop the reply being written', 'Edit your last message', 'Send message', 'New line',
      'Show or hide the sidebar', 'Keyboard shortcuts',
    ]);
    // Ctrl on Windows/Linux, with spoken names for screen readers.
    await expect(dialog.locator('kbd', { hasText: 'Ctrl' }).first()).toBeVisible();
    await expect(dialog.getByText('Control plus Shift plus O')).toHaveCount(1);
    await noSidewaysScroll(page);
    await page.keyboard.press('Escape');
    await expect(dialog).toHaveCount(0);

    await page.keyboard.press('Control+/');
    await expect(dialog).toBeVisible();
    await page.keyboard.press('Control+/');
    await expect(dialog).toHaveCount(0);
  });
});

// ─── §4 U09: starter prompts ────────────────────────────────────────────────────

test.describe('starter prompts (U09)', () => {
  test('defaults first, then pinned prompts (newest first); a click fills the composer without sending', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p5-starter');
    const make = async (title: string, content: string) => {
      const res = await request.post(`${API_URL}/api/prompts`, { headers: authHeaders(s), data: { title, content } });
      expect(res.ok(), await res.text()).toBeTruthy();
      const body = await res.json();
      const id = (body.id ?? body.data?.id) as string;
      const pin = await request.patch(`${API_URL}/api/prompts/${id}/pin`, { headers: authHeaders(s) });
      expect(pin.ok(), await pin.text()).toBeTruthy();
    };
    await make('Older pinned', 'Body of the older pinned prompt');
    await make('Newer pinned', 'Body of the newer pinned prompt, long enough to wrap onto more than one line in the composer at 375px wide');
    // An unpinned prompt never shows.
    expect((await request.post(`${API_URL}/api/prompts`, { headers: authHeaders(s), data: { title: 'Not pinned', content: 'x' } })).ok()).toBeTruthy();

    await useSession(page, s);
    // Hold the pinned list back: the defaults show while it loads.
    let release!: () => void;
    const gate = new Promise<void>((r) => { release = r; });
    let asked = '';
    await page.route((url) => url.pathname === '/api/prompts' && url.searchParams.get('pinned') === '1', async (route) => {
      asked = route.request().url();
      await gate;
      await route.continue();
    });
    await page.goto('/chat/new');
    const cards = page.getByTestId('starter-card');
    await expect(cards).toHaveText(['Explain a concept simply', 'Draft an email', 'Summarise a document', 'Plan my week']);
    await expect.poll(() => asked).not.toBe('');
    expect(new URL(asked).searchParams.get('limit')).toBe('4');
    release();
    await expect(cards).toHaveText(['Pinned: Newer pinned', 'Pinned: Older pinned', 'Explain a concept simply', 'Draft an email']);
    await noSidewaysScroll(page);

    let sends = 0;
    page.on('request', (r) => { if (isSend(r) || (r.method() === 'POST' && r.url().endsWith('/api/chats'))) sends++; });
    await cards.first().click();
    const box = composer(page);
    await expect(box).toHaveValue('Body of the newer pinned prompt, long enough to wrap onto more than one line in the composer at 375px wide');
    await expect(box).toBeFocused();
    const caret = await box.evaluate((el: HTMLTextAreaElement) => [el.selectionStart, el.value.length]);
    expect(caret[0]).toBe(caret[1]);

    await cards.nth(3).click();
    await expect(box).toHaveValue('Draft a short, friendly email. Who it is to and what it needs to say: ');
    await page.waitForTimeout(300);
    expect(sends).toBe(0);

    // Gone once the chat has a message.
    await box.pressSequentially('my landlord about the heater');
    await box.press('Enter');
    await expect(assistant(page).last()).toContainText('You said:');
    await expect(page.getByTestId('starter-prompts')).toHaveCount(0);
  });

  test('a failing prompts call leaves the defaults and shows no error (stubbed 500); temporary chats still show them', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p5-starter-err');
    await useSession(page, s);
    await page.route((url) => url.pathname === '/api/prompts', (route) => route.fulfill(json(500, { code: 'SERVER_ERROR', message: 'x' })));
    await page.goto('/chat/new');
    const cards = page.getByTestId('starter-card');
    await expect(cards).toHaveCount(4);
    await expect(cards.first()).toHaveText('Explain a concept simply');
    await expect(page.getByRole('alert')).toHaveCount(0);
    await page.getByTestId('temporary-toggle').click();
    await expect(page.getByTestId('temporary-banner')).toBeVisible();
    await expect(cards).toHaveCount(4);
    await noSidewaysScroll(page);
  });
});

// ─── §5 U12: read aloud ─────────────────────────────────────────────────────────

/** A fake `speechSynthesis` that records what it was asked to say and "speaks" each chunk in 40ms. */
async function stubSpeech(page: Page, present = true) {
  await page.addInitScript((has) => {
    const w = window as unknown as Record<string, unknown>;
    if (!has) {
      try { delete w.speechSynthesis; } catch { /* not configurable */ }
      Object.defineProperty(window, 'speechSynthesis', { configurable: true, value: undefined });
      return;
    }
    const spoken: string[] = [];
    let timers: number[] = [];
    w.__spoken = spoken;
    w.__cancels = 0;
    const fake = {
      speaking: false, pending: false, paused: false,
      speak(u: SpeechSynthesisUtterance) {
        spoken.push(u.text);
        timers.push(window.setTimeout(() => u.onend?.call(u, new Event('end') as SpeechSynthesisEvent), (w.__delay as number) ?? 40));
      },
      cancel() { w.__cancels = (w.__cancels as number) + 1; timers.forEach(clearTimeout); timers = []; },
      getVoices: () => [], pause() {}, resume() {}, addEventListener() {}, removeEventListener() {},
    };
    Object.defineProperty(window, 'speechSynthesis', { configurable: true, get: () => fake });
  }, present);
}

const LONG_REPLY = [
  '# Making bread',
  'Bread needs **four** things: flour, water, salt and yeast. Read [the full guide](https://example.com/bread) first.',
  '',
  '```python',
  'def knead(minutes):',
  '    return minutes * 60',
  '```',
  '',
  '- Mix everything in a big bowl until no dry flour is left, then cover it and let it rest for twenty minutes while you tidy up.',
  '- Knead for ten minutes. The dough should feel smooth, a little tacky, and spring back slowly when you press it with a finger.',
  '- Let it rise somewhere warm until it has doubled, which usually takes between one and two hours depending on the kitchen.',
  '',
  'Bake at 230 degrees for about thirty five minutes, until the crust is deep brown and the loaf sounds hollow underneath.',
].join('\n');

test.describe('read aloud (U12)', () => {
  test('unit: markdown becomes speakable text, in chunks under the limit', () => {
    const text = toSpeakableText(LONG_REPLY);
    expect(text).toContain('Making bread.');
    expect(text).toContain('Code block.');
    expect(text).toContain('Read the full guide first.');
    expect(text).not.toMatch(/```|def knead|https?:|\*\*|^#|\n/);
    expect(text).toContain('four things');
    expect(toSpeakableText('Use `npm ci` and see <https://x.dev> or https://y.dev/a.')).toBe('Use npm ci and see link or link.');
    expect(toSpeakableText('| a | b |\n|---|---|\n| 1 | 2 |')).toBe('a, b. 1, 2.');
    expect(toSpeakableText('Maths: $x^2 + 1$ stays.')).toBe('Maths: $x^2 + 1$ stays.');
    expect(toSpeakableText('> quoted *word* and ~~gone~~\n\n1. first\n2. second')).toBe('quoted word and gone. first. second.');
    expect(toSpeakableText('Open fence\n```js\nlet a = 1;')).toBe('Open fence. Code block.');
    expect(toSpeakableText('')).toBe('');

    const chunks = chunkForSpeech(text);
    expect(chunks.length).toBeGreaterThan(1);
    for (const c of chunks) expect(c.length).toBeLessThanOrEqual(MAX_SPEECH_CHUNK);
    expect(chunks.join(' ').replace(/\s+/g, ' ')).toBe(text);
    const run = 'word '.repeat(120).trim();
    const runChunks = chunkForSpeech(run);
    expect(runChunks.every((c) => c.length <= MAX_SPEECH_CHUNK)).toBeTruthy();
    expect(runChunks.join(' ')).toBe(run);
  });

  test('reads a reply in chunks; again, Esc, another reply and leaving the chat all stop it (stubbed speechSynthesis)', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p5-read');
    await stubSpeech(page);
    await useSession(page, s);
    const chatId = randomChatId();
    await stubChat(page, chatId, transcript(chatId, [
      { role: 'user', content: 'how do I make bread' },
      { role: 'assistant', content: LONG_REPLY },
      { role: 'user', content: 'and quickly?' },
      { role: 'assistant', content: 'Use a bread machine. It does the kneading and the rising for you.' },
    ]));
    await page.goto(`/chat/${chatId}`);
    const first  = assistant(page).first().getByTestId('read-aloud');
    const second = assistant(page).last().getByTestId('read-aloud');
    await expect(first).toHaveAccessibleName('Read aloud');

    // Slow enough to interrupt: 400ms per chunk.
    await page.evaluate(() => { (window as unknown as { __delay: number }).__delay = 400; });
    await first.click();
    await expect(first).toHaveAccessibleName('Stop reading aloud');
    await page.evaluate(() => { (window as unknown as { __delay: number }).__delay = 40; });
    // Chunk by chunk to the end, then the button resets by itself.
    await expect(first).toHaveAccessibleName('Read aloud', { timeout: 10_000 });
    const spoken = await page.evaluate(() => (window as unknown as { __spoken: string[] }).__spoken);
    expect(spoken.length).toBeGreaterThan(1);
    expect(spoken.every((c) => c.length <= 220)).toBeTruthy();
    expect(spoken.join(' ')).toContain('Code block.');
    expect(spoken.join(' ')).not.toContain('def knead');
    expect(spoken.join(' ')).not.toContain('https://');

    const cancels = () => page.evaluate(() => (window as unknown as { __cancels: number }).__cancels);
    await page.evaluate(() => { (window as unknown as { __delay: number }).__delay = 5_000; });

    // Pressing again stops it.
    await first.click();
    await expect(first).toHaveAccessibleName('Stop reading aloud');
    let before = await cancels();
    await first.click();
    await expect(first).toHaveAccessibleName('Read aloud');
    expect(await cancels()).toBeGreaterThan(before);

    // Esc stops it.
    await first.click();
    await expect(first).toHaveAccessibleName('Stop reading aloud');
    before = await cancels();
    await page.locator('body').press('Escape');
    await expect(first).toHaveAccessibleName('Read aloud');
    expect(await cancels()).toBeGreaterThan(before);

    // Another reply takes over.
    await first.click();
    await second.click();
    await expect(second).toHaveAccessibleName('Stop reading aloud');
    await expect(first).toHaveAccessibleName('Read aloud');

    // Leaving the chat stops it.
    before = await cancels();
    await page.keyboard.press('Control+Shift+O');
    await expect(page).toHaveURL(/\/chat\/new$/);
    await expect(page.getByTestId('starter-prompts')).toBeVisible();
    await expect.poll(cancels).toBeGreaterThan(before);
  });

  test('no speaker button without speechSynthesis (stubbed absent)', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p5-read-none');
    await stubSpeech(page, false);
    await useSession(page, s);
    await page.goto('/chat/new');
    await sendAndWait(page, 'no voice here', /You said: no voice here/);
    await expect(assistant(page).last().getByRole('button', { name: 'Copy reply' })).toBeAttached();
    await expect(page.getByTestId('read-aloud')).toHaveCount(0);
  });
});

// ─── §6 F014: voice typing ──────────────────────────────────────────────────────

/** A fake (webkit)SpeechRecognition the test drives through window.__emit / window.__fail. */
async function stubRecognition(page: Page, present = true) {
  await page.addInitScript((has) => {
    const w = window as unknown as Record<string, unknown>;
    try { delete w.SpeechRecognition; } catch { /* ignore */ }
    Object.defineProperty(window, 'SpeechRecognition', { configurable: true, writable: true, value: undefined });
    if (!has) {
      Object.defineProperty(window, 'webkitSpeechRecognition', { configurable: true, writable: true, value: undefined });
      return;
    }
    type Handler = ((e: unknown) => void) | null;
    class FakeRecognition {
      lang = ''; continuous = false; interimResults = false;
      onresult: Handler = null; onerror: Handler = null; onend: Handler = null; onstart: Handler = null;
      start() { w.__rec = this; w.__starts = ((w.__starts as number) ?? 0) + 1; w.__lang = this.lang; }
      stop() { w.__stops = ((w.__stops as number) ?? 0) + 1; setTimeout(() => this.onend?.(null), 10); }
      abort() { setTimeout(() => this.onend?.(null), 10); }
    }
    Object.defineProperty(window, 'webkitSpeechRecognition', { configurable: true, writable: true, value: FakeRecognition });
    w.__emit = (items: { t: string; final?: boolean }[]) => {
      const results = items.map((i) => Object.assign([{ transcript: i.t }], { isFinal: !!i.final }));
      (w.__rec as FakeRecognition).onresult?.({ resultIndex: 0, results });
    };
    w.__fail = (code: string) => {
      const rec = w.__rec as FakeRecognition;
      rec.onerror?.({ error: code });
      setTimeout(() => rec.onend?.(null), 10);
    };
  }, present);
}

const emit = (page: Page, items: { t: string; final?: boolean }[]) =>
  page.evaluate((i) => (window as unknown as { __emit: (x: unknown) => void }).__emit(i), items);
const fail = (page: Page, code: string) =>
  page.evaluate((c) => (window as unknown as { __fail: (x: string) => void }).__fail(c), code);

test.describe('voice typing (F014)', () => {
  test('interim words show greyed, final words are inserted at the cursor, never sent (stubbed SpeechRecognition)', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p5-voice');
    await stubRecognition(page);
    await useSession(page, s);
    await page.goto('/chat/new');
    let sends = 0;
    page.on('request', (r) => { if (isSend(r) || (r.method() === 'POST' && r.url().endsWith('/api/chats'))) sends++; });

    const box = composer(page);
    await box.fill('Note:');
    const mic = page.getByRole('button', { name: 'Voice typing' });
    await mic.click();
    await expect(page.getByRole('button', { name: 'Stop voice typing' })).toBeVisible();
    await expect(page.getByTestId('voice-listening')).toBeVisible();
    await expect(page.getByRole('status').filter({ hasText: 'Listening' })).toHaveCount(1);
    // First use: what happens to the audio.
    await expect(page.getByTestId('voice-note')).toHaveText(/Your browser converts speech to text; in Chrome this uses Google's speech service\./);
    await noSidewaysScroll(page);

    await emit(page, [{ t: 'buy milk and' }]);
    await expect(page.getByTestId('voice-interim')).toHaveText(' buy milk and');
    await expect(box).toHaveValue('Note: buy milk and');

    await emit(page, [{ t: 'buy milk and eggs', final: true }]);
    await expect(page.getByTestId('voice-interim')).toHaveText('');
    await expect(box).toHaveValue('Note: buy milk and eggs');

    await emit(page, [{ t: 'buy milk and eggs', final: true }, { t: 'tomorrow' }]);
    await expect(page.getByTestId('voice-interim')).toHaveText(' tomorrow');

    // Click again: stops; what the browser finalised stays, unfinalised words go.
    await page.getByRole('button', { name: 'Stop voice typing' }).click();
    await expect(page.getByTestId('voice-listening')).toHaveCount(0);
    await expect(box).toHaveValue('Note: buy milk and eggs');
    await expect(page.getByRole('status').filter({ hasText: 'Listening' })).toHaveCount(0);
    await page.waitForTimeout(300);
    expect(sends).toBe(0);

    // Insert at the cursor, between existing words; the note is shown once only.
    await page.getByTestId('voice-note').getByRole('button', { name: 'Got it' }).click();
    await box.fill('Call  today');
    await box.evaluate((el: HTMLTextAreaElement) => el.setSelectionRange(5, 5));
    await mic.click();
    await expect(page.getByTestId('voice-note')).toHaveCount(0);
    await emit(page, [{ t: 'Sam', final: true }]);
    await expect(box).toHaveValue('Call Sam today');
    // Esc in the composer stops dictation (and doesn't send).
    await box.press('Escape');
    await expect(page.getByTestId('voice-listening')).toHaveCount(0);
    expect(sends).toBe(0);
  });

  test('permission denied, no speech and network each say what to do (stubbed SpeechRecognition)', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p5-voice-err');
    await stubRecognition(page);
    await useSession(page, s);
    await page.goto('/chat/new');
    const mic = page.getByRole('button', { name: 'Voice typing' });
    const err = page.getByTestId('voice-error');

    await mic.click();
    await fail(page, 'not-allowed');
    await expect(err).toHaveAttribute('data-error', 'denied');
    await expect(err).toContainText('Microphone access is blocked. Allow it in the site settings next to the address bar');
    await expect(page.getByTestId('voice-listening')).toHaveCount(0);

    await mic.click();
    await expect(err).toHaveCount(0);
    await fail(page, 'no-speech');
    await expect(err).toHaveAttribute('data-error', 'no-speech');

    await mic.click();
    await fail(page, 'network');
    await expect(err).toHaveText(/Voice typing needs a connection\./);
    await err.getByRole('button', { name: 'Dismiss' }).click();
    await expect(err).toHaveCount(0);
    await noSidewaysScroll(page);
  });

  test('30 seconds of silence stops dictation (stubbed SpeechRecognition, fake clock)', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p5-voice-quiet');
    await stubRecognition(page);
    await page.clock.install();
    await useSession(page, s);
    await page.goto('/chat/new');
    await page.getByRole('button', { name: 'Voice typing' }).click();
    await expect(page.getByTestId('voice-listening')).toBeVisible();
    await page.clock.fastForward(20_000);
    await emit(page, [{ t: 'still here', final: true }]);
    await page.clock.fastForward(20_000);
    await expect(page.getByTestId('voice-listening')).toBeVisible();
    await page.clock.fastForward(12_000);
    await expect(page.getByTestId('voice-listening')).toHaveCount(0);
    expect(await page.evaluate(() => (window as unknown as { __stops: number }).__stops)).toBeGreaterThanOrEqual(1);
    await expect(composer(page)).toHaveValue('still here');
  });

  test('no microphone button where the browser has no speech recognition (stubbed absent)', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p5-voice-none');
    await stubRecognition(page, false);
    await useSession(page, s);
    await page.goto('/chat/new');
    await expect(composer(page)).toBeVisible();
    await expect(page.getByTestId('voice-button')).toHaveCount(0);
  });
});

// ─── §7 F025: public status page ────────────────────────────────────────────────

const STATUS_URL = (url: URL) => url.pathname === '/api/status';

test.describe('status page (F025)', () => {
  test('the real /status page, signed out: overall, five services, 90 day bars, incidents; linked from the home footer', async ({ page }) => {
    await page.goto('/');
    await page.getByRole('contentinfo').getByRole('link', { name: 'Status' }).click();
    await expect(page).toHaveURL(/\/status$/);

    await expect(page.getByRole('heading', { level: 1, name: 'PotatoChat status' })).toBeVisible();
    const overall = page.getByTestId('status-overall');
    await expect(overall).toHaveAttribute('data-status', /^(operational|degraded|outage)$/);
    const rows = page.getByTestId('status-components').locator('li');
    await expect(rows).toHaveCount(5);
    await expect(rows.locator('span').filter({ hasNotText: /Working|Degraded|Down/ }))
      .toHaveText(['Website', 'API and sign-in', 'Chat replies', 'Image generation', 'Payments']);
    const bars = page.getByTestId('uptime-bars').locator('li');
    await expect(bars).toHaveCount(90);
    // Every day has a text alternative.
    await expect(bars.last().locator('.sr-only')).toHaveText(/^\d{1,2} [A-Z][a-z]{2} \d{4}: (no data|[\d.]+% uptime)/);
    await expect(page.getByRole('heading', { name: 'Incidents, last 14 days' })).toBeVisible();
    await expect(page.getByRole('link', { name: 'Sign in' })).toBeVisible();
    await noSidewaysScroll(page);
    // Nothing internal reaches the page.
    const text = await page.locator('main').innerText();
    expect(text).not.toMatch(/\b\d{1,3}(\.\d{1,3}){3}\b|localhost|openrouter|anthropic|redis|mongo|postgres/i);
  });

  test('an outage with an open incident (stubbed status)', async ({ page }) => {
    const today = new Date();
    const days = Array.from({ length: 90 }, (_, i) => {
      const d = new Date(today.getTime() - (89 - i) * 86_400_000).toISOString().slice(0, 10);
      if (i < 30) return { date: d, uptime_pct: null, status: 'no_data' };
      if (i === 88) return { date: d, uptime_pct: 95.5, status: 'degraded' };
      if (i === 89) return { date: d, uptime_pct: 62.5, status: 'outage' };
      return { date: d, uptime_pct: 100, status: 'operational' };
    });
    await page.route(STATUS_URL, (route) => route.fulfill(json(200, {
      status: 'outage',
      updated_at: new Date().toISOString(),
      components: [
        { key: 'web', name: 'Website', status: 'operational' },
        { key: 'api', name: 'API and sign-in', status: 'operational' },
        { key: 'chat', name: 'Chat replies', status: 'outage' },
        { key: 'images', name: 'Image generation', status: 'degraded' },
        { key: 'payments', name: 'Payments', status: 'operational' },
      ],
      days,
      incidents: [
        { id: 2, title: 'Chat replies failing', status: 'investigating', components: ['chat', 'images'],
          started_at: new Date(Date.now() - 3_600_000).toISOString(), resolved_at: null,
          updates: [
            { at: new Date(Date.now() - 3_600_000).toISOString(), text: 'We are looking into failed replies.' },
            { at: new Date(Date.now() - 600_000).toISOString(), text: 'Still working on it.' },
          ] },
        { id: 1, title: 'Slow sign-in', status: 'resolved', components: [],
          started_at: new Date(Date.now() - 5 * 86_400_000).toISOString(), resolved_at: new Date(Date.now() - 5 * 86_400_000 + 1_800_000).toISOString(),
          updates: [{ at: new Date(Date.now() - 5 * 86_400_000).toISOString(), text: 'Fixed.' }] },
      ],
    })));
    await page.goto('/status');
    const overall = page.getByTestId('status-overall');
    await expect(overall).toHaveAttribute('data-status', 'outage');
    await expect(overall).toContainText('Major outage');
    await expect(page.locator('[data-component="chat"]')).toContainText('Down');
    await expect(page.locator('[data-component="images"]')).toContainText('Degraded');
    await expect(page.getByTestId('uptime-average')).toHaveText(/^\d+(\.\d+)?% uptime$/);
    const bars = page.getByTestId('uptime-bars').locator('li');
    await expect(bars.first().locator('.sr-only')).toHaveText(/: no data$/);
    await expect(bars.last().locator('.sr-only')).toHaveText(/: 62\.5% uptime, down$/);

    const incidents = page.getByTestId('incident');
    await expect(incidents).toHaveCount(2);
    await expect(incidents.first()).toContainText('Chat replies failing');
    await expect(incidents.first()).toContainText('Investigating');
    await expect(incidents.first()).toContainText('Affects Chat replies, Image generation');
    // Updates newest first.
    await expect(incidents.first().locator('ol li p')).toHaveText(['Still working on it.', 'We are looking into failed replies.']);
    await expect(incidents.last()).toContainText('Resolved');
    await noSidewaysScroll(page);
  });

  test('loading, a failing status endpoint, rate limit and offline each say so; Try again recovers (stubbed)', async ({ page, context }) => {
    let mode: 'slow' | 'fail' | 'rate' | 'real' = 'slow';
    let release!: () => void;
    const gate = new Promise<void>((r) => { release = r; });
    await page.route(STATUS_URL, async (route) => {
      if (mode === 'slow') { await gate; return route.fulfill(json(500, { code: 'SERVER_ERROR', message: 'x' })); }
      if (mode === 'fail') return route.fulfill({ status: 502, body: '<html>Bad gateway</html>' });
      if (mode === 'rate') return route.fulfill(json(429, { code: 'RATE_LIMIT_EXCEEDED', message: 'Too many', retry_after_seconds: 30 }));
      return route.continue();
    });
    await page.goto('/status');
    await expect(page.getByTestId('status-loading')).toBeVisible();
    release();
    const err = page.getByTestId('status-error');
    await expect(err).toHaveAttribute('data-error', 'failed');
    await expect(err).toContainText("We couldn't load the status");
    await noSidewaysScroll(page);

    mode = 'rate';
    await err.getByRole('button', { name: 'Try again' }).click();
    await expect(err).toHaveAttribute('data-error', 'rate');
    await expect(err).toContainText('Too many refreshes');

    mode = 'fail';
    await context.setOffline(true);
    await err.getByRole('button', { name: 'Try again' }).click();
    await expect(err).toHaveAttribute('data-error', 'offline');
    await expect(err).toContainText("You're offline");

    // Reconnecting reloads by itself (the 'online' event), no click needed.
    mode = 'real';
    await context.setOffline(false);
    await expect(page.getByTestId('status-overall')).toBeVisible();
    await expect(err).toHaveCount(0);

    // A failed refresh keeps the last good report and says so.
    await context.setOffline(true);
    await page.getByRole('button', { name: 'Refresh status now' }).click();
    await expect(page.getByTestId('status-stale')).toContainText("You're offline. Showing the status from");
    await expect(page.getByTestId('status-overall')).toBeVisible();
    await context.setOffline(false);
  });

  test('refreshes every 60 seconds while visible (real API, fake clock)', async ({ page }) => {
    await page.clock.install();
    let calls = 0;
    page.on('request', (r) => { if (STATUS_URL(new URL(r.url()))) calls++; });
    await page.goto('/status');
    await expect(page.getByTestId('status-overall')).toBeVisible();
    expect(calls).toBe(1);
    await page.clock.fastForward(30_000);
    expect(calls).toBe(1);
    await page.clock.fastForward(31_000);
    await expect.poll(() => calls).toBe(2);
  });

  test('a provider error in chat links to the status page (real fake-AI error)', async ({ page, request }) => {
    const s = await freshVerifiedSession(request, 'e2e-p5-status-link');
    await useSession(page, s);
    await page.goto('/chat/new');
    await send(page, 'please break [fake:error]');
    const notice = page.getByTestId('chat-error');
    await expect(notice).toHaveAttribute('data-code', 'PROVIDER_ERROR');
    const link = notice.getByRole('link', { name: 'Check our status page' });
    await expect(link).toHaveAttribute('href', '/status');
    await noSidewaysScroll(page);
  });
});
