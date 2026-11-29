"""Phase 3 checks (replica A14/F022 2FA + sessions, A15/F021 export + delete, A16/F008 share,
F010 move, F006 branch, G04 privacy) against the LOCALTEST stack only.

Run after `localtest/up.ps1`:  python -I phase3.py
Stdlib only. Refuses to run against anything but localhost.

Contract: replica/contracts/phase3.md (sections 1-6 and "Backend notes").
Every section works on fresh users registered here. TOTP codes are computed in this file
from the secret the API hands out. Sign-in paths whose provider is unreachable locally
(Google, GitHub) run through Laravel's real HTTP kernel with only the provider call faked:
phase3_kernel.php, mounted in the app container at /localtest/tests/.
"""
import base64
import hashlib
import hmac
import http.client
import io
import json
import random
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
import zlib

API = "http://localhost:8000/api"
FAKE = "http://127.0.0.1:8090"
MAILHOG = "http://127.0.0.1:8025"
for _u in (API, FAKE, MAILHOG):
    _host = urllib.parse.urlparse(_u).hostname
    if _host not in ("localhost", "127.0.0.1"):
        sys.exit(f"phase3.py only runs against the local stack, refusing {_u}")

PASSWORD = "Admin@321"
RUN = uuid.uuid4().hex[:8]
results = []
ONLY = set(a.lower() for a in sys.argv[1:])  # e.g. `python -I phase3.py s1 s3` runs those sections


def want(section_id):
    return not ONLY or section_id in ONLY


# ---------------------------------------------------------------------------
# Helpers (same shape as phase2.py)

def check(name, ok, detail=""):
    results.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + (f"  -- {detail}" if detail else ""), flush=True)


def section(title):
    print(f"\n== {title}", flush=True)


def rand_ip(prefix="203.0.113"):
    return f"{prefix}.{random.randint(1, 254)}"


def call(method, path, token=None, body=None, ip=None, headers=None, timeout=60, raw=False):
    url = path if path.startswith("http") else API + path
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
    h["X-Forwarded-For"] = ip or rand_ip()
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            payload, status, hdrs = r.read(), r.status, dict(r.headers)
    except urllib.error.HTTPError as e:
        payload, status, hdrs = e.read(), e.code, dict(e.headers)
    if raw:
        return status, payload, hdrs
    text = payload.decode(errors="replace")
    try:
        return status, json.loads(text) if text else None
    except ValueError:
        return status, text


def code_of(body):
    return body.get("code") if isinstance(body, dict) else None


def token_of(body):
    return (body.get("token") or body.get("access_token")) if isinstance(body, dict) else None


def docker_php(args, timeout=180):
    out = subprocess.run(["docker", "exec", "potatoai_app", "php"] + args, capture_output=True, text=True, timeout=timeout)
    for line in reversed(out.stdout.splitlines()):
        if line.startswith("@@"):
            return json.loads(line[2:])
    raise RuntimeError(f"php returned no result: {out.stdout[-800:]} {out.stderr[-800:]}")


def php(code):
    """Run PHP inside the app container (tinker) and return the JSON it echoes after '@@'."""
    return docker_php(["artisan", "tinker", "--execute", code])


def kernel(*args):
    return docker_php(["/localtest/tests/phase3_kernel.php"] + [str(a) for a in args])


def fresh_user(balance=100, verified=True, prefix="p3"):
    """Registered through the API, then verified and funded directly. Returns (token, uid, email)."""
    email = f"{prefix}-{uuid.uuid4().hex[:10]}@localtest.dev"
    s, b = call("POST", "/auth/users/register",
                body={"email": email, "password": PASSWORD, "password_confirmation": PASSWORD, "name": "Phase 3"})
    uid = (b.get("user") or {}).get("id") if isinstance(b, dict) else None
    if s != 201 or not uid:
        raise RuntimeError(f"register failed: {s} {str(b)[:200]}")
    php(f"$u=App\\Models\\User::find({uid});"
        + ("$u->email_verified_at=now();$u->save();" if verified else "")
        + f"App\\Models\\UserCredit::updateOrCreate(['user_id'=>{uid}],['balance'=>{balance}]);echo '@@1';")
    return token_of(b), uid, email


def login(email, password=PASSWORD, **extra):
    return call("POST", "/auth/login", body={"email": email, "password": password, **extra})


# TOTP (RFC 6238, SHA1, 6 digits, 30 s), computed here from the secret the API returns.
def totp(secret, step_offset=0, at=None):
    key = base64.b32decode(secret.upper() + "=" * (-len(secret) % 8))
    step = int((at or time.time()) // 30) + step_offset
    digest = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    o = digest[19] & 0x0F
    value = (struct.unpack(">I", digest[o:o + 4])[0] & 0x7FFFFFFF) % 1_000_000
    return f"{value:06d}"


def safe_step_window():
    """Wait out the last 3 s of a 30 s step so a code computed now is still current when it lands."""
    if time.time() % 30 > 26:
        time.sleep(31 - time.time() % 30)


def enable_2fa(token):
    s, b = call("POST", "/user/2fa/enable", token)
    secret = b.get("secret") if isinstance(b, dict) else None
    safe_step_window()
    s2, b2 = call("POST", "/user/2fa/verify", token, body={"code": totp(secret)})
    return secret, (b2 or {}).get("recovery_codes") or []


def new_chat(token, title="phase3", project_id=None):
    body = {"title": title}
    if project_id:
        body["project_id"] = project_id
    s, b = call("POST", "/chats", token, body=body)
    return (b.get("id") or b.get("_id")) if isinstance(b, dict) else None


def get_chat(token, chat_id):
    return call("GET", f"/chats/{chat_id}?limit=200", token)


def send(token, chat_id, content, durable=False, timeout=90):
    """Sends one message and reads the SSE stream to the end. Returns (status, events, body)."""
    conn = http.client.HTTPConnection("localhost", 8000, timeout=timeout)
    payload = {"content": content}
    if durable:
        payload["durable"] = True
    conn.request("POST", f"/api/chats/{chat_id}/messages", body=json.dumps(payload), headers={
        "Accept": "text/event-stream", "Authorization": "Bearer " + token,
        "Content-Type": "application/json", "X-Forwarded-For": rand_ip()})
    resp = conn.getresponse()
    events = []
    if resp.status != 200:
        raw = resp.read().decode(errors="replace")
        conn.close()
        try:
            return resp.status, [], json.loads(raw)
        except ValueError:
            return resp.status, [], raw
    for line in resp:
        line = line.decode(errors="replace").strip()
        if not line.startswith("data: "):
            continue
        if line[6:] == "[DONE]":
            break
        try:
            events.append(json.loads(line[6:]))
        except ValueError:
            pass
    conn.close()
    return 200, events, None


def tiny_png():
    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    raw = (b"\x00" + bytes((40, 120, 200)) * 16) * 16
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 16, 16, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def multipart(fields, files=()):
    boundary = "----p3" + uuid.uuid4().hex
    out = b""
    for k, v in fields.items():
        out += f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode()
    for name, filename, mime, data in files:
        out += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"; filename=\"{filename}\"\r\n"
                f"Content-Type: {mime}\r\n\r\n").encode() + data + b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return out, f"multipart/form-data; boundary={boundary}"


def upload(path, token, fields, files, accept="application/json"):
    data, ctype = multipart(fields, files)
    req = urllib.request.Request(API + path, data=data, method="POST", headers={
        "Accept": accept, "Authorization": "Bearer " + token, "Content-Type": ctype, "X-Forwarded-For": rand_ip()})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            return r.status, r.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")


def s3_keys(prefix):
    return php(f"echo '@@'.json_encode(Illuminate\\Support\\Facades\\Storage::disk('s3')->allFiles('{prefix}'));")


def mailhog_messages(to_addr):
    s, b = call("GET", MAILHOG + f"/api/v2/search?kind=to&query={urllib.parse.quote(to_addr)}")
    return ((b or {}).get("items") or []) if isinstance(b, dict) else []


def mail_body(item):
    import quopri
    raw = (item.get("Content") or {}).get("Body") or ""
    return quopri.decodestring(raw.encode()).decode(errors="replace")


