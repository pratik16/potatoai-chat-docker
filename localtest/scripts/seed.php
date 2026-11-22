<?php
/**
 * Idempotent localtest seed. Run inside potatoai_app (seed.ps1 does this):
 *   docker exec potatoai_app php /localtest/scripts/seed.php
 *
 * - Framework/reference seeders, only where their tables are still empty
 *   (SubscriptionPlanSeeder and PricingSeeder are plain inserts, not upserts).
 * - Three test users, password Admin@321 hashed through Eloquent (the User model's
 *   'hashed' cast), credits reset to a known balance on every run.
 * - At least one active text model.
 */
require __DIR__.'/bootstrap.php';

use App\Models\AiModel;
use App\Models\User;
use App\Models\UserCredit;
use Illuminate\Support\Facades\DB;

localtest_guard();

// An uncaught exception in a hand-bootstrapped script is rendered by Laravel but
// still exits 0, which would let seed.ps1 report success. Fail loudly instead.
set_exception_handler(function (Throwable $e) {
    fwrite(STDERR, 'seed failed: '.get_class($e).': '.$e->getMessage().' @ '.$e->getFile().':'.$e->getLine()."\n");
    exit(1);
});

$password = 'Admin@321';

// ── Reference data (through db:seed so seeders get their $this->command) ────
$seed = function (string $class) {
    $code = Illuminate\Support\Facades\Artisan::call('db:seed', ['--class' => $class, '--force' => true]);
    if ($code !== 0) {
        throw new RuntimeException("db:seed --class={$class} exited {$code}");
    }
    echo "seeded {$class}\n";
};
if (DB::table('subscription_plans')->count() === 0) {
    $seed('Database\\Seeders\\SubscriptionPlanSeeder');
}
if (DB::table('pricing')->count() === 0) {
    $seed('Database\\Seeders\\PricingSeeder');
}
$seed('Database\\Seeders\\MongoDBIndexSeeder'); // createIndex is idempotent

// ── Models ──────────────────────────────────────────────────────────────────
$activeText = AiModel::where('type', 'text')->where('is_active', true)->count();
if ($activeText === 0) {
    $first = AiModel::where('type', 'text')->orderBy('sort_order')->first();
    if ($first) {
        $first->is_active = true;
        $first->save();
        echo "activated text model {$first->slug}\n";
        $activeText = 1;
    } else {
        fwrite(STDERR, "no text model rows exist; migrations should have seeded ai_models\n");
        exit(1);
    }
}
$default = AiModel::where('type', 'text')->where('is_active', true)->orderBy('sort_order')->first();
echo "active text models: {$activeText} (default: {$default->slug} -> {$default->router_model_id})\n";

// ── Users ───────────────────────────────────────────────────────────────────
$users = [
    ['email' => 'tester@localtest.dev',     'username' => 'tester',     'full_name' => 'Local Tester',      'verified' => true,  'credits' => 1000, 'role' => 'super_admin'],
    ['email' => 'unverified@localtest.dev', 'username' => 'unverified', 'full_name' => 'Unverified Tester', 'verified' => false, 'credits' => 50,   'role' => 'user'],
    ['email' => 'broke@localtest.dev',      'username' => 'broke',      'full_name' => 'Broke Tester',      'verified' => true,  'credits' => 0,    'role' => 'user'],
];

foreach ($users as $spec) {
    $user = User::firstOrNew(['email' => $spec['email']]);
    $user->username = $spec['username'];
    $user->full_name = $spec['full_name'];
    $user->password = $password; // 'hashed' cast bcrypts it
    $user->email_verified_at = $spec['verified'] ? ($user->email_verified_at ?? now()) : null;
    $user->save();
    // role / suspension are deliberately not fillable on the model.
    $user->forceFill([
        'role' => $spec['role'],
        'suspended_at' => null,
        'suspended_reason' => null,
        'suspended_by' => null,
    ])->save();

    $credit = UserCredit::firstOrNew(['user_id' => $user->id]);
    $credit->balance = $spec['credits'];
    $credit->lifetime_earned = max((float) ($credit->lifetime_earned ?? 0), $spec['credits']);
    $credit->lifetime_spent = $credit->lifetime_spent ?? 0;
    $credit->save();

    printf("user %-26s verified=%-3s credits=%-5d role=%s\n",
        $spec['email'], $spec['verified'] ? 'yes' : 'no', $spec['credits'], $spec['role']);
}

echo "seed complete (password for all test users: {$password})\n";
