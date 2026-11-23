"""Phase 0b checks (replica plan A20, A11, A12/F015, A22) against the LOCALTEST stack only.

Run after `localtest/up.ps1`:  python -I phase0b.py
Stdlib only. Refuses to run against anything but localhost.

Requests from the host reach backend nginx with REMOTE_ADDR = a Docker gateway address,
which the app now trusts as a proxy, so an X-Forwarded-For header sent here plays the role
Caddy plays in production (the real client address). That is how the per-IP checks below
simulate different clients. Addresses come from the documentation ranges (RFC 5737).
"""
import base64
import concurrent.futures
import json
import random
import re
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib

API = "http://localhost:8000/api"
FAKE = "http://127.0.0.1:8090"
MAILHOG = "http://localhost:8025"
for _u in (API, FAKE, MAILHOG):
    _host = urllib.parse.urlparse(_u).hostname
    if _host not in ("localhost", "127.0.0.1"):
        sys.exit(f"phase0b.py only runs against the local stack, refusing {_u}")

PASSWORD = "Admin@321"
results = []


def check(name, ok, detail=""):
    results.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + (f"  -- {detail}" if detail else ""), flush=True)


def rand_ip(prefix="203.0.113"):
    """A fresh documentation-range address, so reruns never share a throttle bucket."""
    return f"{prefix}.{random.randint(1, 254)}"


def call(method, path, token=None, body=None, ip=None, headers=None, base=API, timeout=60):
    url = path if path.startswith("http") else base + path
    data = None
    h = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    elif method not in ("GET", "DELETE"):
        data = b"{}"
        h["Content-Type"] = "application/json"
    if token:
        h["Authorization"] = "Bearer " + token
    if ip:
        h["X-Forwarded-For"] = ip
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    for attempt in range(3):  # a container may be restarting under us (backup work)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode(errors="replace")
                status = r.status
            break
        except urllib.error.HTTPError as e:
            raw, status = e.read().decode(errors="replace"), e.code
            if status in (502, 503, 504) and attempt < 2:
                time.sleep(3)
                continue
            break
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            if attempt == 2:
                raise
            time.sleep(3)
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, raw


def code_of(body):
    return body.get("code") if isinstance(body, dict) else None


def token_of(body):
    if not isinstance(body, dict):
        return None
    return body.get("token") or body.get("access_token")


def login(email, ip=None):
    s, b = call("POST", "/auth/login", body={"email": email, "password": PASSWORD}, ip=ip or rand_ip())
    return s, b, token_of(b)


def current_session_ip(token):
    s, b = call("GET", "/user/sessions", token)
    rows = b if isinstance(b, list) else (b.get("sessions") or b.get("data") or []) if isinstance(b, dict) else []
    for row in rows:
        if row.get("is_current"):
            return row.get("ip_address")
    return None


def section(title):
    print(f"\n== {title}", flush=True)


# ---------------------------------------------------------------------------
section("A20 real client IP")

# Login records $request->ip() on the session row; GET /user/sessions reads it back.
# That is the observable, no debug route needed.
ip_a, ip_b = rand_ip("203.0.113"), rand_ip("198.51.100")
_, _, tok_a = login("tester@localtest.dev", ip=ip_a)
_, _, tok_b = login("tester@localtest.dev", ip=ip_b)
seen_a, seen_b = current_session_ip(tok_a), current_session_ip(tok_b)
check("A20 ip() is the X-Forwarded-For client, not the Docker hop", seen_a == ip_a, f"sent {ip_a}, app saw {seen_a}")
check("A20 two clients are told apart", seen_b == ip_b and seen_a != seen_b, f"sent {ip_b}, app saw {seen_b}")

# Prod shape: Caddy's client address followed by internal hops appended by nginx.
client = rand_ip("203.0.113")
_, _, tok = login("tester@localtest.dev", ip=f"{client}, 172.18.0.7")
seen = current_session_ip(tok)
check("A20 trusted internal hops are skipped (client, 172.18.0.7)", seen == client, f"app saw {seen}")

