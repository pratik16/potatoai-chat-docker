import { test, expect } from '@playwright/test';
import { PASSWORD, useSession, send, uniqueEmail, registerViaApi, useOwnClientIp } from './helpers';

/**
 * A11: replica/contracts/phase0b-auth.md. All real API, no stubs: these specs are
 * only meaningful against the backend's actual gate.
 */
test.describe('A11: email verification gate', () => {
  test('unverified@ login goes to the verify screen showing the address (§2)', async ({ page }) => {
    await page.goto('/login');
    await page.getByLabel('Email address').fill('unverified@localtest.dev');
    await page.locator('#password').fill(PASSWORD);
    await page.getByRole('button', { name: /sign in/i }).click();

    await expect(page).toHaveURL(/\/verify-email\?email=unverified%40localtest\.dev$/);
    await expect(page.getByRole('heading', { name: 'Verify your email' })).toBeVisible();
    await expect(page.getByTestId('verify-email-address')).toContainText('unverified@localtest.dev');
    await expect(page.getByRole('button', { name: 'Resend email' })).toBeVisible();
    await expect(page.getByRole('link', { name: 'Back to sign in' })).toBeVisible();
  });

  test('register with requires_verification lands on the verify screen, not the chat (§1)', async ({ page }) => {
    const email = uniqueEmail('e2e-register');
    await useOwnClientIp(page);
    await page.goto('/register');
    await page.getByLabel('Full name').fill('E2E Register');
    await page.getByLabel('Email address').fill(email);
    await page.getByLabel('Password', { exact: true }).fill('E2e-pass-123');
    await page.getByLabel('Confirm password').fill('E2e-pass-123');
    await page.getByRole('button', { name: /create account/i }).click();

    await expect(page).toHaveURL(/\/verify-email/);
    await expect(page.getByTestId('verify-email-address')).toContainText(email);

    // Resend right after register hits the backend's per-account cooldown (the link was
    // sent seconds ago). Either way the screen must answer the click, not go silent.
    await page.getByRole('button', { name: 'Resend email' }).click();
    await expect(
      page.getByText(`We sent a new link to ${email}.`).or(page.getByRole('alert').filter({ hasText: /\S/ })).first(),
    ).toBeVisible();
    // Signed in (register keeps the session, contract §7): the way back is the chat, not a second login.
    await expect(page.getByRole('button', { name: /continue to chat/i })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  });

  test('a paid call from an unverified session routes to the verify screen mid-flow (§3)', async ({ page, request }) => {
    const email = uniqueEmail('e2e-paid');
    const session = await registerViaApi(request, email);
    expect(session.requires_verification).toBe(true);

    await useSession(page, { token: session.token, user: session.user });
    await page.goto('/chat/new');
    await send(page, 'hello');

    await expect(page).toHaveURL(/\/verify-email/);
    await expect(page.getByTestId('verify-email-address')).toContainText(email);
    await expect(page.getByTestId('chat-error')).toHaveCount(0);
  });

  test('a burst of logins gets TOO_MANY_ATTEMPTS with a countdown and a disabled submit (§4)', async ({ page }) => {
    // Throwaway address: the throttle keys on email + IP, so seeded accounts stay usable.
    const email = uniqueEmail('e2e-throttle');
    await useOwnClientIp(page);
    await page.goto('/login');
    await page.getByLabel('Email address').fill(email);
    await page.locator('#password').fill('wrong-password');
    const submit = page.getByRole('button', { name: /sign in/i });

    // Policy: 5 per email+IP per minute. The 6th is refused.
    for (let i = 0; i < 6; i++) {
      await Promise.all([
        page.waitForResponse((r) => r.url().endsWith('/api/auth/login')),
        submit.click(),
      ]);
    }

    const notice = page.getByTestId('auth-throttle-notice');
    await expect(notice).toContainText(/Too many attempts, try again in \d+ seconds?\./);
    await expect(submit).toBeDisabled();
  });
});
