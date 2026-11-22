import { test, expect } from '@playwright/test';
import { savedSession, useSession, send } from './helpers';

/** Fails the test if the page scrolls sideways (the notice must fit a phone). */
async function expectNoHorizontalScroll(page: import('@playwright/test').Page) {
  const { scrollWidth, innerWidth } = await page.evaluate(() => ({
    scrollWidth: document.documentElement.scrollWidth,
    innerWidth:  window.innerWidth,
  }));
  expect(scrollWidth).toBeLessThanOrEqual(innerWidth);
}

test.describe('U03: chat errors offer the fix', () => {
  test('broke@ gets INSUFFICIENT_CREDITS with a link to /usage (real API)', async ({ page }) => {
    await useSession(page, savedSession('broke@localtest.dev'));
    await page.goto('/chat/new');

    await send(page, 'hello');
    const notice = page.getByTestId('chat-error');
    await expect(notice).toHaveAttribute('data-code', 'INSUFFICIENT_CREDITS');
    await expect(notice).toContainText("You're out of credits.");
    // Out of credits: typing doesn't re-enable Send.
    await page.locator('textarea').fill('another try');
    await expect(page.getByRole('button', { name: 'Send message' })).toBeDisabled();

    const link = notice.getByRole('link', { name: 'View credits' });
    await expect(link).toHaveAttribute('href', '/usage');
    await link.click();
    await expect(page).toHaveURL(/\/usage$/);
  });

  test('INSUFFICIENT_CREDITS notice fits a phone screen (real API)', async ({ page }) => {
    await page.setViewportSize({ width: 375, height: 740 });
    await useSession(page, savedSession('broke@localtest.dev'));
    await page.goto('/chat/new');

    await send(page, 'hello from a phone');
    const notice = page.getByTestId('chat-error');
    await expect(notice).toHaveAttribute('data-code', 'INSUFFICIENT_CREDITS');
    const box = await notice.boundingBox();
    expect(box).not.toBeNull();
    expect(box!.x).toBeGreaterThanOrEqual(0);
    expect(box!.x + box!.width).toBeLessThanOrEqual(375);
    await expect(notice.getByRole('link', { name: 'View credits' })).toBeInViewport();
    await expectNoHorizontalScroll(page);
  });

  // The two below stub the send response: a real CONTEXT_TOO_LONG needs a transcript
  // larger than the model window, and a real 429 needs 100 sends in an hour. The codes
  // and fields match backend/app/Http/Controllers/Api/MessageController.php and
  // backend/app/Http/Middleware/MessageRateLimitMiddleware.php.
  test('CONTEXT_TOO_LONG (422) offers "Start a new chat" (stubbed response)', async ({ page }) => {
    await useSession(page, savedSession('tester@localtest.dev'));
    await page.route('**/api/chats/*/messages', (route) => route.fulfill({
      status: 422,
      contentType: 'application/json',
      body: JSON.stringify({ code: 'CONTEXT_TOO_LONG', message: 'This conversation is too long for the selected model.' }),
    }));
    await page.goto('/chat/new');

    await send(page, 'a very long chat');
    await expect(page).toHaveURL(/\/chat\/[0-9a-f]{24}$/);
    const notice = page.getByTestId('chat-error');
    await expect(notice).toHaveAttribute('data-code', 'CONTEXT_TOO_LONG');
    await notice.getByRole('button', { name: 'Start a new chat' }).click();
    await expect(page).toHaveURL(/\/chat\/new$/);
    await expect(page.getByTestId('chat-error')).toHaveCount(0);
  });

  test('RATE_LIMIT_EXCEEDED (429) shows when it resets, at phone width (stubbed response)', async ({ page }) => {
    await page.setViewportSize({ width: 375, height: 740 });
    await useSession(page, savedSession('tester@localtest.dev'));
    await page.route('**/api/chats/*/messages', (route) => route.fulfill({
      status: 429,
      contentType: 'application/json',
      body: JSON.stringify({ code: 'RATE_LIMIT_EXCEEDED', message: "You've reached your hourly limit.", retry_after_seconds: 754 }),
    }));
    await page.goto('/chat/new');

    await send(page, 'one more');
    const notice = page.getByTestId('chat-error');
    await expect(notice).toHaveAttribute('data-code', 'RATE_LIMIT_EXCEEDED');
    await expect(notice).toContainText(/It resets at .+ \(in 13 min\)\./);
    await expectNoHorizontalScroll(page);
  });
});
