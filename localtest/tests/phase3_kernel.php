<?php
/**
 * Phase 3 helper for phase3.py: drives sign-in paths whose real provider is unreachable
 * from localtest (Google token check, GitHub code exchange) through Laravel's real HTTP
 * kernel, inside potatoai_app, with only the provider call faked. Everything else
 * (routing, middleware, controllers, SignInService, the Redis challenge store) is the
 * real code. Prints one line: "@@" + JSON.
 *
 *   php /localtest/tests/phase3_kernel.php signin <user_id>
 *       → every token-minting path for that user: social google, legacy google, social
 *         github, github mobile callback, POST verify, GET verify.
 *   php /localtest/tests/phase3_kernel.php stripe-delete <user_id>
 *       → runs DeleteUserAccount for the user with a fake Stripe closer and reports
 *         what it was asked to do.
 */

require '/localtest/scripts/bootstrap.php';
localtest_guard(false, false);

use App\Models\User;
use App\Services\Auth\GithubOAuthService;
use App\Services\Auth\GoogleOAuthService;
use Illuminate\Http\Request;
use Illuminate\Support\Str;

[$_, $scenario, $userId] = array_pad($argv, 3, null);
$user = User::find((int) $userId);
if (! $user) {
    echo '@@' . json_encode(['error' => 'no such user']) . PHP_EOL;
    exit(1);
}

$googleSub = 'p3-google-' . $user->id;

final class FakeGoogle extends GoogleOAuthService
{
    public function __construct(private array $payload) {}

    public function verifyIdToken(string $idToken): ?array
    {
        return $idToken === 'good' ? $this->payload : null;
    }
}

final class FakeGithub extends GithubOAuthService
{
    public function __construct(private array $ghUser) {}

    public function exchangeCode(string $code, ?string $redirectUri = null): ?array
    {
        return $code === 'good' ? ['access_token' => 'fake-gh-token'] : null;
    }

    public function getUser(string $accessToken): ?array
    {
        return $this->ghUser;
    }
}

function dispatch_request(string $method, string $uri, array $body = []): array
{
    $kernel  = app(Illuminate\Contracts\Http\Kernel::class);
    $server  = ['HTTP_ACCEPT' => 'application/json', 'REMOTE_ADDR' => '127.0.0.1', 'HTTP_X_FORWARDED_FOR' => '198.51.100.' . random_int(1, 250)];
    $content = null;
    if ($method !== 'GET') {
        $server['CONTENT_TYPE'] = 'application/json';
        $content = json_encode($body);
    }
    $request  = Request::create($uri, $method, $method === 'GET' ? $body : [], [], [], $server, $content);
    $response = $kernel->handle($request);
    $kernel->terminate($request, $response);
    app('auth')->forgetGuards();

    $raw = $response->getContent();

    return [
        'status'   => $response->getStatusCode(),
        'location' => $response->headers->get('Location'),
        'body'     => json_decode((string) $raw, true),
    ];
}

if ($scenario === 'signin') {
    // Link the Google subject so upsertUser() finds this user instead of refusing the email.
    $user->forceFill(['google_sub' => $googleSub])->save();

    app()->instance(GoogleOAuthService::class, new FakeGoogle([
        'sub' => $googleSub, 'email' => strtolower($user->email), 'name' => 'P3 Google', 'picture' => null,
    ]));
    app()->instance(GithubOAuthService::class, new FakeGithub([
        'id' => 900000000 + $user->id, 'login' => 'p3gh' . $user->id, 'name' => 'P3 GitHub',
        'email' => $user->email, 'avatar_url' => null,
    ]));

    $out = [];
    $out['social_google'] = dispatch_request('POST', '/api/auth/social/google', ['id_token' => 'good']);
    $out['google_legacy'] = dispatch_request('POST', '/api/auth/google', ['id_token' => 'good']);
    $out['social_github'] = dispatch_request('POST', '/api/auth/social/github', ['code' => 'good', 'state' => 's1']);
    $out['github_mobile'] = dispatch_request('GET', '/api/auth/social/github/mobile-callback', ['code' => 'good', 'state' => 's2']);

    foreach (['verify_post' => 'POST', 'verify_get' => 'GET'] as $name => $method) {
        $key = Str::random(64);
        $user->forceFill(['email_verification_key' => $key, 'email_verification_expires_at' => now()->addHour()])->save();
        $out[$name] = $method === 'POST'
            ? dispatch_request('POST', '/api/auth/users/verify', ['key' => $key])
            : dispatch_request('GET', '/api/auth/verify', ['key' => $key]);
    }

    echo '@@' . json_encode($out) . PHP_EOL;
    exit(0);
}

if ($scenario === 'stripe-delete') {
    $fake = new class implements App\Services\Billing\StripeAccountCloser {
        public array $calls = [];

        public function cancelSubscriptions(User $user): void
        {
            $this->calls[] = ['cancel', $user->stripe_customer_id, $user->stripe_subscription_id];
        }

        public function deleteCustomer(string $customerId): void
        {
            $this->calls[] = ['delete_customer', $customerId];
        }
    };
    app()->instance(App\Services\Billing\StripeAccountCloser::class, $fake);

    App\Jobs\DeleteUserAccount::dispatchSync((int) $user->id);

    echo '@@' . json_encode(['calls' => $fake->calls, 'user_left' => User::whereKey($user->id)->exists()]) . PHP_EOL;
    exit(0);
}

echo '@@' . json_encode(['error' => 'unknown scenario']) . PHP_EOL;
exit(1);