# A client that forges a leftmost hop does not get it believed: the rightmost
# untrusted address wins (in prod Caddy overwrites the header anyway).
real = rand_ip("198.51.100")
_, _, tok = login("tester@localtest.dev", ip=f"1.2.3.4, {real}")
seen = current_session_ip(tok)
check("A20 forged leftmost hop ignored (1.2.3.4, real)", seen == real, f"app saw {seen}")


# ---------------------------------------------------------------------------
# Helpers for A11 / A12 / A22. Fresh users per run (registered from a random IP, then
# verified and funded in the DB), so balance assertions never race other people using
# tester@ on the shared stack.

def php(code):
    """Run PHP inside the app container (tinker) and return the JSON it echoes after '@@'."""
    out = subprocess.run(["docker", "exec", "potatoai_app", "php", "artisan", "tinker", "--execute", code],
                         capture_output=True, text=True, timeout=180)
    for line in reversed(out.stdout.splitlines()):
        if line.startswith("@@"):
            return json.loads(line[2:])
    raise RuntimeError(f"tinker returned no result: {out.stdout[-500:]} {out.stderr[-500:]}")


def raw(method, path, token=None, data=None, headers=None, ip=None, timeout=90):
    """Like call(), but also returns the response headers and does not parse the body."""
    h = {"Accept": "application/json"}
    if token:
        h["Authorization"] = "Bearer " + token
    if ip:
        h["X-Forwarded-For"] = ip
    h.update(headers or {})
    req = urllib.request.Request(API + path, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read().decode(errors="replace")


def as_json(text):
    try:
        return json.loads(text)
    except ValueError:
        return None


def sse_events(text):
    out = []
    for line in text.splitlines():
        if line.startswith("data: ") and line[6:].strip() != "[DONE]":
            try:
                out.append(json.loads(line[6:]))
            except ValueError:
                pass
    return out


def png():
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    rows = (b"\x00" + b"\x20\x80\xf0" * 16) * 16
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 16, 16, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def send_message(token, chat_id, content, with_image=False, ip=None):
    """POST /chats/{id}/messages exactly as the clients do (multipart, Accept: SSE)."""
    boundary = "----p0b" + uuid.uuid4().hex
    parts = [f"--{boundary}\r\nContent-Disposition: form-data; name=\"content\"\r\n\r\n{content}\r\n".encode()]
    if with_image:
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"files[]\"; filename=\"pic.png\"\r\n"
                     "Content-Type: image/png\r\n\r\n".encode() + png() + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    return raw("POST", f"/chats/{chat_id}/messages", token, b"".join(parts),
               {"Accept": "text/event-stream", "Content-Type": f"multipart/form-data; boundary={boundary}"}, ip=ip)


def new_chat(token):
    s, b = call("POST", "/chats", token, body={"title": "phase0b"})
    return (b.get("id") or b.get("_id")) if isinstance(b, dict) else None


def register(ip=None):
    email = f"p0b-{uuid.uuid4().hex[:10]}@localtest.dev"
    s, b = call("POST", "/auth/users/register", ip=ip or rand_ip(),
                body={"email": email, "password": PASSWORD, "password_confirmation": PASSWORD, "name": "Phase 0b"})
    uid = (b.get("user") or {}).get("id") if isinstance(b, dict) else None
    return s, b, email, token_of(b), uid


def fresh_user(balance, verified=True):
    """Registered through the API, then verified and funded directly (returns token, user id)."""
    s, b, email, token, uid = register()
    if s != 201 or not uid:
        raise RuntimeError(f"register failed: {s} {str(b)[:200]}")
    php(f"$u=App\\Models\\User::find({uid});"
        + ("$u->email_verified_at=now();$u->save();" if verified else "")
        + f"App\\Models\\UserCredit::updateOrCreate(['user_id'=>{uid}],['balance'=>{balance}]);echo '@@1';")
    return token, uid


def balance_of(token):
    s, b = call("GET", "/auth/credits", token)
    return float(b["credits"]) if isinstance(b, dict) and "credits" in b else None


def ledger(uid):
    return php(f"echo '@@'.json_encode(App\\Models\\CreditLedger::where('user_id',{uid})->orderBy('id')"
               f"->get(['type','reason','amount_decimal','metadata'])->toArray());")


def for_asset(rows, asset_id):
    return [r for r in rows if isinstance(r.get("metadata"), dict) and r["metadata"].get("asset_id") == asset_id]


def wait_asset(token, asset_id, timeout=90):
    deadline = time.time() + timeout
    while time.time() < deadline:
        s, b = call("GET", f"/images/{asset_id}/status", token)
        if isinstance(b, dict) and b.get("status") in ("done", "failed"):
            return b
        time.sleep(1.5)
    return {"status": "timeout"}


def json_ct(headers):
    return headers.get("content-type", "").startswith("application/json")


# ---------------------------------------------------------------------------
section("A11 free-account farming")

s, b, email, unv_token, unv_uid = register()
check("A11 register -> 201 with requires_verification: true",
      s == 201 and isinstance(b, dict) and b.get("requires_verification") is True and bool(unv_token),
      f"status={s} keys={sorted(b)[:8] if isinstance(b, dict) else b}")
check("A11 register body keeps token / access_token / user",
      isinstance(b, dict) and {"token", "access_token", "user"} <= set(b))

# Resend straight after register hits the per-account email cooldown (5 min since the
# register mail). Contract §4: same 429 shape as the auth throttle, real seconds left.
s, h, text = raw("POST", "/auth/users/resend-verification", data=json.dumps({"email": email}).encode(),
                 headers={"Content-Type": "application/json"}, ip=rand_ip())
body = as_json(text) or {}
retry = body.get("retry_after_seconds")
check("A11 resend right after register -> 429 TOO_MANY_ATTEMPTS, int retry_after_seconds > 0, Retry-After matches",
      s == 429 and body.get("code") == "TOO_MANY_ATTEMPTS" and isinstance(retry, int) and 0 < retry <= 300
      and h.get("retry-after") == str(retry), f"status={s} body={text[:160]} retry-after={h.get('retry-after')}")

tok_rows = php(f"echo '@@'.json_encode(Laravel\\Sanctum\\PersonalAccessToken::where('tokenable_id',{unv_uid})"
               f"->get()->map(fn($t)=>$t->expires_at? now()->diffInDays($t->expires_at):null));")
days = tok_rows[0] if tok_rows else None
check("A11 register token expires (sanctum.token_days, default 60)", days is not None and 59 <= days <= 60.1, f"days={days}")

unv_chat = new_chat(unv_token)
check("A11 unverified token can still create a chat (not a paid route)", bool(unv_chat))
s, h, text = send_message(unv_token, unv_chat, "hello from an unverified account")
body = as_json(text)
check("A11 unverified chat send -> 403 EMAIL_NOT_VERIFIED as plain JSON, before any SSE",
      s == 403 and json_ct(h) and code_of(body) == "EMAIL_NOT_VERIFIED",
      f"status={s} ct={h.get('content-type')} body={text[:120]}")
# Was "unverified POST /images -> 403": that route was removed in Phase 1 (A06), so the
# same gate is checked on the other paid chat route, the regenerate PATCH. `verified` runs
# before the controller, so the message id does not have to exist.
s, h, text = raw("PATCH", f"/chats/{unv_chat}/messages/000000000000000000000000", unv_token,
                 json.dumps({"content": "regenerate"}).encode(), {"Content-Type": "application/json"})
check("A11 unverified regenerate PATCH -> 403 EMAIL_NOT_VERIFIED",
      s == 403 and code_of(as_json(text)) == "EMAIL_NOT_VERIFIED", f"status={s} body={text[:120]}")

# Seeded unverified@ (cannot log in, so mint a token the way an old app build would hold one).
seed_unv = php("$u=App\\Models\\User::where('email','unverified@localtest.dev')->first();"
               "echo '@@'.json_encode($u->createToken('phase0b')->plainTextToken);")
seed_chat = new_chat(seed_unv)
s, h, text = send_message(seed_unv, seed_chat, "stream please")
check("A11 unverified@ on the SSE endpoint -> 403 + application/json (no text/event-stream)",
      s == 403 and json_ct(h) and "event-stream" not in h.get("content-type", "")
      and code_of(as_json(text)) == "EMAIL_NOT_VERIFIED", f"status={s} ct={h.get('content-type')}")

# Verify through the real email link, then the SAME token must work.
key = None
for _ in range(10):
    _, m = call("GET", f"{MAILHOG}/api/v2/search?kind=to&query={urllib.parse.quote(email)}", base="")
    if isinstance(m, dict) and m.get("total", 0) >= 1:
        mail = m["items"][0]["Content"]["Body"].replace("=\r\n", "").replace("=3D", "=")
        found = re.search(r"verify\?key=([A-Za-z0-9]{64})", mail)
        key = found.group(1) if found else None
        break
    time.sleep(1)
check("A11 verification email in Mailhog with a FRONTEND_URL/verify?key= link", bool(key))
if key:
    s, b = call("POST", "/auth/users/verify", body={"key": key})
    check("A11 POST /auth/users/verify with the emailed key -> 200", s == 200, f"status={s}")
    s, h, text = send_message(unv_token, unv_chat, "hello after verifying")
    ev = sse_events(text)
    check("A11 same register token now streams a reply (no re-login)",
          s == 200 and any(e.get("type") == "done" for e in ev), f"status={s} types={[e.get('type') for e in ev][-3:]}")

# Login throttle: 5 per minute per email+IP, keyed so another IP is unaffected.
ghost = f"ghost-{uuid.uuid4().hex[:8]}@localtest.dev"
ip_a, ip_b = rand_ip("203.0.113"), rand_ip("198.51.100")
statuses = [call("POST", "/auth/login", body={"email": ghost, "password": "wrong-password"}, ip=ip_a)[0] for _ in range(5)]
s, h, text = raw("POST", "/auth/login", data=json.dumps({"email": ghost, "password": "wrong-password"}).encode(),
                 headers={"Content-Type": "application/json"}, ip=ip_a)
body = as_json(text) or {}
check("A11 first 5 bad logins are 401, not throttled", statuses == [401] * 5, f"statuses={statuses}")
check("A11 6th login -> 429 TOO_MANY_ATTEMPTS with retry_after_seconds",
      s == 429 and body.get("code") == "TOO_MANY_ATTEMPTS" and isinstance(body.get("retry_after_seconds"), int)
      and body["retry_after_seconds"] > 0 and h.get("retry-after") == str(body["retry_after_seconds"]),
      f"status={s} body={text[:160]}")
s, _ = call("POST", "/auth/login", body={"email": ghost, "password": "wrong-password"}, ip=ip_b)
check("A11 same email from another IP has its own bucket (401, not 429)", s == 401, f"status={s}")

# Daily grant: run the real command inside a transaction that is rolled back, so the
# shared stack's balances (broke@ = 0 etc.) are untouched.
_, _, _, _, grant_unv = register()
_, grant_ver = fresh_user(0)
php(f"App\\Models\\UserCredit::where('user_id',{grant_unv})->update(['balance'=>0]);echo '@@1';")
r = php("\\Illuminate\\Support\\Facades\\DB::beginTransaction();"
        "try{\\Illuminate\\Support\\Facades\\Artisan::call('credits:daily-grant');"
        f"$r=['unverified'=>(float)App\\Models\\UserCredit::where('user_id',{grant_unv})->value('balance'),"
        f"'verified'=>(float)App\\Models\\UserCredit::where('user_id',{grant_ver})->value('balance')];}}"
        "finally{\\Illuminate\\Support\\Facades\\DB::rollBack();}echo '@@'.json_encode($r);")
check("A11 credits:daily-grant tops up a verified account", r["verified"] > 0, f"{r}")
check("A11 credits:daily-grant skips an unverified account", r["unverified"] == 0, f"{r}")

# Tokens issued before A11 have no expires_at and keep working.
_, legacy_uid = fresh_user(5)
legacy = php(f"echo '@@'.json_encode(App\\Models\\User::find({legacy_uid})->createToken('legacy')->plainTextToken);")
s, _ = call("GET", "/auth/me", legacy)
check("A11 a token with no expiry (pre-A11) still works", s == 200, f"status={s}")


# ---------------------------------------------------------------------------
section("A12/F015 image credits reserved up front")

# A localtest-only edit model served by fakeai (the catalogue's default edit model is
# Gemini, which calls Google directly and therefore always fails here: no egress).
# sort_order 999 keeps it from ever becoming the default.
php("$m=App\\Models\\AiModel::updateOrCreate(['slug'=>'localtest-or-edit'],['name'=>'Localtest OpenRouter edit',"
    "'provider'=>'openrouter','router'=>'openrouter','router_model_id'=>'localtest/image-edit','type'=>'image',"
    "'image_capability'=>'edit','is_active'=>true,'sort_order'=>999,'colour_hex'=>'#999999',"
    "'description'=>'localtest only (phase0b.py): image edit answered by fakeai']);"
    "App\\Models\\ModelTokenPricing::firstOrCreate(['model_id'=>$m->id],['credit_per_image'=>20,"
    "'effective_from'=>now()->subMinute(),'notes'=>'localtest only (phase0b.py)']);echo '@@1';")
edit = php("$r=app(App\\Services\\Media\\ImageModelResolver::class);$m=$r->resolveForEdit(null);"
           "echo '@@'.json_encode(['slug'=>$m->slug,'provider'=>$m->provider,'cost'=>$r->costFor($m)]);")
cost = edit["cost"]
print(f"  in-chat edit model: {edit}")

# broke@ (0 credits): refused before the upload, nothing stored, no provider call.
_, _, broke = login("broke@localtest.dev")
broke_mongo = php("echo '@@'.json_encode((string)App\\Models\\User::where('email','broke@localtest.dev')->first()->mongoId());")
assets_before = php(f"echo '@@'.App\\Models\\Asset::where('user_id','{broke_mongo}')->count();")
_, fake_before = call("GET", f"{FAKE}/__calls", base="")
img_calls_before = sum(1 for c in fake_before if c.get("mode") == "image") if isinstance(fake_before, list) else None
bchat = new_chat(broke)
s, h, text = send_message(broke, bchat, "make the background blue", with_image=True)
check("A12 broke@ in-chat edit -> 402 INSUFFICIENT_CREDITS as JSON, before the stream",
      s == 402 and json_ct(h) and code_of(as_json(text)) == "INSUFFICIENT_CREDITS", f"status={s} body={text[:140]}")
assets_after = php(f"echo '@@'.App\\Models\\Asset::where('user_id','{broke_mongo}')->count();")
msgs = php(f"echo '@@'.App\\Models\\Message::where('chat_id','{bchat}')->count();")
_, fake_after = call("GET", f"{FAKE}/__calls", base="")
img_calls_after = sum(1 for c in fake_after if c.get("mode") == "image") if isinstance(fake_after, list) else None
check("A12 broke@ refusal stores no asset and no message", assets_after == assets_before and msgs == 0,
      f"assets {assets_before}->{assets_after}, messages={msgs}")
check("A12 broke@ refusal made no fake-AI image call", img_calls_before is not None and img_calls_after <= img_calls_before,
      f"image calls {img_calls_before}->{img_calls_after} (fakeai log may be reset by smoke.py)")

# Balance just below the edit price: used to pass the "> 0" gate and get the edit free.
tok, uid = fresh_user(cost - 1)
c = new_chat(tok)
s, h, text = send_message(tok, c, "make the background blue", with_image=True)
check(f"A12 balance {cost - 1} < edit cost {cost} -> 402 before the stream",
      s == 402 and json_ct(h) and code_of(as_json(text)) == "INSUFFICIENT_CREDITS", f"status={s} body={text[:140]}")
msgs = php(f"echo '@@'.App\\Models\\Message::where('chat_id','{c}')->count();")
check("A12 below-cost refusal: balance untouched, no message persisted",
      balance_of(tok) == cost - 1 and msgs == 0, f"balance={balance_of(tok)} messages={msgs}")

# In-chat edit with money: charged up front, the done event reports the real charge, and
# the provider failure (Gemini unreachable from localtest) refunds it exactly once.
tok, uid = fresh_user(100)
c = new_chat(tok)
s, h, text = send_message(tok, c, "make the background blue", with_image=True)
done = next((e for e in sse_events(text) if e.get("type") == "done"), {})
check("A12 in-chat edit streams done with credits_deducted = cost and the post-charge balance",
      s == 200 and done.get("credits_deducted") == cost and done.get("credit_balance") == 100 - cost,
      f"status={s} done={ {k: done.get(k) for k in ('credits_deducted', 'credit_balance', 'image_asset_id')} }")
asset_id = done.get("image_asset_id")
st = wait_asset(tok, asset_id) if asset_id else {}
rows = for_asset(ledger(uid), asset_id)
if edit["provider"] == "openrouter":
    check("A12 in-chat edit done and charged once", st.get("status") == "done" and len(rows) == 1, f"{st.get('status')} {rows}")
else:
    check("A12 provider failure -> asset failed, refunded once, net 0",
          st.get("status") == "failed" and balance_of(tok) == 100
          and [r["type"] for r in rows] == ["deduction", "refund"],
          f"status={st.get('status')} balance={balance_of(tok)} ledger={[(r['type'], r['amount_decimal']) for r in rows]}")

# These two used POST /image-edit and POST /images, removed in Phase 1 (A06). The billing
# they protect lives in CreditReservation + ProcessImageGeneration, which the in-chat edit
# still uses, so they now reserve and dispatch exactly as MessageController's edit branch
# does (reserve first, then queue the job) and assert the same outcome.
def queue_image(uid, slug, kind, prompt, with_image):
    img = f"'image_base64'=>'{base64.b64encode(png()).decode()}','mime_type'=>'image/png'," if with_image else ""
    return php(f"$u=App\\Models\\User::find({uid});$m=App\\Models\\AiModel::where('slug','{slug}')->first();"
               "$cost=app(App\\Services\\Media\\ImageModelResolver::class)->costFor($m);"
               f"$a=App\\Models\\Asset::create(['user_id'=>(string)$u->mongoId(),'prompt'=>'{prompt}',"
               f"'status'=>'queued','provider'=>$m->provider,'type'=>'{kind}']);"
               f"$ok=app(App\\Services\\CreditReservation::class)->reserve($u,$a,$cost,'{kind}',"
               "['asset_id'=>(string)$a->_id,'provider'=>$m->provider]);"
               f"App\\Jobs\\ProcessImageGeneration::dispatch((string)$a->_id,$u->id,'',$m->provider,"
               f"[{img}'prompt'=>'{prompt}','model'=>$m->router_model_id,'cost'=>$cost]);"
               "echo '@@'.json_encode(['id'=>(string)$a->_id,'reserved'=>$ok,'cost'=>$cost]);")


# Edit that succeeds (fakeai): charged exactly once, never again by the job.
tok, uid = fresh_user(100)
q = queue_image(uid, "localtest-or-edit", "image_edit", "[fake:image] make it blue", True)
st = wait_asset(tok, q["id"])
rows = for_asset(ledger(uid), q["id"])
check("A12 queued edit (in-chat path) succeeds and is charged exactly once (20)",
      q["reserved"] and st.get("status") == "done" and balance_of(tok) == 80
      and [(r["type"], float(r["amount_decimal"])) for r in rows] == [("deduction", -20.0)],
      f"{q} asset={st.get('status')} balance={balance_of(tok)} ledger={rows}")

# Riverflow via OpenRouter (handleOpenRouter) used to be delivered and never billed.
q = queue_image(uid, "riverflow-v2-fast", "image", "[fake:image] a potato", False)
st = wait_asset(tok, q["id"])
rows = for_asset(ledger(uid), q["id"])
check("A12 Riverflow generation (handleOpenRouter job) is billed once (10)",
      q["reserved"] and st.get("status") == "done" and balance_of(tok) == 70 and len(rows) == 1,
      f"{q} asset={st.get('status')} balance={balance_of(tok)} ledger={rows}")

# Concurrency: balance covers one edit, four fire at once. Exactly one may be charged.
tok, uid = fresh_user(int(cost * 1.5))
chats = [new_chat(tok) for _ in range(4)]
gate = threading.Barrier(4)


def fire(chat_id):
    gate.wait()
    s, h, text = send_message(tok, chat_id, "make the background blue", with_image=True)
    return s, code_of(as_json(text))


start_balance = balance_of(tok)
seen = len(ledger(uid))
with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
    outcomes = list(pool.map(fire, chats))
codes = sorted(s for s, _ in outcomes)
mid = balance_of(tok)
rows = [r for r in ledger(uid)[seen:] if r["type"] in ("deduction", "refund")]
deductions = [r for r in rows if r["type"] == "deduction"]
refunds = [r for r in rows if r["type"] == "refund"]
# Replay the ledger in order: the balance must never go below zero at any point.
running, lowest = start_balance or 0.0, start_balance or 0.0
for r in rows:
    running += float(r["amount_decimal"])
    lowest = min(lowest, running)
net = sum(float(r["amount_decimal"]) for r in rows)
# Phase 1 (A04) caps one user at 2 open streams, so of 4 simultaneous sends some can be
# refused with 429 STREAM_LIMIT before they reach the credit reservation. An edit can also
# fail fast in localtest (Gemini unreachable) and be refunded before a later request takes
# the lock; that request then legitimately succeeds. So: every extra 200 must follow a
# refund, and the billing invariant is "never below zero, net charge <= one edit".
losers = [(s, c) for s, c in outcomes if s != 200]
check("A12 4 concurrent edits on a 1-edit balance: extra successes only after a refund; losers 402 or 429 STREAM_LIMIT",
      1 <= codes.count(200) <= 1 + len(refunds) and len(losers) >= 1
      and all(s == 402 or (s == 429 and c == "STREAM_LIMIT") for s, c in losers),
      f"outcomes={sorted(outcomes, key=str)} refunds={len(refunds)}")
check("A12 concurrent edits never overdraw (ledger replay never below 0, net charge <= one edit)",
      mid is not None and mid >= 0 and lowest >= 0 and -net <= cost + 1e-6
      and len(deductions) - len(refunds) <= 1,
      f"deductions={len(deductions)} refunds={len(refunds)} lowest={lowest} net={net} balance={mid}")


# ---------------------------------------------------------------------------
section("A22 image prices (documented subsidy)")

# Settled on: keep the current prices as an explicit subsidy (config/services.php
# 'credits' comment). These are the numbers that comment documents; changing one should
# be a deliberate pricing decision, so this check pins them.
EXPECTED = {
    "image_cost": 10, "image_cost_gemini": 20,
    "catalogue": {"wanx-v1": 10.0, "imagen-4.0-generate-001": 20.0, "riverflow-v2-fast": 10.0,
                  "gemini-2.5-flash-image": 20.0, "gpt-image-1": 10.0},
    "edit": {"gemini": 40, "qwen": 20},
}
got = php("$c=[];foreach(App\\Models\\AiModel::where('type','image')->where('slug','!=','localtest-or-edit')->get() as $m)"
          "{$c[$m->slug]=(float)($m->activePricing()?->credit_per_image);}"
          "echo '@@'.json_encode(['image_cost'=>config('services.credits.image_cost'),"
          "'image_cost_gemini'=>config('services.credits.image_cost_gemini'),'catalogue'=>$c,"
          "'edit'=>App\\Models\\Pricing::where('action','image_edit')->pluck('cost','provider')]);")
check("A22 config image_cost / image_cost_gemini match the documented subsidy (10 / 20)",
      got["image_cost"] == EXPECTED["image_cost"] and got["image_cost_gemini"] == EXPECTED["image_cost_gemini"], f"{got}")
check("A22 catalogue credit_per_image matches the documented table",
      got["catalogue"] == EXPECTED["catalogue"], f"{got['catalogue']}")
check("A22 legacy pricing image_edit matches the documented table (gemini 40, qwen 20)",
      {k: int(v) for k, v in got["edit"].items()} == EXPECTED["edit"], f"{got['edit']}")


# ---------------------------------------------------------------------------
print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
