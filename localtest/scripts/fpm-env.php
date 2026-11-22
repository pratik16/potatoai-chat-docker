<?php
/**
 * Executed THROUGH PHP-FPM (not the CLI) by fcgi_probe.py, to prove that an FPM
 * worker - i.e. a real web request - sees APP_ENV=localtest and therefore loads
 * backend/.env.localtest. Prints only non-secret facts.
 */
require '/var/www/backend/vendor/autoload.php';
$app = require '/var/www/backend/bootstrap/app.php';
$app->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();

header('Content-Type: application/json');
echo json_encode([
    'sapi'          => PHP_SAPI,
    'getenv_APP_ENV' => getenv('APP_ENV'),
    'config_app_env' => config('app.env'),
    'db'            => config('database.connections.pgsql.database'),
    'openrouter_base_url_is_fakeai' => str_starts_with((string) config('services.openrouter.base_url'), 'http://fakeai:'),
]);
