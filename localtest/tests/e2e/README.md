# Web e2e (Playwright), localtest only

Runs the production web bundle against the **localtest** stack. Never production.

```powershell
cd docker\localtest\tests\e2e
npm ci                      # first time
npx playwright install chromium
npx playwright test         # builds web/ (npm run build:ci), serves it with vite preview, runs the specs
npx playwright show-report  # after a failure: trace + screenshot
```

`E2E_SKIP_BUILD=1` serves the existing `web/dist` without rebuilding.

## What starts

Playwright runs `npm run build:ci` in `web/` (tsc + vite build; unlike `npm run build`
it does not run `sync-agent-docs.mjs`), then
`vite preview --mode localtest --host 127.0.0.1 --port 4173` with
`VITE_API_PROXY_TARGET=http://localhost:8000`. It never reuses a server already on the port.

## The guard (T16)

Two layers, both fail closed, and the run exits 1:

1. **At config load, with no network** (`runStaticGuard` in `guard.ts`): refuses if `BASE_URL`, `API_URL`,
   `FAKEAI_URL`, `MAILHOG_URL`, `VITE_API_PROXY_TARGET` or the target in `web/.env.localtest`
   contains `potatoaihub.com` or isn't localhost/127.0.0.1, or if a real provider or payment key
   (`OPENROUTER_API_KEY`, `ANTHROPIC_API_KEY`, `STRIPE_SECRET`, …) is set in the shell. Nothing is
   built, served or requested.
2. **globalSetup**: the API and fake AI answer on loopback, and `/api/auth/config` through the
   preview proxy is byte-identical to the direct local API.

Proof: `$env:BASE_URL='https://www.potatoaihub.com'; npx playwright test` prints
`E2E GUARD REFUSED TO RUN (no request was sent)` and exits 1.

## Things to know

- globalSetup logs `tester@` and `broke@` in **once** and saves the sessions to `.auth/` (gitignored).
  The auth throttle allows 5 logins per email + IP per minute, successful or not.
- Each run registers 2 throwaway `e2e-*@localtest.dev` accounts. Register is capped at 20 per IP
  per hour, so about 10 runs an hour is the ceiling before the register specs get a 429.
- The fake AI call log is shared with everyone using the stack; specs filter it by time and never reset it.
- `errors.spec.ts` stubs the send response for CONTEXT_TOO_LONG and a 429 with `retry_after_seconds`
  (both are impractical to trigger for real). Everything else hits the real local API.
