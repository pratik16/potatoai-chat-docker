<?php
/**
 * Phase 4 helper for phase4.py: drives credit-pack checkout (contract phase4.md §6) through
 * Laravel's real HTTP kernel, inside potatoai_app, with only the Stripe gateway faked
 * (Stripe is unreachable from localtest). Routing, Sanctum, the controller and the
 * Checkout Session parameters are the real code. Prints one line: "@@" + JSON.
 *
 *   php /localtest/tests/phase4_kernel.php checkout <user_id> <pack_code> [twice]
 *       → POST /api/billing/packs/{code}/checkout with a fake, configured gateway; reports
 *         the response, the Session parameters sent and the customer calls.
 *   php /localtest/tests/phase4_kernel.php checkout-error <user_id> <pack_code>
 *       → the same with a gateway that throws (Stripe down): expects 503.
 */

require '/localtest/scripts/bootstrap.php';
localtest_guard(false, false);

use App\Models\User;
use App\Services\Billing\StripeCheckoutGateway;
use Illuminate\Http\Request;

[$_, $scenario, $userId, $packCode, $extra] = array_pad($argv, 5, null);
$user = User::find((int) $userId);
if (! $user) {
    echo '@@' . json_encode(['error' => 'no such user']) . PHP_EOL;
    exit(1);
}

final class FakeCheckoutGateway implements StripeCheckoutGateway
{
    public array $sessions = [];
    public array $customers = [];

    public function __construct(private bool $fail = false) {}

    public function isConfigured(): bool
    {
        return true;
    }

    public function customerFor(User $user): string
    {
        if (filled($user->stripe_id)) {
            $this->customers[] = ['reused', $user->stripe_id];

            return $user->stripe_id;
        }
        $id = 'cus_fake_' . $user->id;
        $user->forceFill(['stripe_id' => $id])->save();
        $this->customers[] = ['created', $id];

        return $id;
    }

    public function createCheckoutSession(array $params): array
    {
        if ($this->fail) {
            throw new RuntimeException('fake Stripe outage');
        }
        $this->sessions[] = $params;
        $id = 'cs_test_fake_' . count($this->sessions) . '_' . bin2hex(random_bytes(4));

        return ['id' => $id, 'url' => 'https://checkout.stripe.test/c/pay/' . $id];
    }
}

function dispatch_request(string $method, string $uri, string $token): array
{
    $kernel  = app(Illuminate\Contracts\Http\Kernel::class);
    $server  = [
        'HTTP_ACCEPT'          => 'application/json',
        'HTTP_AUTHORIZATION'   => 'Bearer ' . $token,
        'REMOTE_ADDR'          => '127.0.0.1',
        'HTTP_X_FORWARDED_FOR' => '198.51.100.' . random_int(1, 250),
        'CONTENT_TYPE'         => 'application/json',
    ];
    $request  = Request::create($uri, $method, [], [], [], $server, '{}');
    $response = $kernel->handle($request);
    $kernel->terminate($request, $response);
    app('auth')->forgetGuards();

    return ['status' => $response->getStatusCode(), 'body' => json_decode((string) $response->getContent(), true)];
}

if ($scenario === 'checkout' || $scenario === 'checkout-error') {
    $fake = new FakeCheckoutGateway($scenario === 'checkout-error');
    app()->instance(StripeCheckoutGateway::class, $fake);
    $token = $user->createToken('phase4-kernel')->plainTextToken;

    $out = ['responses' => []];
    $times = $extra === 'twice' ? 2 : 1;
    for ($i = 0; $i < $times; $i++) {
        $out['responses'][] = dispatch_request('POST', '/api/billing/packs/' . $packCode . '/checkout', $token);
        $user->refresh();
    }
    $out['sessions']  = $fake->sessions;
    $out['customers'] = $fake->customers;
    $out['stripe_id'] = $user->fresh()->stripe_id;

    $user->tokens()->where('name', 'phase4-kernel')->delete();
    echo '@@' . json_encode($out) . PHP_EOL;
    exit(0);
}

echo '@@' . json_encode(['error' => 'unknown scenario']) . PHP_EOL;
exit(1);
