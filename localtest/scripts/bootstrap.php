<?php
/**
 * Boots Laravel inside potatoai_app and REFUSES to continue unless the running
 * configuration is unmistakably the localtest one. Every localtest PHP script
 * requires this first, so seeding / resetting can never touch the dev database
 * or a real provider by accident.
 *
 * Never prints secret values — only check names and expected (non-secret) targets.
 */

require '/var/www/backend/vendor/autoload.php';
$app = require '/var/www/backend/bootstrap/app.php';
$app->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();

/** @return list<array{0:string,1:bool,2:string}> [name, ok, hint] */
function localtest_checks(bool $withEgress = true): array
{
    $fake = 'localtest-fake';
    $checks = [];
    $add = function (string $name, bool $ok, string $hint) use (&$checks) {
        $checks[] = [$name, $ok, $hint];
    };

    $add('APP_ENV is localtest', app()->environment('localtest'), 'container env APP_ENV=localtest + backend/.env.localtest');
    $add('Postgres DB is potatoai_localtest', config('database.connections.pgsql.database') === 'potatoai_localtest', 'DB_DATABASE');
    $add('Mongo DB is potatoai_localtest', config('database.connections.mongodb.database') === 'potatoai_localtest', 'MONGODB_DATABASE');
    $add('Redis DBs differ from dev (not 0/1)', ! in_array((string) config('database.redis.default.database'), ['0', '1'], true)
        && ! in_array((string) config('database.redis.cache.database'), ['0', '1'], true), 'REDIS_DB / REDIS_CACHE_DB');
    $add('OpenRouter base URL is fakeai', str_starts_with((string) config('services.openrouter.base_url'), 'http://fakeai:'), 'OPENROUTER_BASE_URL');
    $add('Serper base URL is fakeai', str_starts_with((string) config('services.serper.base_url'), 'http://fakeai:'), 'SERPER_BASE_URL');
    foreach (['openrouter', 'openai', 'anthropic', 'gemini', 'qwen', 'minimax', 'serper'] as $svc) {
        $add("services.{$svc}.api_key is the fake value", config("services.{$svc}.api_key") === $fake, strtoupper($svc).' *_API_KEY');
    }
    $add('Stripe secret is empty', (string) config('services.stripe.secret') === '', 'STRIPE_SECRET');
    $add('Mail goes to Mailhog', config('mail.default') === 'smtp' && config('mail.mailers.smtp.host') === 'mailhog', 'MAIL_MAILER / MAIL_HOST');
    $add('S3 endpoint is SeaweedFS', str_starts_with((string) config('filesystems.disks.s3.endpoint'), 'http://seaweedfs:'), 'AWS_ENDPOINT');
    $add('CloudFront domain is empty', (string) config('services.storage.cloudfront_domain') === '', 'CLOUDFRONT_DOMAIN');

    if ($withEgress) {
        // Internal network: external DNS must fail, and so must a raw TCP connect.
        $resolved = gethostbyname('openrouter.ai');
        $dnsBlocked = $resolved === 'openrouter.ai';
        $sock = @fsockopen('1.1.1.1', 443, $errno, $errstr, 3);
        $tcpBlocked = $sock === false;
        if ($sock) {
            fclose($sock);
        }
        $add('No internet egress (DNS openrouter.ai fails)', $dnsBlocked, 'potatoai_network must be internal: true');
        $add('No internet egress (TCP 1.1.1.1:443 fails)', $tcpBlocked, 'potatoai_network must be internal: true');
    }

    return $checks;
}

function localtest_guard(bool $verbose = false, bool $withEgress = true): void
{
    $failed = 0;
    foreach (localtest_checks($withEgress) as [$name, $ok, $hint]) {
        if (! $ok) {
            $failed++;
            fwrite(STDERR, "  FAIL  {$name}  (check {$hint})\n");
        } elseif ($verbose) {
            echo "  ok    {$name}\n";
        }
    }
    if ($failed > 0) {
        fwrite(STDERR, "localtest guard: {$failed} check(s) failed. Refusing to continue.\n");
        exit(1);
    }
}