def fake_calls():
    return call("GET", FAKE + "/__calls")[1] or []


def wait_until(fn, timeout=30, step=0.5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        v = fn()
        if v:
            return v
        time.sleep(step)
    return None


# ---------------------------------------------------------------------------
# §1 Two-factor sign-in (A14, F022) and sessions (A07)

if want("s1"):
    section("§1 2FA setup")
    tok, uid, email = fresh_user()
    s, b = call("GET", "/user/settings", tok)
    check("settings: two_factor_enabled false and two_factor_recovery_codes_left 0 on a new account",
          s == 200 and b.get("two_factor_enabled") is False and b.get("two_factor_recovery_codes_left") == 0, str(b)[:200])

    s, b = call("POST", "/user/2fa/verify", tok, body={"code": "123456"})
    check("verify with no setup in progress: 409 TWO_FACTOR_NOT_PENDING", s == 409 and code_of(b) == "TWO_FACTOR_NOT_PENDING", f"{s} {b}")

    s, b = call("POST", "/user/2fa/enable", tok)
    secret = b.get("secret") if isinstance(b, dict) else ""
    uri = b.get("otpauth_uri", "") if isinstance(b, dict) else ""
    check("enable: 200 {secret, otpauth_uri}, no QR URL to a third party",
          s == 200 and len(secret) >= 16 and uri.startswith("otpauth://totp/PotatoAIHub:") and f"secret={secret}" in uri
          and "issuer=PotatoAIHub" in uri and not any(k in b for k in ("qr_url", "qr_code_url", "backup_codes")), f"{s} {str(b)[:200]}")
    s, b = call("GET", "/user/settings", tok)
    check("2FA stays off until verified", b.get("two_factor_enabled") is False)
    s, b = login(email)
    check("login while setup is only pending still signs in directly", s == 200 and token_of(b), f"{s}")

    s, b = call("POST", "/user/2fa/verify", tok, body={"code": "000000" if totp(secret) != "000000" else "111111"})
    check("verify with a wrong code: 422 TWO_FACTOR_INVALID_CODE", s == 422 and code_of(b) == "TWO_FACTOR_INVALID_CODE", f"{s} {b}")

    safe_step_window()
    s, b = call("POST", "/user/2fa/verify", tok, body={"code": totp(secret)})
    codes = (b or {}).get("recovery_codes") or []
    check("verify with the right code: {enabled: true, recovery_codes: 10 unique}",
          s == 200 and b.get("enabled") is True and len(codes) == 10 and len(set(codes)) == 10, f"{s} {str(b)[:200]}")
    s, b = call("GET", "/user/settings", tok)
    check("settings: two_factor_enabled true, 10 recovery codes left",
          b.get("two_factor_enabled") is True and b.get("two_factor_recovery_codes_left") == 10, str(b)[:200])
    s, b = call("POST", "/user/2fa/enable", tok)
    check("enable while on: 409 TWO_FACTOR_ALREADY_ENABLED (the live secret is not replaced)",
          s == 409 and code_of(b) == "TWO_FACTOR_ALREADY_ENABLED", f"{s} {b}")

    raw = php(f"$r=Illuminate\\Support\\Facades\\DB::table('users')->where('id',{uid})->first();"
              "echo '@@'.json_encode(['secret'=>$r->two_factor_secret,'codes'=>$r->two_factor_recovery_codes]);")
    check("the secret is encrypted at rest and recovery codes are stored hashed",
          secret not in (raw["secret"] or "") and len(raw["secret"] or "") > 100
          and not any(c in (raw["codes"] or "") or c.replace("-", "") in (raw["codes"] or "") for c in codes),
          f"secret len {len(raw['secret'] or '')}")

    section("§1 sign-in challenge (password)")
    s, b = login(email)
    ch = (b or {}).get("challenge_token")
    check("login with 2FA on: 403 TWO_FACTOR_REQUIRED, challenge_token, expires_in 300, no token",
          s == 403 and code_of(b) == "TWO_FACTOR_REQUIRED" and ch and b.get("expires_in") == 300
          and not token_of(b) and b.get("message"), f"{s} {str(b)[:200]}")
    s, b = call("POST", "/auth/2fa/challenge", body={"challenge_token": ch, "code": "999999" if totp(secret) != "999999" else "888888"})
    check("challenge with a wrong code: 422 TWO_FACTOR_INVALID_CODE, attempts_left 4",
          s == 422 and code_of(b) == "TWO_FACTOR_INVALID_CODE" and b.get("attempts_left") == 4, f"{s} {b}")
    safe_step_window()
    used_code = totp(secret, 1)  # the next step: accepted (window +-1) and newer than the setup step
    last_step = int(time.time() // 30) + 1
    s, b = call("POST", "/auth/2fa/challenge", body={"challenge_token": ch, "code": used_code})
    t2 = token_of(b)
    check("challenge with the right code: the same body as a plain login (token, access_token, user)",
          s == 200 and t2 and b.get("token") == b.get("access_token") and (b.get("user") or {}).get("id") == uid
          and (b.get("user") or {}).get("email") == email, f"{s} {str(b)[:200]}")
    s, me = call("GET", "/auth/me", t2)
    check("the token from the challenge works", s == 200 and me.get("id") == uid)
    s, b = call("POST", "/auth/2fa/challenge", body={"challenge_token": ch, "code": used_code})
    check("a challenge is single use: 410 TWO_FACTOR_CHALLENGE_EXPIRED", s == 410 and code_of(b) == "TWO_FACTOR_CHALLENGE_EXPIRED", f"{s} {b}")

    s, b = login(email)
    s, b = call("POST", "/auth/2fa/challenge", body={"challenge_token": b.get("challenge_token"), "code": used_code})
    check("a code (time step) already used is rejected (replay): 422", s == 422 and code_of(b) == "TWO_FACTOR_INVALID_CODE", f"{s} {b}")
    s, b = login(email)
    s, b = call("POST", "/auth/2fa/challenge", body={"challenge_token": b.get("challenge_token"), "code": totp(secret, 0)})
    check("an older step than the last accepted one is rejected too", s == 422 and code_of(b) == "TWO_FACTOR_INVALID_CODE", f"{s} {b}")

    s, b = login(email, remember_me=True)
    s, b = call("POST", "/auth/2fa/challenge", body={"challenge_token": b.get("challenge_token"), "recovery_code": codes[0].upper()})
    check("challenge with a recovery code (case-insensitive): 200 + token", s == 200 and token_of(b), f"{s} {str(b)[:160]}")
    exp = php(f"echo '@@'.json_encode(optional(Laravel\\Sanctum\\PersonalAccessToken::where('tokenable_id',{uid})->latest('id')->first())->expires_at?->diffInDays(now(), true));")
    check("remember_me survives the challenge: the token lives 30 days", exp is not None and 29 <= float(exp) <= 30.1, f"days={exp}")
    s, b = login(email)
    s, b = call("POST", "/auth/2fa/challenge", body={"challenge_token": b.get("challenge_token"), "recovery_code": codes[0]})
    check("a recovery code works once", s == 422 and code_of(b) == "TWO_FACTOR_INVALID_CODE", f"{s} {b}")
    s, b = call("GET", "/user/settings", tok)
    check("two_factor_recovery_codes_left counts down to 9", b.get("two_factor_recovery_codes_left") == 9, str(b.get("two_factor_recovery_codes_left")))

    s, b = login(email)
    ch = b.get("challenge_token")
    statuses = []
    for i in range(5):
        s, b = call("POST", "/auth/2fa/challenge", body={"challenge_token": ch, "code": f"{(int(totp(secret)) + 500000 + i) % 1000000:06d}"})
        statuses.append((s, code_of(b), (b or {}).get("attempts_left")))
    check("5 wrong codes end the challenge: 4,3,2,1 attempts left, then 410",
          [x[2] for x in statuses[:4]] == [4, 3, 2, 1] and statuses[4][:2] == (410, "TWO_FACTOR_CHALLENGE_EXPIRED"), str(statuses))
    s, b = call("POST", "/auth/2fa/challenge", body={"challenge_token": ch, "code": totp(secret, 1)})
    check("after that even the right code gets 410", s == 410, f"{s} {b}")
    s, b = call("POST", "/auth/2fa/challenge", body={"challenge_token": "nope-" + RUN, "code": "123456"})
    check("an unknown challenge token: 410 TWO_FACTOR_CHALLENGE_EXPIRED", s == 410 and code_of(b) == "TWO_FACTOR_CHALLENGE_EXPIRED")
    s, b = call("POST", "/auth/2fa/challenge", body={"challenge_token": "x"})
    check("no code and no recovery code: 422 VALIDATION_ERROR", s == 422 and code_of(b) == "VALIDATION_ERROR", f"{s} {b}")

    ip = rand_ip("198.51.100")
    seen = []
    for i in range(12):
        s, b = call("POST", "/auth/2fa/challenge", ip=ip, body={"challenge_token": "throttle-" + RUN, "code": "123456"})
        seen.append(s)
    s, b = call("POST", "/auth/2fa/challenge", ip=ip, body={"challenge_token": "throttle-" + RUN, "code": "123456"})
    check("the challenge endpoint is throttled: 429 TOO_MANY_ATTEMPTS + retry_after_seconds",
          s == 429 and code_of(b) == "TOO_MANY_ATTEMPTS" and int(b.get("retry_after_seconds", 0)) > 0, f"{seen} {s} {b}")

    section("§1 every other sign-in path (provider faked in-process)")
    out = kernel("signin", uid)
    for path in ("social_google", "google_legacy", "social_github", "verify_post"):
        r = out[path]
        check(f"{path}: 403 TWO_FACTOR_REQUIRED, no token minted",
              r["status"] == 403 and code_of(r["body"]) == "TWO_FACTOR_REQUIRED" and (r["body"] or {}).get("challenge_token")
              and not token_of(r["body"]), f"{r['status']} {str(r['body'])[:200]}")
    loc = out["github_mobile"]["location"] or ""
    q = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)
    check("GitHub mobile callback: deep link carries two_factor_challenge and no token",
          loc.startswith("potatochat://oauth/github?") and q.get("two_factor_challenge") and "token" not in q and q.get("state") == ["s2"], loc[:200])
    loc = out["verify_get"]["location"] or ""
    q = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)
    check("GET email verify: redirect with two_factor_challenge, no token",
          "/verify?" in loc and q.get("two_factor_challenge") and "token" not in q, loc[:200])

    # The challenge flows each burn one step; recovery codes avoid waiting 30 s between them.
    rc = iter(codes[1:])
    s, b = call("POST", "/auth/2fa/challenge", body={"challenge_token": out["social_google"]["body"]["challenge_token"], "recovery_code": next(rc)})
    check("finishing social Google: phase3 body + is_new_user false", s == 200 and token_of(b) and b.get("is_new_user") is False
          and (b.get("user") or {}).get("id") == uid, f"{s} {str(b)[:200]}")
    s, b = call("POST", "/auth/2fa/challenge", body={"challenge_token": out["google_legacy"]["body"]["challenge_token"], "recovery_code": next(rc)})
    check("finishing legacy Google: the legacy body {access_token, token_type, user}",
          s == 200 and b.get("access_token") and b.get("token_type") == "bearer" and "token" not in b, f"{s} {str(b)[:200]}")
    s, b = call("POST", "/auth/2fa/challenge", body={"challenge_token": out["social_github"]["body"]["challenge_token"], "recovery_code": next(rc)})
    check("finishing social GitHub: phase3 body + is_new_user", s == 200 and token_of(b) and "is_new_user" in b, f"{s} {str(b)[:200]}")
    gh_ch = urllib.parse.parse_qs(urllib.parse.urlparse(out["github_mobile"]["location"]).query)["two_factor_challenge"][0]
    s, b = call("POST", "/auth/2fa/challenge", body={"challenge_token": gh_ch, "recovery_code": next(rc)})
    check("finishing the GitHub deep link: phase3 JSON body", s == 200 and token_of(b) and "is_new_user" in b, f"{s} {str(b)[:200]}")
    s, b = call("POST", "/auth/2fa/challenge", body={"challenge_token": out["verify_post"]["body"]["challenge_token"], "recovery_code": next(rc)})
    check("finishing POST verify: the legacy body", s == 200 and b.get("access_token") and b.get("token_type") == "bearer", f"{s} {str(b)[:200]}")

    section("§1 sessions")
    s, b = call("GET", "/user/sessions", tok)
    rows = (b or {}).get("data") or []
    cur = [r for r in rows if r.get("current")]
    check("GET /user/sessions: id, device, ip, last_active_at, current (+ older names), exactly one current",
          s == 200 and rows and len(cur) == 1 and all(k in rows[0] for k in ("id", "device", "ip", "last_active_at", "current", "device_name", "ip_address", "is_current")),
          f"{s} {str(rows[:1])[:300]}")
    other = next((r for r in rows if not r.get("current")), None)
    s, b = call("DELETE", f"/user/sessions/{other['id']}", tok)
    check("revoke one session: 200 revoked", s == 200 and b.get("revoked") is True, f"{s} {b}")
    s, b = call("DELETE", "/user/sessions/999999999", tok)
    check("revoke an unknown session: 404 SESSION_NOT_FOUND", s == 404 and code_of(b) == "SESSION_NOT_FOUND", f"{s} {b}")
    s, b = call("DELETE", "/user/sessions", tok)
    s2, me = call("GET", "/auth/me", t2)
    s3, me3 = call("GET", "/auth/me", tok)
    check("revoke all others: other tokens stop working, the current one keeps working",
          s == 200 and s2 == 401 and s3 == 200, f"{s} {b} other={s2} current={s3}")
    s, b = call("GET", "/user/sessions", tok)
    check("after revoke-all only the current session is listed", len((b or {}).get("data") or []) == 1, str(b)[:200])

    section("§1 recovery codes and disable")
    while int(time.time() // 30) < last_step:  # the next step must be newer than every one used above
        time.sleep(0.5)
    safe_step_window()
    s, b = call("POST", "/user/2fa/recovery-codes", tok, body={"code": totp(secret, 1)})
    new_codes = (b or {}).get("recovery_codes") or []
    check("new recovery codes: 10, all different from the old set", s == 200 and len(new_codes) == 10 and not set(new_codes) & set(codes), f"{s} {str(b)[:120]}")
    s, b = login(email)
    s, b = call("POST", "/auth/2fa/challenge", body={"challenge_token": b.get("challenge_token"), "recovery_code": codes[9]})
    check("an old recovery code no longer works", s == 422 and code_of(b) == "TWO_FACTOR_INVALID_CODE", f"{s} {b}")
    s, b = call("DELETE", "/user/2fa", tok, body={"password": "wrong-password"})
    check("disable with a wrong password: 422 INVALID_PASSWORD", s == 422 and code_of(b) == "INVALID_PASSWORD", f"{s} {b}")
    s, b = call("DELETE", "/user/2fa", tok, body={"code": "000001"})
    check("disable with a wrong code: 422 TWO_FACTOR_INVALID_CODE", s == 422 and code_of(b) == "TWO_FACTOR_INVALID_CODE", f"{s} {b}")
    s, b = call("DELETE", "/user/2fa", tok, body={})
    check("disable with nothing: 422 VALIDATION_ERROR", s == 422 and code_of(b) == "VALIDATION_ERROR", f"{s} {b}")
    s, b = call("DELETE", "/user/2fa", tok, body={"recovery_code": new_codes[0]})
    check("disable with a recovery code: {enabled: false}", s == 200 and b.get("enabled") is False, f"{s} {b}")
    s, b = login(email)
    check("after disabling, login mints a token directly", s == 200 and token_of(b), f"{s} {str(b)[:120]}")
    s, b = call("POST", "/user/2fa/recovery-codes", tok, body={"code": "123456"})
    check("new recovery codes with 2FA off: 409 TWO_FACTOR_NOT_ENABLED", s == 409 and code_of(b) == "TWO_FACTOR_NOT_ENABLED", f"{s} {b}")
    secret2, _ = enable_2fa(tok)
    safe_step_window()
    s, b = call("DELETE", "/user/2fa", tok, body={"password": PASSWORD})
    check("disable with the password works too", s == 200 and b.get("enabled") is False, f"{s} {b}")

    s, b = login("tester@localtest.dev")
    check("regression: tester@ (no 2FA) signs in as before", s == 200 and token_of(b), f"{s}")


# ---------------------------------------------------------------------------
# §2 Export (async ZIP) and account deletion (A15, F021)

def seed_account_data(tok, uid, label):
    """A chat with a reply, a rated reply, two attachments, a project file, a prompt, a share,
    an avatar and a generated image (written straight to S3 + an asset row, since image
    generation is not reachable here). Returns ids and keys."""
    chat = new_chat(tok, title=f"{label} chat {RUN}")
    send(tok, chat, f"hello from {label} {RUN}")
    upload(f"/chats/{chat}/messages", tok, {"content": f"{label} files {RUN}"},
           [("files[]", f"notes-{label}.txt", "text/plain", f"secret notes of {label} {RUN}".encode()),
            ("files[]", f"pic-{label}.png", "image/png", tiny_png())], accept="text/event-stream")
    _, d = get_chat(tok, chat)
    msgs = d.get("messages") or []
    reply = next((m for m in msgs if m.get("role") == "assistant"), {})
    call("POST", f"/chats/{chat}/messages/{reply.get('id')}/feedback", tok, body={"vote": "up"})
    s, proj = call("POST", "/projects", tok, body={"name": f"{label} project {RUN}"})
    pid = (proj or {}).get("id") or (proj or {}).get("_id")
    upload(f"/projects/{pid}/files", tok, {}, [("file", f"brief-{label}.png", "image/png", tiny_png())])
    call("POST", "/prompts", tok, body={"title": f"{label} prompt", "content": f"prompt body {label} {RUN}"})
    call("GET", f"/chats/{chat}/share", tok)
    upload("/user/avatar", tok, {}, [("avatar", "me.png", "image/png", tiny_png())])
    mongo = php(f"echo '@@'.json_encode(App\\Models\\User::find({uid})->mongoId());")
    key = f"images/{mongo}/{chat}/output/gen-{RUN}.png"
    php("Illuminate\\Support\\Facades\\Storage::disk('s3')->put('" + key + "', base64_decode('" + base64.b64encode(tiny_png()).decode() + "'));"
        + f"App\\Models\\Asset::create(['user_id'=>'{mongo}','chat_id'=>'{chat}','prompt'=>'a potato','status'=>'completed','path'=>'{key}','type'=>'image','provider'=>'fake']);echo '@@1';")
    att_keys = php(f"echo '@@'.json_encode(App\\Models\\MessageAttachment::where('chat_id','{chat}')->pluck('s3_key')->all());")
    return {"chat": chat, "project": pid, "mongo": mongo, "gen_key": key, "att_keys": att_keys, "reply": reply.get("id")}


if want("s2"):
    section("§2 export")
    tokA, uidA, emailA = fresh_user(balance=200, prefix="p3a")
    secretA, codesA = enable_2fa(tokA)
    A = seed_account_data(tokA, uidA, "alice")
    # An attachment row whose file is gone from storage: listed in README.txt, never fatal.
    php(f"App\\Models\\MessageAttachment::create(['message_id'=>'none','chat_id'=>'{A['chat']}','user_id'=>'{A['mongo']}',"
        f"'filename'=>'lost-{RUN}.pdf','mime_type'=>'application/pdf','size_bytes'=>10,'s3_key'=>'images/{A['mongo']}/{A['chat']}/input/lost-{RUN}.pdf']);echo '@@1';")
    check("seeded: chat, project, two attachments, a generated image", A["chat"] and A["project"] and len(A["att_keys"]) == 2, str(A)[:300])

    s, b = call("GET", "/user/export/status", tokA)
    check("status before any export: none", s == 200 and b.get("status") == "none" and b.get("download_url") is None, f"{s} {b}")
    s, b = call("POST", "/user/export", tokA)
    export_id = (b or {}).get("export_id")
    check("POST /user/export: 202 {export_id, status: queued}", s == 202 and export_id and b.get("status") == "queued", f"{s} {b}")
    s, b = call("POST", "/user/export", tokA)
    check("a second request within 24 h: 429 EXPORT_RECENTLY_REQUESTED + retry_after_seconds + the same export_id",
          s == 429 and code_of(b) == "EXPORT_RECENTLY_REQUESTED" and b.get("export_id") == export_id
          and 86000 < int(b.get("retry_after_seconds", 0)) <= 86400, f"{s} {b}")

    st = wait_until(lambda: (lambda r: r if r.get("status") in ("ready", "failed") else None)(call("GET", "/user/export/status", tokA)[1]), timeout=120, step=1)
    check("the job finishes: status ready, size, expires_at, a signed link",
          st and st.get("status") == "ready" and st.get("size_bytes", 0) > 0 and st.get("expires_at") and st.get("download_url")
          and "signature=" in (st.get("download_path") or ""), str(st)[:300])
    dpath = (st or {}).get("download_path") or ""
    check("download_url = configured frontend URL + download_path",
          (st or {}).get("download_url") == "http://localhost:3000" + dpath and dpath.startswith("/api/user/export/download/"),
          str((st or {}).get("download_url"))[:120])

    s, raw, hdrs = call("GET", "http://localhost:8000" + dpath, raw=True)
    names, zf = [], None
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
        names = zf.namelist()
    except Exception:
        pass
    check("the signed link downloads a ZIP with no Bearer token", s == 200 and zf is not None and "zip" in hdrs.get("Content-Type", ""),
          f"{s} {hdrs.get('Content-Type')} {len(raw)}")
    expected = ["README.txt", "profile.json", f"chats/{A['chat']}.json", "chats/index.json", "projects.json", "prompts.json",
                "assets.json", "videos.json", "attachments/index.json", "credits.json", "usage.json", "billing.json",
                "sessions.json", "shares.json"]
    check("the ZIP holds every documented file", all(n in names for n in expected), f"missing {[n for n in expected if n not in names]}")
    check("the ZIP holds the attachments, their extracted text, the project file and the generated image",
          "attachments/notes-alice.txt" in names and "attachments/notes-alice.txt.txt" in names
          and "attachments/pic-alice.png" in names and f"projects/{A['project']}/brief-alice.png" in names
          and any(n.startswith("images/gen-") for n in names), str(names))
    if zf:
        profile = json.loads(zf.read("profile.json"))
        chatj = json.loads(zf.read(f"chats/{A['chat']}.json"))
        roles = [m.get("role") for m in chatj.get("messages", [])]
        rated = [m for m in chatj.get("messages", []) if m.get("feedback") == "up"]
        check("profile.json: email, settings, custom_instructions, 2FA on, linked providers",
              profile.get("email") == emailA and profile.get("two_factor_enabled") is True and "settings" in profile
              and "custom_instructions" in profile and "linked_providers" in profile, str(profile)[:300])
        check("chats/<id>.json: messages with role, content, thinking, sources, model, status, created_at, feedback",
              "user" in roles and "assistant" in roles and rated
              and all(k in chatj["messages"][0] for k in ("role", "content", "thinking", "sources", "model", "status", "created_at", "feedback")),
              str(chatj)[:300])
        credits = json.loads(zf.read("credits.json"))
        usage = json.loads(zf.read("usage.json"))
        check("credits.json has the ledger, usage.json the token usage", len(credits.get("ledger", [])) >= 2 and len(usage) >= 1,
              f"ledger={len(credits.get('ledger', []))} usage={len(usage)}")
        readme = zf.read("README.txt").decode()
        check("a file missing from storage is listed in README.txt", f"lost-{RUN}.pdf" in readme, readme[-300:])
        shares = json.loads(zf.read("shares.json"))
        check("shares.json lists the share link", len(shares) == 1 and "/shared/" in shares[0].get("share_url", ""), str(shares))
        blob = b"".join(zf.read(n) for n in names)
        secrets = php(f"$r=Illuminate\\Support\\Facades\\DB::table('users')->where('id',{uidA})->first();"
                      f"echo '@@'.json_encode(['hash'=>$r->password,'enc'=>$r->two_factor_secret,'codes'=>$r->two_factor_recovery_codes,"
                      f"'tokens'=>Laravel\\Sanctum\\PersonalAccessToken::where('tokenable_id',{uidA})->pluck('token')->all()]);")
        probes = [("password hash", secrets["hash"]), ("2FA secret", secretA), ("2FA ciphertext", (secrets["enc"] or "")[:40]),
                  ("recovery code", codesA[1]), ("recovery hash", (secrets["codes"] or "")[2:40]),
                  ("api token", tokA.split("|")[1])] + [("token hash", t) for t in secrets["tokens"]]
        leaks = [n for n, v in probes if v and v.encode() in blob]
        check("never in the ZIP: password hash, 2FA secret, recovery codes, API token or token hashes", not leaks, str(leaks))

    s, b = call("GET", "http://localhost:8000" + dpath.replace("signature=", "signature=0"))
    check("a tampered link: 403 EXPORT_LINK_INVALID", s == 403 and code_of(b) == "EXPORT_LINK_INVALID", f"{s} {b}")
    mails = wait_until(lambda: [m for m in mailhog_messages(emailA)
                                if "export" in str((m.get("Content") or {}).get("Headers", {}).get("Subject", "")).lower()], timeout=20)
    body = mail_body(mails[0]) if mails else ""
    check("an email says the export is ready, linking to Settings, not to the file",
          bool(mails) and "/settings?section=data" in body and "/export/download" not in body, body[:200])

    # The 7-day cleanup: age the export, run the scheduler's command.
    php(f"App\\Models\\UserDataExport::whereKey('{export_id}')->update(['expires_at'=>now()->subMinute()]);echo '@@1';")
    subprocess.run(["docker", "exec", "potatoai_app", "php", "artisan", "exports:prune"], capture_output=True, timeout=60)
    s, b = call("GET", "/user/export/status", tokA)
    s2, b2 = call("GET", "http://localhost:8000" + dpath)
    still = php(f"echo '@@'.json_encode(Illuminate\\Support\\Facades\\Storage::disk('local')->exists('exports/{uidA}/{export_id}.zip'));")
    check("after 7 days the ZIP is deleted: status none, the old link 410 EXPORT_EXPIRED",
          b.get("status") == "none" and s2 == 410 and code_of(b2) == "EXPORT_EXPIRED" and still is False, f"{b.get('status')} {s2} {b2} exists={still}")
    s, b = call("GET", "/user/export", tokA)
    check("deprecated GET /user/export still answers the old synchronous JSON", s == 200 and isinstance(b, dict) and "chats" in b, f"{s}")

    section("§2 delete account")
    tokB, uidB, emailB = fresh_user(balance=100, prefix="p3b")
    B = seed_account_data(tokB, uidB, "bob")
    # Bob's chat refers to one of Alice's stored files: that object must survive her deletion.
    shared_key = A["att_keys"][0]
    php(f"App\\Models\\Message::create(['chat_id'=>'{B['chat']}','role'=>'user','content'=>'cross ref',"
        f"'attachments'=>[['filename'=>'x.txt','mime_type'=>'text/plain','s3_key'=>'{shared_key}']]]);echo '@@1';")
    # A fresh export for Alice, so there is a ZIP to delete with the account.
    php(f"App\\Models\\UserDataExport::where('user_id',{uidA})->delete();echo '@@1';")
    call("POST", "/user/export", tokA)
    wait_until(lambda: call("GET", "/user/export/status", tokA)[1].get("status") == "ready", timeout=120, step=1)

    s, b = call("DELETE", "/user", tokA, body={"password": PASSWORD})
    check("delete without confirmation: 422 VALIDATION_ERROR", s == 422 and code_of(b) == "VALIDATION_ERROR", f"{s} {b}")
    s, b = call("DELETE", "/user", tokA, body={"confirmation": "DELETE", "password": "nope-nope"})
    check("delete with a wrong password: 422 INVALID_PASSWORD", s == 422 and code_of(b) == "INVALID_PASSWORD", f"{s} {b}")
    s, b = call("DELETE", "/user", tokA, body={"confirmation": "DELETE", "password": PASSWORD})
    check("delete with 2FA on and no code: 422 TWO_FACTOR_REQUIRED_FOR_DELETE", s == 422 and code_of(b) == "TWO_FACTOR_REQUIRED_FOR_DELETE", f"{s} {b}")
    s, b = call("DELETE", "/user", tokA, body={"confirmation": "DELETE", "password": PASSWORD, "code": "000002"})
    check("delete with a wrong code: 422 TWO_FACTOR_INVALID_CODE", s == 422 and code_of(b) == "TWO_FACTOR_INVALID_CODE", f"{s} {b}")
    s, b = login(emailA)
    s, b2 = call("POST", "/auth/2fa/challenge", body={"challenge_token": b.get("challenge_token"), "recovery_code": codesA[0]})
    tokA2 = token_of(b2)
    before = {"b_chat": get_chat(tokB, B["chat"])[0], "b_files": s3_keys(f"images/{B['mongo']}/"),
              "b_proj": s3_keys(f"projects/{B['mongo']}/"), "b_avatar": s3_keys(f"avatars/{uidB}/")}
    s, b = call("DELETE", "/user", tokA, body={"confirmation": "DELETE", "password": PASSWORD, "recovery_code": codesA[2]})
    check("delete with password + recovery code: 202 ACCOUNT_DELETION_STARTED", s == 202 and code_of(b) == "ACCOUNT_DELETION_STARTED", f"{s} {b}")
    s1, _ = call("GET", "/auth/me", tokA)
    s2, _ = call("GET", "/auth/me", tokA2)
    check("every token stops working at once (both sessions)", s1 == 401 and s2 == 401, f"{s1} {s2}")

    gone = wait_until(lambda: php(f"echo '@@'.json_encode(!App\\Models\\User::whereKey({uidA})->exists());"), timeout=120, step=2)
    check("the deletion job removes the user row", gone is True)
    left = php(
        f"$m='{A['mongo']}';$id={uidA};$db=Illuminate\\Support\\Facades\\DB::connection('mongodb')->getMongoDB();"
        "$c=[];foreach(['chats','projects','assets','videos','message_attachments','message_feedback','prompts','prompt_library'] as $n){$c[$n]=$db->selectCollection($n)->countDocuments(['user_id'=>$m]);}"
        f"$c['messages']=$db->selectCollection('messages')->countDocuments(['chat_id'=>'{A['chat']}']);"
        "foreach(['user_credits','chat_shares','social_accounts','user_active_sessions','developer_api_keys','message_token_usage','user_data_exports','password_reset_tokens','sessions'] as $t){$c[$t]=Illuminate\\Support\\Facades\\DB::table($t)->where('user_id',$id)->count();}"
        "$c['credit_ledger']=Illuminate\\Support\\Facades\\DB::table('credit_ledger')->where('user_id',$id)->orWhere('mongo_user_id',$m)->count();"
        "$c['personal_access_tokens']=Illuminate\\Support\\Facades\\DB::table('personal_access_tokens')->where('tokenable_id',$id)->where('tokenable_type',(new App\\Models\\User)->getMorphClass())->count();"
        "echo '@@'.json_encode($c);")
    check("zero rows left for the user in Mongo and Postgres", all(v == 0 for v in left.values()), str({k: v for k, v in left.items() if v}))
    files_left = s3_keys(f"images/{A['mongo']}/") + s3_keys(f"projects/{A['mongo']}/") + s3_keys(f"avatars/{uidA}/")
    zips_left = php(f"echo '@@'.json_encode(Illuminate\\Support\\Facades\\Storage::disk('local')->allFiles('exports/{uidA}'));")
    check("zero stored objects left, except the one another user's message still refers to; export ZIPs deleted",
          files_left == [shared_key] and zips_left == [], f"{files_left} zips={zips_left}")
    after = {"b_chat": get_chat(tokB, B["chat"])[0], "b_files": s3_keys(f"images/{B['mongo']}/"),
             "b_proj": s3_keys(f"projects/{B['mongo']}/"), "b_avatar": s3_keys(f"avatars/{uidB}/")}
    check("the other user is untouched (chat readable, every file still there)", before == after and after["b_chat"] == 200
          and len(after["b_files"]) >= 3, f"{before} {after}")
    audit = php(f"$r=App\\Models\\AdminAuditLog::where('action','account_deleted')->where('entity_id',{uidA})->latest('id')->first();"
                "echo '@@'.json_encode($r?->new_values);")
    check("one audit row with counts only (no email, no content)",
          isinstance(audit, dict) and "counts" in audit and emailA not in json.dumps(audit) and "alice" not in json.dumps(audit)
          and "[redacted]" not in json.dumps(audit),
          str(audit)[:300])
    s, b = login(emailA)
    check("sign-in after deletion: the account is gone (401 INVALID_CREDENTIALS)", s == 401 and code_of(b) == "INVALID_CREDENTIALS", f"{s} {b}")

    tokC, uidC, emailC = fresh_user(prefix="p3c")
    php(f"App\\Models\\User::whereKey({uidC})->update(['deletion_requested_at'=>now()]);echo '@@1';")
    s, b = login(emailC)
    check("sign-in while the deletion is still running: 403 ACCOUNT_DELETED", s == 403 and code_of(b) == "ACCOUNT_DELETED", f"{s} {b}")
    s, b = call("GET", "/auth/me", tokC)
    check("a token that slipped through: 403 ACCOUNT_DELETED", s == 403 and code_of(b) == "ACCOUNT_DELETED", f"{s} {b}")
    s, b = login(emailC, password="wrong-wrong")
    check("a wrong password on such an account still says INVALID_CREDENTIALS (no enumeration)", s == 401 and code_of(b) == "INVALID_CREDENTIALS")
    # Phase 4 §8 (updated, not deleted): the subscription columns and the cancel step are
    # gone. The Stripe customer is Cashier's users.stripe_id; deleting it is the only call.
    php(f"App\\Models\\User::whereKey({uidC})->update(['stripe_id'=>'cus_p3{RUN}']);echo '@@1';")
    out = kernel("stripe-delete", uidC)
    check("Stripe (faked): the customer is deleted, then the user row goes",
          out.get("calls") == [["delete_customer", f"cus_p3{RUN}"]] and out.get("user_left") is False, str(out))
    tokD, uidD, emailD = fresh_user(prefix="p3d")
    php(f"App\\Models\\User::whereKey({uidD})->update(['stripe_id'=>'cus_d{RUN}']);echo '@@1';")
    s, b = call("DELETE", "/user", tokD, body={"confirmation": "DELETE", "password": PASSWORD})
    goneD = wait_until(lambda: php(f"echo '@@'.json_encode(!App\\Models\\User::whereKey({uidD})->exists());"), timeout=90, step=2)
    log_tail = subprocess.run(["docker", "exec", "potatoai_app", "sh", "-c",
                               f"grep -h 'Stripe not configured' storage/logs/*.log | grep 'cus_d{RUN}' | tail -2"],
                              capture_output=True, text=True).stdout
    check("without STRIPE_SECRET (localtest) the real closer skips and logs, and the deletion still completes",
          s == 202 and goneD is True and "delete customer" in log_tail, f"{s} gone={goneD} log={log_tail[:200]}")


# ---------------------------------------------------------------------------
# §3 Snapshot share links (A16, F008)

def msgs_of(token, chat_id):
    return (get_chat(token, chat_id)[1] or {}).get("messages") or []


if want("s3"):
    section("§3 share links")
    tok, uid, email = fresh_user(prefix="p3s")
    chat = new_chat(tok, title=f"share {RUN}")
    send(tok, chat, f"[fake:think] first question {RUN}")
    s, b = call("POST", f"/chats/{chat}/share", tok)
    token = (b or {}).get("token")
    check("POST /chats/{id}/share: 200 {token, share_url, created_at, updated_at, message_count}",
          s == 200 and token and b.get("share_url") == f"http://localhost:3000/shared/{token}" and b.get("created_at")
          and b.get("updated_at") and b.get("message_count") == 2, f"{s} {b}")
    first_update = b.get("updated_at")
    s, d = get_chat(tok, chat)
    check("GET /chats/{id} carries share {token, share_url, updated_at}",
          (d.get("share") or {}).get("token") == token and d["share"].get("share_url") == b.get("share_url")
          and d["share"].get("updated_at") == first_update and d.get("share_token") == token, str(d.get("share")))

    s, pub, hdrs = call("GET", f"/shared/{token}", raw=True)
    pub = json.loads(pub)
    m0 = (pub.get("messages") or [{}])[0]
    check("public view: 200, X-Robots-Tag noindex, the two messages", s == 200 and "noindex" in hdrs.get("X-Robots-Tag", "")
          and len(pub.get("messages", [])) == 2 and pub.get("message_count") == 2, f"{s} {hdrs.get('X-Robots-Tag')} {str(pub)[:200]}")
    allowed = {"id", "role", "content", "model", "model_name", "sources", "artifacts", "created_at", "attachments"}
    reply = next((m for m in pub["messages"] if m.get("role") == "assistant"), {})
    check("public messages carry only id, role, content, model, model_name, sources, artifacts, created_at, attachments "
          "(no thinking, no costs)", all(set(m) <= allowed for m in pub["messages"]) and reply.get("model") and "model_name" in reply,
          str([sorted(m) for m in pub["messages"]]))

    send(tok, chat, f"second question {RUN}")
    s, pub = call("GET", f"/shared/{token}")
    check("messages sent after the snapshot are not shown", len(pub.get("messages", [])) == 2, str(len(pub.get("messages", []))))
    upload(f"/chats/{chat}/messages", tok, {"content": f"with a file {RUN}"},
           [("files[]", "private-notes.txt", "text/plain", b"do not leak me")], accept="text/event-stream")
    # A reply still streaming and a failed one exist in the chat at snapshot time: never shown.
    php(f"App\\Models\\Message::create(['chat_id'=>'{chat}','role'=>'assistant','content'=>'half writ','status'=>'streaming']);"
        f"App\\Models\\Message::create(['chat_id'=>'{chat}','role'=>'assistant','content'=>'broken','status'=>'error','error_code'=>'PROVIDER_ERROR']);echo '@@1';")
    time.sleep(0.05)
    s, b = call("POST", f"/chats/{chat}/share", tok)
    check("POST again updates the snapshot: same token, later updated_at, message_count counts only finished replies",
          s == 200 and b.get("token") == token and b.get("updated_at") > first_update and b.get("message_count") == 6, f"{s} {b}")
    s, pub = call("GET", f"/shared/{token}")
    contents = [m.get("content") for m in pub.get("messages", [])]
    check("the public view now shows 6 messages, without the streaming or failed reply",
          len(contents) == 6 and "half writ" not in contents and "broken" not in contents, str(contents)[:300])
    att = next((m.get("attachments") for m in pub.get("messages", []) if m.get("attachments")), None)
    check("user attachments: name and type only, never a file URL",
          att == [{"name": "private-notes.txt", "type": "text/plain"}] and "/input/" not in json.dumps(pub) and "s3_key" not in json.dumps(pub) and "http" not in json.dumps(pub["messages"]), str(att))
    s, b = call("GET", f"/chats/{chat}/share", tok)
    check("deprecated GET /chats/{id}/share is an alias of POST (same token)", s == 200 and b.get("token") == token, f"{s} {b}")

    s, b = call("DELETE", f"/chats/{chat}/share", tok)
    check("DELETE /chats/{id}/share: 200 {revoked: true}", s == 200 and b.get("revoked") is True, f"{s} {b}")
    s, b, hdrs = call("GET", f"/shared/{token}", raw=True)
    b = json.loads(b)
    check("a stopped link: 410 SHARE_REVOKED (noindex too)", s == 410 and code_of(b) == "SHARE_REVOKED" and "noindex" in hdrs.get("X-Robots-Tag", ""), f"{s} {b}")
    s, d = get_chat(tok, chat)
    check("GET /chats/{id} share is null after stopping", d.get("share") is None, str(d.get("share")))
    s, b = call("POST", f"/chats/{chat}/share", tok)
    check("sharing again makes a new token", s == 200 and b.get("token") and b.get("token") != token)
    s, b = call("GET", f"/shared/nope{RUN}")
    check("an unknown token: 404 SHARE_NOT_FOUND", s == 404 and code_of(b) == "SHARE_NOT_FOUND", f"{s} {b}")
    tok2, _, _ = fresh_user(prefix="p3s2")
    s, b = call("POST", f"/chats/{chat}/share", tok2)
    check("sharing someone else's chat: 404 NOT_FOUND", s == 404 and code_of(b) == "NOT_FOUND", f"{s} {b}")
    gone_chat = new_chat(tok, title="to delete")
    send(tok, gone_chat, "bye")
    s, b = call("POST", f"/chats/{gone_chat}/share", tok)
    t3 = b.get("token")
    call("DELETE", f"/chats/{gone_chat}", tok)
    s, b = call("GET", f"/shared/{t3}")
    check("the link of a deleted chat: 404 SHARE_NOT_FOUND", s == 404 and code_of(b) == "SHARE_NOT_FOUND", f"{s} {b}")
    nulls = php("echo '@@'.Illuminate\\Support\\Facades\\DB::table('chat_shares')->whereNull('snapshot_at')->count();")
    check("migration: every existing share has snapshot_at (= created_at for old rows)", nulls == 0, str(nulls))


# ---------------------------------------------------------------------------
# §4 Move a chat into a project (F010)

if want("s4"):
    section("§4 move to project")
    tokX, uidX, _ = fresh_user(prefix="p3m")
    tokY, uidY, _ = fresh_user(prefix="p3n")
    s, px = call("POST", "/projects", tokX, body={"name": f"mine {RUN}"})
    s, py = call("POST", "/projects", tokY, body={"name": f"theirs {RUN}"})
    px, py = px.get("id") or px.get("_id"), py.get("id") or py.get("_id")
    chat = new_chat(tokX, title=f"move {RUN}")

    def project_count(tok, pid):
        s, b = call("GET", f"/projects/{pid}", tok)
        return (b or {}).get("chat_count")

    y_before = project_count(tokY, py)
    s, b = call("PATCH", f"/chats/{chat}/move", tokX, body={"project_id": py})
    check("moving into another user's project: 404 PROJECT_NOT_FOUND", s == 404 and code_of(b) == "PROJECT_NOT_FOUND", f"{s} {b}")
    check("... and nothing changed (chat not moved, their counter untouched)",
          get_chat(tokX, chat)[1].get("project_id") is None and project_count(tokY, py) == y_before)
    s, b = call("PATCH", f"/chats/{chat}/move", tokX, body={"project_id": "not-an-id"})
    check("a malformed project id: 404 PROJECT_NOT_FOUND", s == 404 and code_of(b) == "PROJECT_NOT_FOUND", f"{s} {b}")
    s, b = call("PATCH", f"/chats/{chat}/move", tokX, body={"project_id": px})
    check("moving into my project: 200 with the updated chat", s == 200 and b.get("id") == chat and b.get("project_id") == px
          and "title" in b and "message_count" in b, f"{s} {b}")
    check("the project counts the chat", project_count(tokX, px) == 1, str(project_count(tokX, px)))
    call("PATCH", f"/chats/{chat}/move", tokX, body={"project_id": px})
    check("moving to the same project again does not double count", project_count(tokX, px) == 1)
    s, b = call("PATCH", f"/chats/{chat}/move", tokX, body={"project_id": None})
    check("project_id null removes it from the project", s == 200 and b.get("project_id") is None and project_count(tokX, px) == 0, f"{s} {b}")
    s, b = call("PATCH", f"/chats/{chat}/move", tokY, body={"project_id": py})
    check("moving someone else's chat: 404 NOT_FOUND", s == 404 and code_of(b) == "NOT_FOUND", f"{s} {b}")
    s, b = call("POST", "/chats", tokX, body={"title": "sneaky", "project_id": py})
    check("creating a chat in another user's project: 404 PROJECT_NOT_FOUND", s == 404 and code_of(b) == "PROJECT_NOT_FOUND"
          and project_count(tokY, py) == y_before, f"{s} {b}")
    s, b = call("POST", "/chats", tokX, body={"title": "fine", "project_id": px})
    check("creating a chat in my project still works", s == 201 and b.get("project_id") == px, f"{s} {b}")


# ---------------------------------------------------------------------------
# §5 Branch / edit into a new chat (F006)

if want("s5"):
    section("§5 branch and edit")
    tok, uid, _ = fresh_user(balance=300, prefix="p3br")
    s, proj = call("POST", "/projects", tok, body={"name": f"branch proj {RUN}"})
    pid = proj.get("id") or proj.get("_id")
    chat = new_chat(tok, title=f"Potato talk {RUN}", project_id=pid)
    send(tok, chat, f"[fake:think] u1 {RUN}")
    upload(f"/chats/{chat}/messages", tok, {"content": f"u2 {RUN}"},
           [("files[]", "branch-notes.txt", "text/plain", f"branch file {RUN}".encode())], accept="text/event-stream")
    send(tok, chat, f"u3 {RUN}")
    src = msgs_of(tok, chat)
    roles = [m["role"] for m in src]
    check("source chat: 6 messages u,a,u,a,u,a", roles == ["user", "assistant"] * 3, str(roles))
    att_key = php(f"echo '@@'.json_encode(App\\Models\\MessageAttachment::where('chat_id','{chat}')->value('s3_key'));")
    bal0 = float(call("GET", "/auth/credits", tok)[1]["credits"])
    proj_count0 = call("GET", f"/projects/{pid}", tok)[1].get("chat_count")

    s, b = call("POST", f"/chats/{chat}/branch", tok, body={"from_message_id": src[3]["id"], "mode": "branch"})
    bchat = (b or {}).get("chat") or {}
    check("branch from the 2nd reply: 201 {chat, messages_copied: 4}",
          s == 201 and b.get("messages_copied") == 4 and bchat.get("id") and bchat["id"] != chat, f"{s} {str(b)[:300]}")
    check("the new chat: '<title> (branch)', same model and project, branched_from {chat_id, message_id}",
          bchat.get("title") == f"Potato talk {RUN} (branch)" and bchat.get("project_id") == pid and bchat.get("model") == get_chat(tok, chat)[1].get("model")
          and bchat.get("branched_from") == {"chat_id": chat, "message_id": src[3]["id"]}, str(bchat))
    copy = msgs_of(tok, bchat["id"])
    same = all(c["role"] == o["role"] and c["content"] == o["content"] and c["created_at"] == o["created_at"]
               and c.get("thinking_content") == o.get("thinking_content") and c.get("model") == o.get("model")
               and c.get("status") == o.get("status") and c["id"] != o["id"] for c, o in zip(copy, src[:4]))
    check("copies keep role, content, thinking, model, status and created_at (new ids)", len(copy) == 4 and same,
          str([(c['role'], c['content'][:20]) for c in copy]))
    check("the copied attachment keeps its name", any(a.get("filename") == "branch-notes.txt" for m in copy for a in m.get("attachments", [])))
    check("no credits charged for the copy", abs(float(call("GET", "/auth/credits", tok)[1]["credits"]) - bal0) < 1e-9)
    check("the project counts the new chat", call("GET", f"/projects/{pid}", tok)[1].get("chat_count") == proj_count0 + 1)

    s, b = call("POST", f"/chats/{chat}/branch", tok, body={"from_message_id": src[4]["id"], "mode": "edit"})
    echat = (b or {}).get("chat") or {}
    ecopy = msgs_of(tok, echat.get("id", "x")) if s == 201 else []
    check("edit from the 3rd user message: copies the 4 messages before it", s == 201 and b.get("messages_copied") == 4
          and [m["content"] for m in ecopy] == [m["content"] for m in src[:4]], f"{s} {str(b)[:200]}")
    st, events, body = send(tok, echat["id"], f"u3 edited {RUN}")
    done = next((e for e in events if e.get("type") == "done"), None)
    check("the client then sends the edited text with the normal send: streams and bills as usual",
          st == 200 and done is not None and float(call("GET", "/auth/credits", tok)[1]["credits"]) < bal0, f"{st} {body}")
    s, b = call("POST", f"/chats/{chat}/branch", tok, body={"from_message_id": src[0]["id"], "mode": "edit"})
    check("edit from the first message: a new empty chat (0 copied)", s == 201 and b.get("messages_copied") == 0, f"{s} {b}")
    s, b = call("POST", f"/chats/{chat}/branch", tok, body={"from_message_id": src[1]["id"], "mode": "edit"})
    check("edit from a reply: 422 BRANCH_INVALID_MESSAGE", s == 422 and code_of(b) == "BRANCH_INVALID_MESSAGE", f"{s} {b}")
    streaming_id = php(f"$m=App\\Models\\Message::create(['chat_id'=>'{chat}','role'=>'assistant','content'=>'still going','status'=>'streaming']);echo '@@'.json_encode((string)$m->_id);")
    s, b = call("POST", f"/chats/{chat}/branch", tok, body={"from_message_id": streaming_id, "mode": "branch"})
    check("branch from a reply still streaming: 422 BRANCH_INVALID_MESSAGE", s == 422 and code_of(b) == "BRANCH_INVALID_MESSAGE", f"{s} {b}")
    php(f"App\\Models\\Message::create(['chat_id'=>'{chat}','role'=>'user','content'=>'after streaming {RUN}']);echo '@@1';")
    last = msgs_of(tok, chat)[-1]
    s, b = call("POST", f"/chats/{chat}/branch", tok, body={"from_message_id": last["id"], "mode": "branch"})
    lcopy = msgs_of(tok, b["chat"]["id"]) if s == 201 else []
    check("a reply still streaming is never copied", s == 201 and "still going" not in [m["content"] for m in lcopy]
          and b.get("messages_copied") == 7, f"{s} copied={b.get('messages_copied')}")
    tok2, _, _ = fresh_user(prefix="p3br2")
    s, b = call("POST", f"/chats/{chat}/branch", tok2, body={"from_message_id": src[1]["id"], "mode": "branch"})
    check("someone else's chat: 404 NOT_FOUND", s == 404 and code_of(b) == "NOT_FOUND", f"{s} {b}")
    other = new_chat(tok, title="other")
    s, b = call("POST", f"/chats/{other}/branch", tok, body={"from_message_id": src[1]["id"], "mode": "branch"})
    check("a message from another chat: 404 NOT_FOUND", s == 404 and code_of(b) == "NOT_FOUND", f"{s} {b}")
    s, b = call("POST", f"/chats/{chat}/branch", tok, body={"from_message_id": src[1]["id"], "mode": "fork"})
    check("an unknown mode: 422 VALIDATION_ERROR", s == 422 and code_of(b) == "VALIDATION_ERROR", f"{s} {b}")

    # Shared files: the copies point at the same object. Deleting the source keeps it while
    # any branch still refers to it; deleting the last referrer deletes it.
    s, _ = call("DELETE", f"/chats/{chat}", tok)
    time.sleep(4)
    check("deleting the source chat keeps a file a branch still uses", att_key in s3_keys(f"images/{uid}/{chat}/"), att_key)
    referrers = php(f"echo '@@'.json_encode(App\\Models\\Message::where('attachments.s3_key','{att_key}')->pluck('chat_id')->unique()->values()->all());")
    for c in referrers:
        call("DELETE", f"/chats/{c}", tok)
    gone = wait_until(lambda: att_key not in s3_keys(f"images/{uid}/{chat}/"), timeout=30, step=2)
    check("deleting the last chat that uses it deletes the file", gone is True, f"referrers={referrers}")

    # The regenerate (in-place edit) drops later messages: a file a branch copy still uses survives.
    c2 = new_chat(tok, title=f"regen {RUN}")
    send(tok, c2, f"r1 {RUN}")
    upload(f"/chats/{c2}/messages", tok, {"content": f"r2 {RUN}"},
           [("files[]", "regen-notes.txt", "text/plain", f"regen file {RUN}".encode())], accept="text/event-stream")
    m2 = msgs_of(tok, c2)
    key2 = php(f"echo '@@'.json_encode(App\\Models\\MessageAttachment::where('chat_id','{c2}')->value('s3_key'));")
    s, b = call("POST", f"/chats/{c2}/branch", tok, body={"from_message_id": m2[-1]["id"], "mode": "branch"})
    copy2 = b["chat"]["id"]
    conn = http.client.HTTPConnection("localhost", 8000, timeout=90)
    conn.request("PATCH", f"/api/chats/{c2}/messages/{m2[0]['id']}", body=json.dumps({"content": f"r1 edited {RUN}"}),
                 headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json", "Accept": "text/event-stream",
                          "X-Forwarded-For": rand_ip()})
    r = conn.getresponse()
    r.read()
    conn.close()
    time.sleep(4)
    check("a regenerate that drops a message keeps the file a branch copy still uses",
          r.status == 200 and len(msgs_of(tok, c2)) == 2 and key2 in s3_keys(f"images/{uid}/{c2}/"), f"{r.status} {key2}")
    call("DELETE", f"/chats/{copy2}", tok)
    gone2 = wait_until(lambda: key2 not in s3_keys(f"images/{uid}/{c2}/"), timeout=30, step=2)
    check("... and deleting that copy then deletes it", gone2 is True)


