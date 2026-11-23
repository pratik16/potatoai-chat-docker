import { test, expect } from '@playwright/test';
import { PASSWORD, savedSession, useSession, send, fakeChatCallsSince } from './helpers';

test.describe('chat', () => {
  test('login through the UI, send "hello", get a streamed reply', async ({ page, request }) => {
    const t0 = Date.now();
    await page.goto('/login');
    await page.getByLabel('Email address').fill('tester@localtest.dev');
    await page.locator('#password').fill(PASSWORD);
    await page.getByRole('button', { name: /sign in/i }).click();
    await expect(page).toHaveURL(/\/chat\/new$/);

    await send(page, 'hello');
    await expect(page).toHaveURL(/\/chat\/[0-9a-f]{24}$/);
    await expect(page.getByText(/Fake reply from fakeai .*You said: hello/)).toBeVisible();
    await expect(page.getByTestId('chat-error')).toHaveCount(0);

    const calls = await fakeChatCallsSince(request, t0);
    expect(calls.some((c) => c.stream && c.status === 200)).toBeTruthy();
  });

  test('[fake:error] shows the error with a "Try again" action (U03)', async ({ page, request }) => {
    const t0 = Date.now();
    await useSession(page, savedSession('tester@localtest.dev'));
    await page.goto('/chat/new');

    await send(page, 'break please [fake:error]');
    const notice = page.getByTestId('chat-error');
    // useChat retries a PROVIDER_ERROR once, silently, 2s later; the notice comes after.
    await expect(notice).toHaveAttribute('data-code', 'PROVIDER_ERROR');
    await expect(notice).toContainText('AI provider error');
    const retry = notice.getByRole('button', { name: 'Try again' });
    await expect(retry).toBeVisible();
    expect((await fakeChatCallsSince(request, t0, 'error')).length).toBe(2);

    // "Try again" resumes the same turn (same client_message_id): no second user bubble.
    // (The same text is also the sidebar entry and the top-bar title; count transcript bubbles only.)
    const userBubbles = page.locator('[data-message-role="user"]', { hasText: 'break please [fake:error]' });
    await expect(userBubbles).toHaveCount(1);
    await retry.click();
    await expect(notice).toHaveAttribute('data-code', 'PROVIDER_ERROR');
    await expect.poll(async () => (await fakeChatCallsSince(request, t0, 'error')).length).toBeGreaterThanOrEqual(3);
    await expect(userBubbles).toHaveCount(1);

    await notice.getByRole('button', { name: 'Dismiss error' }).click();
    await expect(notice).toHaveCount(0);
  });

  test('[fake:429] mid-stream rate limit is shown without inventing a reset time (U03)', async ({ page }) => {
    await useSession(page, savedSession('tester@localtest.dev'));
    await page.goto('/chat/new');

    await send(page, 'too fast [fake:429]');
    const notice = page.getByTestId('chat-error');
    await expect(notice).toHaveAttribute('data-code', 'RATE_LIMIT_EXCEEDED');
    await expect(notice).toContainText('Wait a moment, then try again.');
  });

  test('[fake:slow] streams, and Stop ends it', async ({ page, request }) => {
    const t0 = Date.now();
    await useSession(page, savedSession('tester@localtest.dev'));
    await page.goto('/chat/new');

    await send(page, 'count slowly [fake:slow]');
    const stop = page.getByRole('button', { name: 'Stop generating' });
    await expect(stop).toBeVisible();
    // 1 token per second: wait until a couple have arrived on screen.
    await expect(page.getByText(/tick\s*\d+.*tick\s*\d+/s).first()).toBeVisible({ timeout: 15_000 });
    // Read the shared fake-AI log now, while the call is live: other users of the stack
    // may POST /__reset to it at any time.
    expect((await fakeChatCallsSince(request, t0, 'slow')).length).toBe(1);

    // Stop asks the server to stop (POST /chats/{id}/stop, replica phase 2) and the stream
    // ends with its own `done`, after which the transcript is refetched.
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
    // The partial reply stays on screen after Stop.
    await expect(page.locator('[data-message-role="assistant"]', { hasText: /tick\s*\d+/ })).toBeVisible();

    // Nothing more streams in after Stop (let the post-stop transcript refetch settle first).
    await settled;
    // The first reply (stopped included) gets an automatic title a few seconds later
    // (replica F030): let it land, so only the transcript is compared below.
    await expect(page.getByRole('heading', { level: 1 })).toHaveText(/^Fake Title count slowly/, { timeout: 20_000 });
    await page.waitForLoadState('networkidle');
    const before = await page.locator('main').innerText();
    await page.waitForTimeout(3_000);
    expect(await page.locator('main').innerText()).toBe(before);
    await expect(page.getByTestId('chat-error')).toHaveCount(0);

    // The composer works again straight away.
    await send(page, 'hello again');
    await expect(page.getByText(/You said: hello again/)).toBeVisible();
  });
});
