<?php
/**
 * Phase 5 helper for phase5.py: renders Filament panel pages through Laravel's real HTTP
 * kernel inside potatoai_app, signed in as an admin on the session `web` guard (the same
 * guard the panel's login uses). Prints one line: "@@" + JSON.
 *
 *   php /localtest/tests/phase5_kernel.php admin-pages <admin_user_id>
 *       → GET /admin, /admin/manage-auto-routing, /admin/status-incidents,
 *         /admin/status-incidents/create; reports status codes and the page text.
 */

require '/localtest/scripts/bootstrap.php';
localtest_guard(false, false);

use App\Models\User;
use Illuminate\Http\Request;

[$_, $scenario, $userId] = array_pad($argv, 3, null);
$user = User::find((int) $userId);
if (! $user) {
    echo '@@' . json_encode(['error' => 'no such user']) . PHP_EOL;
    exit(1);
}

function render_page(User $user, string $uri): array
{
    $kernel = app(Illuminate\Contracts\Http\Kernel::class);
    auth()->guard('web')->setUser($user);
    $request  = Request::create($uri, 'GET', [], [], [], ['REMOTE_ADDR' => '127.0.0.1', 'HTTP_ACCEPT' => 'text/html']);
    $response = $kernel->handle($request);
    $kernel->terminate($request, $response);
    $html = (string) $response->getContent();
    // Text only, entities decoded, whitespace collapsed: what an admin reads.
    $text = preg_replace('/\s+/', ' ', html_entity_decode(strip_tags(preg_replace('#<(script|style)\b.*?</\1>#is', ' ', $html))));

    return ['status' => $response->getStatusCode(), 'text' => trim((string) $text)];
}

if ($scenario === 'admin-pages') {
    $out = [];
    foreach (['/admin', '/admin/manage-auto-routing', '/admin/status-incidents', '/admin/status-incidents/create'] as $uri) {
        $out[$uri] = render_page($user, $uri);
    }
    echo '@@' . json_encode($out) . PHP_EOL;
    exit(0);
}

// Dashboard widgets load lazily (a second Livewire request), so the A19 stat is rendered by
// mounting the widget component directly: the exact text the dashboard shows.
if ($scenario === 'auto-pricing-widget') {
    auth()->guard('web')->setUser($user);
    $html = Livewire\Livewire::mount(App\Filament\Widgets\AutoPricingOverview::class);
    echo '@@' . json_encode([
        'text' => trim(preg_replace('/\s+/', ' ', html_entity_decode(strip_tags((string) $html)))),
        'line' => App\Filament\Pages\ManageAutoRouting::autoPricingLine(),
    ]) . PHP_EOL;
    exit(0);
}

echo '@@' . json_encode(['error' => 'unknown scenario']) . PHP_EOL;
exit(1);
