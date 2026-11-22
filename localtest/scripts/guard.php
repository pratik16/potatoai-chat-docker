<?php
/**
 * docker exec potatoai_app php /localtest/scripts/guard.php
 * Exit 0 only when every localtest safety check passes.
 */
require __DIR__.'/bootstrap.php';

echo "localtest guard:\n";
localtest_guard(verbose: true);
echo "localtest guard: all checks passed\n";