# ---------------------------------------------------------------------------
# §6 Your data: processors + OpenRouter data_collection (G04)

if want("s6"):
    section("§6 privacy processors")
    s, b, hdrs = call("GET", "/privacy/processors", raw=True)
    b = json.loads(b)
    names = [p.get("name") for p in b.get("processors", [])]
    check("GET /privacy/processors is public: {processors, ai_providers, training_opt_out}",
          s == 200 and isinstance(b.get("processors"), list) and isinstance(b.get("ai_providers"), list) and "training_opt_out" in b, f"{s} {str(b)[:200]}")
    check("every processor has name, purpose, data", all(p.get("name") and p.get("purpose") and p.get("data") for p in b["processors"]))
    check("processors come from config: OpenRouter, Serper, S3 and the mail sender here; no Stripe (STRIPE_SECRET empty)",
          "OpenRouter" in names and any("Serper" in n for n in names) and any("S3" in n for n in names)
          and any("mailhog" in n.lower() for n in names) and not any("Stripe" in n for n in names), str(names))
    active = php("echo '@@'.json_encode(App\\Models\\AiModel::where('is_active',true)->distinct()->pluck('provider')->sort()->values()->all());")
    check("ai_providers come from the enabled ai_models", sorted(p["provider"] for p in b["ai_providers"]) == active
          and all(p.get("models") for p in b["ai_providers"]), f"{[p['provider'] for p in b['ai_providers']]} vs {active}")
    check("training_opt_out true with the default OPENROUTER_DATA_COLLECTION", b.get("training_opt_out") is True)

    tok, uid, _ = fresh_user(prefix="p3p")
    chat = new_chat(tok, title=f"privacy {RUN}")
    t0 = time.time()
    st, events, _ = send(tok, chat, f"[fake:search] what is new with potatoes {RUN}")
    calls = [c for c in fake_calls() if c.get("ts", 0) >= t0 - 1 and c.get("mode") != "serper"]
    modes = sorted(set(c.get("mode") for c in calls))
    check("every OpenRouter request carries provider.data_collection = deny (chat, classifiers, title)",
          calls and all((c.get("provider") or {}).get("data_collection") == "deny" for c in calls) and "chat" in modes,
          f"modes={modes} providers={[c.get('provider') for c in calls][:6]}")
    t1 = time.time()
    php("try{app(App\\Services\\Media\\ImageGenerationService::class)->generateImageViaOpenRouter(['prompt'=>'a potato']);}catch(\\Throwable $e){}echo '@@1';")
    icalls = [c for c in fake_calls() if c.get("ts", 0) >= t1 - 1 and c.get("mode") == "image"]
    check("image generation through OpenRouter carries it too", icalls and all((c.get("provider") or {}).get("data_collection") == "deny" for c in icalls),
          str(icalls)[:200])


# ---------------------------------------------------------------------------
print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
