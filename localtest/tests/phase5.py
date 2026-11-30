"""Phase 5 checks (replica U13 done.credits_deducted, U10 Auto tip flag, U09 pinned prompts, F025 public
status page, A19 Auto pricing visibility) against the LOCALTEST stack only.

Run after `localtest/up.ps1`:  python -I phase5.py            (all sections)
                               python -I phase5.py s1 s7     (only those sections)
Stdlib only. Refuses to run against anything but localhost.

Contract: replica/contracts/phase5.md (sections 1, 2, 4, 7, 8 and "Backend notes").
Filament pages are rendered through Laravel's real HTTP kernel and Livewire inside the app
container (phase5_kernel.php, mounted at /localtest/tests/).
"""
import hashlib
import hmac
import http.client
import json
import random
import re
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib
from datetime import datetime, timedelta, timezone

API = "http://localhost:8000/api"
for _u in (API,):
    if urllib.parse.urlparse(_u).hostname not in ("localhost", "127.0.0.1"):
        sys.exit(f"phase5.py only runs against the local stack, refusing {_u}")

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

PASSWORD = "Admin@321"
RUN = uuid.uuid4().hex[:8]
WEBHOOK_SECRET = "whsec_localtest_phase4_only"
MANUAL_MODEL = "claude-sonnet-4-6"
results = []
ONLY = set(a.lower() for a in sys.argv[1:])


def want(section_id):
    return not ONLY or section_id in ONLY


# ---------------------------------------------------------------------------
# Helpers (same shape as phase4.py)

def check(name, ok, detail=""):
    results.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + (f"  -- {detail}" if detail and not ok else ""), flush=True)


def section(title):
    print(f"\n== {title}", flush=True)


def rand_ip(prefix="203.0.113"):
    return f"{prefix}.{random.randint(1, 254)}"


def call(method, path, token=None, body=None, ip=None, headers=None, timeout=60, raw_body=None, with_headers=False):
    url = path if path.startswith("http") else API + path
    data = None
    h = {"Accept": "application/json"}
    if raw_body is not None:
        data = raw_body
    elif body is not None:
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
    text = payload.decode(errors="replace")
    try:
        parsed = json.loads(text) if text else None
    except ValueError:
        parsed = text
    return (status, parsed, hdrs, text) if with_headers else (status, parsed)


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


def artisan(*args, timeout=180):
    out = subprocess.run(["docker", "exec", "potatoai_app", "php", "artisan"] + list(args),
                         capture_output=True, text=True, timeout=timeout)
    return out.returncode, out.stdout + out.stderr


def kernel(*args):
    return docker_php(["/localtest/tests/phase5_kernel.php"] + [str(a) for a in args])


def fresh_user(balance=100, verified=True, prefix="p5"):
    """Registered through the API, then verified and funded directly. Returns (token, uid, email, mongo_id)."""
    email = f"{prefix}-{uuid.uuid4().hex[:10]}@localtest.dev"
    s, b = call("POST", "/auth/users/register",
                body={"email": email, "password": PASSWORD, "password_confirmation": PASSWORD, "name": "Phase 5"})
    uid = (b.get("user") or {}).get("id") if isinstance(b, dict) else None
    if s != 201 or not uid:
        raise RuntimeError(f"register failed: {s} {str(b)[:200]}")
    info = php(f"$u=App\\Models\\User::find({uid});"
               + ("$u->email_verified_at=now();$u->save();" if verified else "")
               + f"App\\Models\\UserCredit::updateOrCreate(['user_id'=>{uid}],['balance'=>{balance}]);"
               + "echo '@@'.json_encode(['mongo'=>$u->mongoId()]);")
    return token_of(b), uid, email, info["mongo"], b


def new_chat(token, title="phase5"):
    s, b = call("POST", "/chats", token, body={"title": title})
    return (b.get("id") or b.get("_id")) if isinstance(b, dict) else None


def get_chat(token, chat_id):
    return call("GET", f"/chats/{chat_id}?limit=200", token)


def message_of(token, chat_id, mid):
    _, d = get_chat(token, chat_id)
    return next((m for m in (d or {}).get("messages", []) if m.get("id") == mid), None)


def multipart(fields, files=()):
    boundary = "----p5" + uuid.uuid4().hex
    out = b""
    for k, v in fields.items():
        out += f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode()
    for name, filename, mime, data in files:
        out += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"; filename=\"{filename}\"\r\n"
                f"Content-Type: {mime}\r\n\r\n").encode() + data + b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return out, f"multipart/form-data; boundary={boundary}"


def stream(token, path, method="POST", payload=None, files=(), timeout=120):
    """One SSE request read to the end. Returns (status, events, error_body)."""
    conn = http.client.HTTPConnection("localhost", 8000, timeout=timeout)
    headers = {"Accept": "text/event-stream", "Authorization": "Bearer " + token, "X-Forwarded-For": rand_ip()}
    if files:
        fields = {k: ("1" if v is True else str(v)) for k, v in (payload or {}).items()}
        body, ctype = multipart(fields, files)
    else:
        body, ctype = json.dumps(payload or {}), "application/json"
    headers["Content-Type"] = ctype
    conn.request(method, "/api" + path, body=body, headers=headers)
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


def send(token, chat_id, content, **extra):
    files = extra.pop("files", ())
    return stream(token, f"/chats/{chat_id}/messages", payload={"content": content, **extra}, files=files)


def done_of(events):
    return next((e for e in events if e.get("type") == "done"), None)


def wait_until(fn, timeout=30, step=0.5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        v = fn()
        if v:
            return v
        time.sleep(step)
    return None


def tiny_png():
    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    raw = (b"\x00" + bytes((40, 120, 200)) * 16) * 16
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 16, 16, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def billing_of(uid, mid):
    """The three stored copies of one reply's charge: message, message_token_usage, ledger."""
    return php("$m=App\\Models\\Message::find('" + mid + "');"
               f"$u=App\\Models\\MessageTokenUsage::where('message_mongo_id','{mid}')->first();"
               f"$l=App\\Models\\CreditLedger::where('user_id',{uid})->where('metadata->message_id','{mid}')->get();"
               "echo '@@'.json_encode(['message'=>$m?->credits_deducted,'usage'=>$u?(float)$u->credits_deducted:null,"
               "'multiplier'=>$u?(float)$u->credit_multiplier:null,"
               "'ledger'=>$l->map(fn($r)=>(float)$r->amount_decimal)->all(),'reasons'=>$l->pluck('reason')->all()]);")


def same(a, b):
    return a is not None and b is not None and abs(float(a) - float(b)) < 1e-9


# ===========================================================================
# §1 done.credits_deducted on every turn type (U13)

if want("s1"):
    section("§1 done.credits_deducted = stored message = ledger (text, regenerate, durable, Auto, image edit)")
    tok, uid, email, mongo, _ = fresh_user(500)
    chat = new_chat(tok)

    st, ev, err = send(tok, chat, f"hello there {RUN}", model=MANUAL_MODEL)
    d = done_of(ev) or {}
    b = billing_of(uid, d.get("message_id", "x")) if d else {}
    m = message_of(tok, chat, d.get("message_id")) or {}
    check("text: done.credits_deducted > 0", st == 200 and (d.get("credits_deducted") or 0) > 0, f"{st} {d} {err}")
    check("text: GET /chats/{id} message credits_deducted equals done", same(m.get("credits_deducted"), d.get("credits_deducted")), f"{m.get('credits_deducted')} vs {d.get('credits_deducted')}")
    check("text: message_token_usage and the ledger row (metadata.message_id) equal done",
          same(b.get("usage"), d.get("credits_deducted")) and b.get("ledger") and same(-b["ledger"][0], d.get("credits_deducted"))
          and len(b["ledger"]) == 1 and b.get("reasons") == ["chat_message"], str(b))
    check("text: at most 4 decimals", round(d.get("credits_deducted", 0), 4) == d.get("credits_deducted"), str(d.get("credits_deducted")))

    # Regenerate: PATCH on the user message.
    _, det = get_chat(tok, chat)
    user_msg = next(x for x in det["messages"] if x["role"] == "user")
    st, ev, err = stream(tok, f"/chats/{chat}/messages/{user_msg['id']}", method="PATCH",
                         payload={"content": f"hello again {RUN}", "model": MANUAL_MODEL})
    d = done_of(ev) or {}
    b = billing_of(uid, d.get("message_id", "x")) if d else {}
    m = message_of(tok, chat, d.get("message_id")) or {}
    check("regenerate: done.credits_deducted > 0 and equal to the stored message",
          st == 200 and (d.get("credits_deducted") or 0) > 0 and same(m.get("credits_deducted"), d.get("credits_deducted")), f"{st} {d} {m.get('credits_deducted')} {err}")
    check("regenerate: equal to usage and ledger", same(b.get("usage"), d.get("credits_deducted")) and b.get("ledger")
          and same(-b["ledger"][0], d.get("credits_deducted")), str(b))

    # Durable runner.
    st, ev, err = send(tok, chat, f"durable question {RUN}", model=MANUAL_MODEL, durable=True)
    d = done_of(ev) or {}
    b = billing_of(uid, d.get("message_id", "x")) if d else {}
    m = message_of(tok, chat, d.get("message_id")) or {}
    check("durable: done.credits_deducted > 0, equal to stored message, usage and ledger",
          st == 200 and (d.get("credits_deducted") or 0) > 0 and same(m.get("credits_deducted"), d.get("credits_deducted"))
          and same(b.get("usage"), d.get("credits_deducted")) and b.get("ledger") and same(-b["ledger"][0], d.get("credits_deducted")),
          f"{st} {d.get('credits_deducted')} {m.get('credits_deducted')} {b} {err}")

    # Auto: billed after the multiplier.
    mult = php("echo '@@'.json_encode((float) App\\Models\\AutoRoutingConfig::first()->auto_credit_multiplier);")
    st, ev, err = send(tok, chat, f"what is the capital of France {RUN}", model="auto")
    d = done_of(ev) or {}
    b = billing_of(uid, d.get("message_id", "x")) if d else {}
    m = message_of(tok, chat, d.get("message_id")) or {}
    check("Auto: done.credits_deducted equals stored message, usage and ledger (reason chat_message_auto)",
          st == 200 and d.get("routed_from") == "auto" and (d.get("credits_deducted") or 0) > 0
          and same(m.get("credits_deducted"), d.get("credits_deducted")) and same(b.get("usage"), d.get("credits_deducted"))
          and b.get("ledger") and same(-b["ledger"][0], d.get("credits_deducted")) and b.get("reasons") == ["chat_message_auto"],
          f"{st} {d} {b} {err}")
    check(f"Auto: billed at the multiplier ({mult}), recorded on the usage row", same(b.get("multiplier"), mult), str(b))

    # Image edit (fixed price, reserved up front, job on the queue). Run twice for real:
    #  (a) the catalogue's edit model moved to localtest-or-edit (served by the fake AI): succeeds;
    #  (b) the default gemini edit model, which has no fake here: fails and refunds.
    def image_edit_turn():
        bal_a = php(f"echo '@@'.json_encode((float) App\\Models\\UserCredit::where('user_id',{uid})->value('balance'));")
        st_, ev_, err_ = send(tok, chat, "make the background blue", model=MANUAL_MODEL,
                              files=[("files[]", "e.png", "image/png", tiny_png())])
        d_ = done_of(ev_) or {}
        asset_ = d_.get("image_asset_id") or "none"
        fin = wait_until(lambda: (lambda a: a if a.get("status") in ("done", "failed") else None)(
            php(f"echo '@@'.json_encode(App\\Models\\Asset::find('{asset_}')?->only(['status']) ?? ['status'=>'gone']);")), 60, 1)
        m_ = message_of(tok, chat, d_.get("message_id")) or {}
        led_ = php(f"echo '@@'.json_encode(App\\Models\\CreditLedger::where('user_id',{uid})->where('metadata->asset_id','{asset_}')"
                   "->orderBy('id')->get()->map(fn($r)=>['amount'=>(float)$r->amount_decimal,'reason'=>$r->reason,'type'=>$r->type])->all());")
        bal_b = php(f"echo '@@'.json_encode((float) App\\Models\\UserCredit::where('user_id',{uid})->value('balance'));")
        return st_, d_, err_, fin, m_, led_, bal_a, bal_b

    php("App\\Models\\AiModel::where('slug','localtest-or-edit')->update(['sort_order'=>1]);echo '@@1';")
    try:
        st, d, err, fin, m, led, bal0, bal1 = image_edit_turn()
    finally:
        php("App\\Models\\AiModel::where('slug','localtest-or-edit')->update(['sort_order'=>999]);echo '@@1';")
    charge = d.get("credits_deducted") or 0
    check("image edit: done.credits_deducted = the image price (> 0) = the image_edit ledger deduction",
          st == 200 and charge > 0 and led and led[0]["reason"] == "image_edit" and same(-led[0]["amount"], charge), f"{st} {d} {led} {err}")
    check("image edit, job succeeded: stored message credits_deducted = done (set when the reply is created); balance dropped by it",
          fin and fin["status"] == "done" and same(m.get("credits_deducted"), charge) and len(led) == 1
          and abs((bal0 - bal1) - charge) < 1e-6, f"{fin} {m.get('credits_deducted')} {led} {bal0} {bal1}")

    st, d, err, fin, m, led, bal0, bal1 = image_edit_turn()
    charge = d.get("credits_deducted") or 0
    check("image edit, job failed: done carried the price, refunded once, stored credits_deducted now 0, balance restored",
          st == 200 and charge > 0 and fin and fin["status"] == "failed" and same(m.get("credits_deducted"), 0)
          and [x["type"] for x in led] == ["deduction", "refund"] and same(led[1]["amount"], charge) and abs(bal0 - bal1) < 1e-6,
          f"{fin} {d.get('credits_deducted')} {m.get('credits_deducted')} {led} {bal0} {bal1}")

    # House-cost turns are 0 (summary card): stored 0, not null.
    s, ses = call("POST", f"/chats/{chat}/continue-summary", tok)
    new_id = ((ses or {}).get("chat") or {}).get("id") if isinstance(ses, dict) else None
    if new_id:
        _, nd = get_chat(tok, new_id)
        card = next((x for x in nd.get("messages", []) if x.get("role") == "assistant"), {})
        check("summary card (house cost): stored credits_deducted is 0, not null", card.get("credits_deducted") == 0, str(card.get("credits_deducted")))
    else:
        check("summary card (house cost): continue-summary answered", False, f"{s} {ses}")


# ===========================================================================
# §2 Auto tip seen flag (U10)

if want("s2"):
    section("§2 users.auto_tip_seen_at + POST /user/auto-tip-seen")
    tok, uid, email, mongo, reg = fresh_user()
    check("register body: user.auto_tip_seen_at present and null", "auto_tip_seen_at" in (reg.get("user") or {})
          and reg["user"]["auto_tip_seen_at"] is None, str(reg.get("user"))[:300])
    s, b = call("GET", "/user/settings", tok)
    check("GET /user/settings: auto_tip_seen_at null for a new user", s == 200 and "auto_tip_seen_at" in b and b["auto_tip_seen_at"] is None, str(b)[:200])
    s, b, h, text = call("POST", "/user/auto-tip-seen", tok, with_headers=True)
    check("POST /user/auto-tip-seen -> 204, empty body", s == 204 and text == "", f"{s} {text!r}")
    s, b = call("GET", "/user/settings", tok)
    first = b.get("auto_tip_seen_at")
    check("GET /user/settings: auto_tip_seen_at now an ISO-8601 time", s == 200 and isinstance(first, str)
          and datetime.fromisoformat(first.replace("Z", "+00:00")).tzinfo is not None, str(first))
    time.sleep(1.2)
    s, b, h, text = call("POST", "/user/auto-tip-seen", tok, with_headers=True)
    s2, b2 = call("GET", "/user/settings", tok)
    check("second POST: 204 again and the first time is kept (idempotent)", s == 204 and b2.get("auto_tip_seen_at") == first, f"{s} {b2.get('auto_tip_seen_at')} {first}")
    s, b = call("GET", "/auth/me", tok)
    check("GET /auth/me: auto_tip_seen_at returned", s == 200 and b.get("auto_tip_seen_at") == first, str(b.get("auto_tip_seen_at")))
    s, b = call("POST", "/auth/login", body={"email": email, "password": PASSWORD})
    check("login body: user.auto_tip_seen_at returned (seen on any device)", s == 200 and (b.get("user") or {}).get("auto_tip_seen_at") == first,
          f"{s} {str(b.get('user'))[:200] if isinstance(b, dict) else b}")
    s, b = call("POST", "/user/auto-tip-seen")
    check("POST without a token -> 401 UNAUTHENTICATED", s == 401 and code_of(b) == "UNAUTHENTICATED", f"{s} {b}")
    tok2, *_ = fresh_user()
    s, b = call("GET", "/user/settings", tok2)
    check("another user is unaffected (still null)", b.get("auto_tip_seen_at") is None, str(b.get("auto_tip_seen_at")))


# ===========================================================================
# §4 Pinned prompts (U09)

if want("s4"):
    section("§4 GET /prompts?pinned=1&limit=4")
    tok, uid, *_ = fresh_user()
    other, *_ = fresh_user()
    ids = []
    for i in range(6):
        s, b = call("POST", "/prompts", tok, body={"title": f"T{i} {RUN}", "content": f"Body {i}", "is_pinned": i != 2})
        ids.append(b.get("id"))
        time.sleep(0.05)
    call("POST", "/prompts", other, body={"title": "not mine", "content": "x", "is_pinned": True})
    # Re-pin T0 last, so it is the most recently updated pinned prompt.
    call("PATCH", f"/prompts/{ids[0]}/pin", tok)
    call("PATCH", f"/prompts/{ids[0]}/pin", tok)
    s, b = call("GET", "/prompts?pinned=1&limit=4", tok)
    data = (b or {}).get("data", []) if isinstance(b, dict) else []
    titles = [p["title"].split()[0] for p in data]
    check("pinned=1&limit=4: 200, 4 items, all pinned", s == 200 and len(data) == 4 and all(p["is_pinned"] for p in data), f"{s} {titles}")
    check("pinned only, most recently updated first (T0 re-pinned last, then T5, T4, T3)", titles == ["T0", "T5", "T4", "T3"], str(titles))
    check("items keep the existing shape (id, title, content, category, is_pinned, use_count)",
          data and set(data[0]) == {"id", "title", "content", "category", "is_pinned", "use_count"}, str(data[:1]))
    s, b = call("GET", "/prompts?pinned=1", tok)
    check("pinned=1 without limit: all 5 pinned, the unpinned one excluded, no other user's prompts",
          s == 200 and len(b["data"]) == 5 and all(p["is_pinned"] and RUN in p["title"] for p in b["data"]), str([p["title"] for p in b["data"]]))
    s, b = call("GET", "/prompts", tok)
    check("no params: unchanged (all 6, pinned first)", s == 200 and len(b["data"]) == 6 and b["data"][-1]["is_pinned"] is False, str([p["title"] for p in b["data"]]))
    s, b = call("GET", "/prompts?pinned=1&limit=0", tok)
    s2, b2 = call("GET", "/prompts?pinned=1&limit=500", tok)
    s3, b3 = call("GET", "/prompts?pinned=maybe", tok)
    check("limit 0 / 500 and pinned=maybe -> 422 VALIDATION_ERROR",
          (s, s2, s3) == (422, 422, 422) and code_of(b) == code_of(b2) == code_of(b3) == "VALIDATION_ERROR", f"{s} {s2} {s3}")
    idx = php("echo '@@'.json_encode(collect(iterator_to_array(DB::connection('mongodb')->getMongoDB()->selectCollection((new App\\Models\\Prompt)->getTable())->listIndexes()))->map(fn($i)=>$i->getName())->values());")
    check("Mongo index prompts_user_pinned_updated exists", "prompts_user_pinned_updated" in idx, str(idx))
    plan = php("$c=DB::connection('mongodb')->getMongoDB()->selectCollection((new App\\Models\\Prompt)->getTable());"
               "$e=$c->explain(new MongoDB\\Operation\\Find($c->getDatabaseName(),$c->getCollectionName(),['user_id'=>'x','is_pinned'=>true],['sort'=>['updated_at'=>-1],'limit'=>4]));"
               "echo '@@'.json_encode(json_encode($e));")
    check("the pinned query uses that index (no collection scan)", "prompts_user_pinned_updated" in plan and "COLLSCAN" not in plan, plan[:300])


# ===========================================================================
# §7 Public status page (F025)

COMPONENT_KEYS = ["web", "api", "chat", "images", "payments"]
STATES = {"operational", "degraded", "outage"}


def status_reset():
    """Fresh counters, no cached body, no stale heartbeat, no open test incidents."""
    php("app(App\\Services\\Status\\StatusSignals::class)->clear();app(App\\Services\\Status\\StatusReport::class)->forget();"
        "foreach(['light','default'] as $q){Cache::forget('status:heartbeat:sent:'.$q);Cache::forget('status:heartbeat:seen:'.$q);}"
        "App\\Models\\StatusIncident::where('title','like','p5 %')->delete();echo '@@1';")


def status_now():
    php("app(App\\Services\\Status\\StatusReport::class)->forget();echo '@@1';")
    return call("GET", "/status", with_headers=True)


def comp(body, key):
    return next((c["status"] for c in body.get("components", []) if c["key"] == key), None)


def webhook(event_type, obj):
    payload = {"id": "evt_" + uuid.uuid4().hex[:20], "object": "event", "type": event_type,
               "api_version": "2024-06-20", "created": int(time.time()), "data": {"object": obj}}
    body = json.dumps(payload).encode()
    ts = int(time.time())
    sig = hmac.new(WEBHOOK_SECRET.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return call("POST", "/billing/webhook", raw_body=body, headers={"Stripe-Signature": f"t={ts},v1={sig}", "Content-Type": "application/json"})


if want("s7"):
    section("§7 GET /api/status: shape, safety, throttle")
    status_reset()
    s, b, h, text = status_now()
    check("public, no token: 200 JSON", s == 200 and isinstance(b, dict), f"{s} {text[:200]}")
    check("top-level keys exactly status, updated_at, components, days, incidents",
          set(b) == {"status", "updated_at", "components", "days", "incidents"}, str(list(b)))
    check("5 components in order with plain names",
          [c["key"] for c in b["components"]] == COMPONENT_KEYS
          and [c["name"] for c in b["components"]] == ["Website", "API and sign-in", "Chat replies", "Image generation", "Payments"]
          and all(set(c) == {"key", "name", "status"} and c["status"] in STATES for c in b["components"]), str(b["components"]))
    check("healthy local stack: overall and every component operational", b["status"] == "operational"
          and all(c["status"] == "operational" for c in b["components"]), str(b["components"]))
    today = datetime.now(timezone.utc).date()
    days = b["days"]
    check("days: exactly 90, oldest first, ending today (UTC), consecutive",
          len(days) == 90 and days[-1]["date"] == today.isoformat()
          and all(datetime.fromisoformat(days[i + 1]["date"]) - datetime.fromisoformat(days[i]["date"]) == timedelta(days=1) for i in range(89)),
          f"{len(days)} {days[0]['date'] if days else None}..{days[-1]['date'] if days else None}")
    check("days: entries are {date, uptime_pct, status}", all(set(x) == {"date", "uptime_pct", "status"}
          and x["status"] in STATES | {"no_data"} for x in days), str(days[:2]))
    check("updated_at is ISO-8601 UTC", datetime.fromisoformat(b["updated_at"]).utcoffset() == timedelta(0), b["updated_at"])
    check("Cache-Control: public, max-age=30", h.get("Cache-Control", "").replace(" ", "") in ("max-age=30,public", "public,max-age=30"), str(h.get("Cache-Control")))

    # Safety scan of the whole body, with an incident present, while a component is failing.
    php("$i=App\\Models\\StatusIncident::create(['title'=>'p5 Slow chat replies','status'=>'investigating','components'=>['chat']]);"
        "$i->updates()->create(['body'=>'We are looking into slow replies.']);echo '@@1';")
    tok_s, uid_s, *_ = fresh_user(200)
    chat_s = new_chat(tok_s)
    for _ in range(3):
        send(tok_s, chat_s, f"[fake:error] please fail {RUN}", model=MANUAL_MODEL)
    s, b, h, text = status_now()
    names = php("echo '@@'.json_encode(App\\Models\\AiModel::withTrashed()->get(['name','slug','router_model_id','provider'])"
                "->flatMap(fn($m)=>[$m->name,$m->slug,$m->router_model_id,$m->provider])->filter()->unique()->values());")
    low = text.lower()
    leaks = [n for n in names if len(n) >= 4 and n.lower() in low]
    providers = [p for p in ["openrouter", "openai", "anthropic", "gemini", "qwen", "minimax", "claude", "gpt", "deepseek",
                             "stripe", "serper", "google", "fakeai", "laravel", "php", "nginx", "caddy", "postgres", "mongo",
                             "redis", "seaweed", "mailhog", "potatoai_", "localhost", "exception", "sqlstate", "stack",
                             "trace", "fake upstream", "localtest"] if p in low]
    ips = re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", text)
    versions = re.findall(r"\bv?\d+\.\d+\.\d+\b", text)
    hosts = re.findall(r"\b[a-z0-9-]+\.(?:com|net|org|io|dev|ai|app|internal|local)\b", low)
    money = re.findall(r"[$€£]|\baud\b|\busd\b|credits?\b|users?\b", low)
    check("no model or provider names in the body", not leaks and not providers, f"{leaks} {providers}")
    check("no IPs, versions, hostnames, money or user counts in the body", not ips and not versions and not hosts and not money,
          f"{ips} {versions} {hosts} {money}")
    check("chat provider failures (3 of 3 in 15 min) -> chat degraded, overall degraded", comp(b, "chat") == "degraded" and b["status"] == "degraded",
          str(b["components"]))

    section("§7 throttle 60/min/IP -> 429 RATE_LIMIT_EXCEEDED")
    ip = f"198.51.100.{random.randint(1, 254)}"
    php(f"for($i=0;$i<60;$i++){{RateLimiter::hit('status-page:{ip}',60);}}echo '@@1';")
    s, b, h, _ = call("GET", "/status", ip=ip, with_headers=True)
    check("61st request in a minute from one IP -> 429 RATE_LIMIT_EXCEEDED + retry_after_seconds + Retry-After",
          s == 429 and code_of(b) == "RATE_LIMIT_EXCEEDED" and isinstance(b.get("retry_after_seconds"), int)
          and b.get("message") and h.get("Retry-After"), f"{s} {b} {h.get('Retry-After')}")
    s, b = call("GET", "/status", ip=f"198.51.100.{random.randint(1, 254)}")
    check("another IP is unaffected", s == 200, str(s))
    php(f"RateLimiter::clear('status-page:{ip}');echo '@@1';")

    section("§7 sampler writes and prunes")
    old = php("$t=now();"
              "App\\Models\\StatusSample::insert([['component'=>'api','status'=>'operational','sampled_at'=>$t->copy()->subDays(121)],"
              "['component'=>'api','status'=>'operational','sampled_at'=>$t->copy()->subDays(119)]]);"
              "echo '@@'.json_encode(['n121'=>App\\Models\\StatusSample::where('sampled_at','<',now()->subDays(120))->count(),"
              "'total'=>App\\Models\\StatusSample::count(),'max'=>App\\Models\\StatusSample::max('id')]);")
    rc, out = artisan("status:sample")
    after = php(f"$r=App\\Models\\StatusSample::where('id','>',{old['max']})->where('sampled_at','>',now()->subMinutes(5))->get();"
                "echo '@@'.json_encode(['rows'=>$r->map(fn($x)=>[$x->component,$x->status])->all(),'same_time'=>$r->pluck('sampled_at')->unique()->count(),"
                "'n121'=>App\\Models\\StatusSample::where('sampled_at','<',now()->subDays(120))->count(),"
                "'n119'=>App\\Models\\StatusSample::whereBetween('sampled_at',[now()->subDays(119)->subHour(),now()->subDays(119)->addHour()])->count()]);")
    check("status:sample: exit 0, one row per component, one sampled_at",
          rc == 0 and sorted(r[0] for r in after["rows"]) == sorted(COMPONENT_KEYS) and after["same_time"] == 1
          and all(r[1] in STATES for r in after["rows"]), f"{rc} {out[-200:]} {after}")
    check("the sample recorded chat as degraded (live failures)", dict(after["rows"]).get("chat") == "degraded", str(after["rows"]))
    check("prune: rows older than 120 days deleted, a 119-day-old row kept", old["n121"] >= 1 and after["n121"] == 0 and after["n119"] >= 1, f"{old} {after}")
    sched = artisan("schedule:list")[1]
    check("scheduled every 5 minutes", re.search(r"\*/5 \* \* \* \*.*status:sample", sched) is not None, sched[-600:])

    section("§7 worker heartbeat")
    hb = wait_until(lambda: (lambda r: r if r["seen"] and r["sent"] and r["seen"] >= r["sent"] else None)(
        php("echo '@@'.json_encode(['sent'=>Cache::get('status:heartbeat:sent:light'),'seen'=>Cache::get('status:heartbeat:seen:light'),"
            "'sentd'=>Cache::get('status:heartbeat:sent:default'),'seend'=>Cache::get('status:heartbeat:seen:default')]);")), 40, 2)
    check("status:sample put a heartbeat on light and default and a worker answered both",
          hb and hb["seend"] and hb["sentd"] and hb["seend"] >= hb["sentd"], str(hb))
    php("Cache::put('status:heartbeat:sent:default',time()-700,3600);Cache::put('status:heartbeat:seen:default',time()-800,3600);echo '@@1';")
    s, b, *_ = status_now()
    check("a heartbeat unanswered for >10 min -> images degraded (queue work), chat at least degraded",
          comp(b, "images") == "degraded" and comp(b, "chat") in ("degraded", "outage"), str(b["components"]))
    php("Cache::put('status:heartbeat:sent:default',time()-2000,3600);Cache::put('status:heartbeat:seen:default',time()-2100,3600);echo '@@1';")
    s, b, *_ = status_now()
    check("unanswered for >30 min -> images outage, chat only degraded (replies stream from PHP), overall outage",
          comp(b, "images") == "outage" and comp(b, "chat") == "degraded" and b["status"] == "outage", str(b["components"]))
    check("a sample is not stacked onto an unanswered heartbeat (no new job queued)",
          php("app(App\\Services\\Status\\StatusProbe::class)->sendHeartbeats();echo '@@'.json_encode(Cache::get('status:heartbeat:sent:default')<time()-1900);") is True)
    status_reset()

    section("§7 images and payments signals")
    for _ in range(2):
        php("$u=App\\Models\\User::find(" + str(uid_s) + ");"
            "$a=App\\Models\\Asset::create(['user_id'=>$u->mongoId(),'prompt'=>'p5','status'=>'queued','provider'=>'nope','type'=>'image']);"
            "(new App\\Jobs\\ProcessImageGeneration((string)$a->_id,$u->id,'','nope',['prompt'=>'p5','cost'=>0]))"
            "->handle(app(App\\Services\\Media\\ImageGenerationService::class),app(App\\Services\\CreditReservation::class));echo '@@1';")
    s, b, *_ = status_now()
    check("two failed image jobs in the hour -> images degraded, others operational",
          comp(b, "images") == "degraded" and comp(b, "chat") == "operational" and comp(b, "payments") == "operational", str(b["components"]))
    status_reset()
    s1, _ = webhook("checkout.session.completed", {"id": "cs_test_p5_" + RUN, "object": "checkout.session", "mode": "payment",
                                                    "payment_status": "paid", "metadata": {"pack_code": "pack_10", "user_id": "999999999"},
                                                    "client_reference_id": "999999999", "amount_total": 1000, "currency": "aud"})
    s2, _ = call("POST", "/billing/webhook", raw_body=b"{}", headers={"Stripe-Signature": "t=1,v1=bad", "Content-Type": "application/json"})
    s, b, *_ = status_now()
    check("a verified webhook we could not fulfil -> payments degraded (unsigned junk is ignored)",
          s1 == 200 and s2 == 400 and comp(b, "payments") == "degraded" and comp(b, "chat") == "operational", f"{s1} {s2} {b['components']}")
    status_reset()

    section("§7 uptime maths (seeded samples)")
    d10, d11, d12 = [(today - timedelta(days=n)).isoformat() for n in (10, 11, 12)]
    seed = ("$ins=function($day,$list){App\\Models\\StatusSample::whereBetween('sampled_at',[$day.' 00:00:00+00',$day.' 23:59:59+00'])->delete();"
            "$rows=[];$t=Illuminate\\Support\\Carbon::parse($day.' 00:05:00','UTC');foreach($list as $i=>$st){$rows[]=['component'=>'api','status'=>$st,'sampled_at'=>$t->copy()->addMinutes(5*$i)];}"
            "App\\Models\\StatusSample::insert($rows);};"
            f"$ins('{d10}',array_merge(array_fill(0,5,'operational'),array_fill(0,2,'degraded'),['outage']));"
            f"$ins('{d11}',array_merge(array_fill(0,199,'operational'),['degraded']));"
            f"$ins('{d12}',array_merge(array_fill(0,19,'operational'),['outage']));"
            "echo '@@1';")
    php(seed)
    s, b, *_ = status_now()
    byday = {x["date"]: x for x in b["days"]}
    check("5 operational + 2 degraded + 1 outage = (5 + 1) / 8 = 75.0% -> outage", byday[d10]["uptime_pct"] == 75.0 and byday[d10]["status"] == "outage", str(byday[d10]))
    check("199 operational + 1 degraded = 99.75% -> operational (>= 99)", byday[d11]["uptime_pct"] == 99.75 and byday[d11]["status"] == "operational", str(byday[d11]))
    check("19 operational + 1 outage = 95.0% -> degraded (>= 90)", byday[d12]["uptime_pct"] == 95.0 and byday[d12]["status"] == "degraded", str(byday[d12]))
    empty = (today - timedelta(days=89)).isoformat()
    php(f"App\\Models\\StatusSample::whereBetween('sampled_at',['{empty} 00:00:00+00','{empty} 23:59:59+00'])->delete();echo '@@1';")
    s, b, *_ = status_now()
    first = b["days"][0]
    check("a day with no samples -> uptime_pct null, status no_data", first["date"] == empty and first["uptime_pct"] is None and first["status"] == "no_data", str(first))

    section("§7 incidents")
    status_reset()
    php("$i=App\\Models\\StatusIncident::create(['title'=>'p5 Payments delayed','status'=>'identified','components'=>['payments','bogus'],'started_at'=>now()->subHour()]);"
        "$i->updates()->create(['body'=>'First update.','posted_at'=>now()->subMinutes(50)]);"
        "$i->updates()->create(['body'=>'Second update.','posted_at'=>now()->subMinutes(10)]);"
        "App\\Models\\StatusIncident::create(['title'=>'p5 Old resolved','status'=>'resolved','started_at'=>now()->subDays(20),'resolved_at'=>now()->subDays(19)]);"
        "App\\Models\\StatusIncident::create(['title'=>'p5 Recent resolved','status'=>'resolved','started_at'=>now()->subDays(3)]);echo '@@1';")
    s, b, *_ = status_now()
    inc = [i for i in b["incidents"] if i["title"].startswith("p5 ")]
    titles = [i["title"] for i in inc]
    open_inc = next((i for i in inc if i["title"] == "p5 Payments delayed"), {})
    check("an open incident forces overall degraded and its component degraded (others stay operational)",
          b["status"] == "degraded" and comp(b, "payments") == "degraded" and comp(b, "chat") == "operational", f"{b['status']} {b['components']}")
    check("incident shape: id, title, status, components (unknown keys dropped), started_at, resolved_at null, updates newest first",
          set(open_inc) == {"id", "title", "status", "components", "started_at", "resolved_at", "updates"}
          and open_inc["components"] == ["payments"] and open_inc["resolved_at"] is None
          and [u["text"] for u in open_inc["updates"]] == ["Second update.", "First update."]
          and all(set(u) == {"at", "text"} for u in open_inc["updates"]), str(open_inc))
    check("shown: open + resolved within 14 days (resolved_at stamped); hidden: resolved 19 days ago",
          "p5 Recent resolved" in titles and "p5 Old resolved" not in titles
          and next(i for i in inc if i["title"] == "p5 Recent resolved")["resolved_at"], str(titles))
    php("App\\Models\\StatusIncident::where('title','p5 Payments delayed')->first()->update(['status'=>'resolved']);echo '@@1';")
    s, b, *_ = status_now()
    r = next((i for i in b["incidents"] if i["title"] == "p5 Payments delayed"), {})
    check("resolving it: overall back to operational, still listed with resolved_at", b["status"] == "operational" and r.get("resolved_at"), f"{b['status']} {r}")
    php("$i=App\\Models\\StatusIncident::where('title','p5 Payments delayed')->first();$i->update(['status'=>'monitoring']);"
        "echo '@@'.json_encode($i->fresh()->resolved_at);")
    s, b, *_ = status_now()
    r = next((i for i in b["incidents"] if i["title"] == "p5 Payments delayed"), {})
    check("reopening clears resolved_at and degrades again", r.get("resolved_at") is None and b["status"] == "degraded", f"{r} {b['status']}")
    adm = php("echo '@@'.json_encode(App\\Models\\User::where('email','tester@localtest.dev')->value('id'));")
    pages = kernel("admin-pages", adm)
    check("Filament: Ops > Status incidents list and create render (200)",
          pages["/admin/status-incidents"]["status"] == 200 and "Status Incidents" in pages["/admin/status-incidents"]["text"]
          and "p5 Payments delayed" in pages["/admin/status-incidents"]["text"]
          and pages["/admin/status-incidents/create"]["status"] == 200 and "Affected" in pages["/admin/status-incidents/create"]["text"],
          str({k: (v["status"], v["text"][:80]) for k, v in pages.items()}))
    status_reset()


# ===========================================================================
# §8 A19 Auto pricing visibility (admin only, read-only)

if want("s8"):
    section("§8 A19: Auto pricing stat + Auto routing line")
    tok, uid, *_ = fresh_user()
    cfg = php("echo '@@'.json_encode(['mult'=>(float)App\\Models\\AutoRoutingConfig::first()->auto_credit_multiplier,"
              "'upc'=>(float)App\\Models\\CreditsConfig::first()->usd_per_credit,'fx'=>(float)config('admin_panel.fx_to_usd.AUD'),"
              "'pricing'=>App\\Models\\ModelTokenPricing::query()->orderBy('id')->first(['id','model_id'])]);")
    base = php("echo '@@'.json_encode(app(App\\Services\\Admin\\AutoPricingMetrics::class)->compute(now()->startOfMonth()));")
    rows = [  # (multiplier, credits billed, provider USD)
        (0.5, 2.0, 0.005),     # billed 2 x upc USD; below cost when that is under 0.005
        (0.5, 10.0, 0.001),
        (1.0, 5.0, 1.0),       # not Auto: excluded
    ]
    ins = "".join(
        "App\\Models\\MessageTokenUsage::create(['message_mongo_id'=>'p5" + RUN + str(i) + "','chat_mongo_id'=>'p5chat','user_id'=>" + str(uid)
        + ",'model_id'=>" + str(cfg["pricing"]["model_id"]) + ",'pricing_id'=>" + str(cfg["pricing"]["id"])
        + f",'input_tokens'=>10,'output_tokens'=>10,'thinking_tokens'=>0,'total_tokens'=>20,'cached_input_tokens'=>0,'credits_deducted'=>{c},'usd_cost_estimate'=>{u},'credit_multiplier'=>{m}]);"
        for i, (m, c, u) in enumerate(rows))
    php(ins + "echo '@@1';")
    after = php("echo '@@'.json_encode(app(App\\Services\\Admin\\AutoPricingMetrics::class)->compute(now()->startOfMonth()));")
    upc = cfg["upc"]
    exp_below = sum(1 for m, c, u in rows if m < 1 and c * upc < u)
    exp_short = sum(u - c * upc for m, c, u in rows if m < 1 and c * upc < u)
    delta = {k: after[k] - base[k] for k in ("turns", "credits_billed", "catalogue_credits", "below_cost_turns", "shortfall_usd")}
    check("turns +2 (multiplier < 1 only), credits billed +12, catalogue +24 (credits / multiplier)",
          delta["turns"] == 2 and abs(delta["credits_billed"] - 12) < 1e-6 and abs(delta["catalogue_credits"] - 24) < 1e-6, str(delta))
    check(f"below provider cost: +{exp_below} turn(s), shortfall +US${exp_short:.4f} (credits x usd_per_credit {upc} vs usd_cost_estimate)",
          delta["below_cost_turns"] == exp_below and abs(delta["shortfall_usd"] - exp_short) < 1e-4, str(delta))
    check(f"AUD = USD / FX_AUD_TO_USD ({cfg['fx']})", after["shortfall_aud"] == round(after["shortfall_usd"] / cfg["fx"], 2), str(after))
    php("Cache::forget('admin.auto_pricing:'.now()->startOfMonth()->getTimestamp());Cache::forget('admin.auto_pricing:'.now()->subDays(30)->startOfHour()->getTimestamp());echo '@@1';")
    w = kernel("auto-pricing-widget", uid)
    txt = w["text"]
    want_txt = [
        "Auto pricing this month", "Discounted Auto turns", f"{after['turns']:,}",
        f"{after['credits_billed']:,.2f} credits billed", f"{after['catalogue_credits']:,.2f} at catalogue price",
        "Billed below provider cost", f"{after['below_cost_turns']:,} turns", f"A${after['shortfall_aud']:,.2f} short in total",
    ]
    check("dashboard widget renders the numbers", all(t in txt for t in want_txt), f"{[t for t in want_txt if t not in txt]} :: {txt}")
    pct = round((1 - cfg["mult"]) * 100, 1)
    pct_s = (f"{pct:.1f}".rstrip("0").rstrip("."))
    line = w["line"]
    check(f"Auto routing line: 'At {cfg['mult']:.2f}, Auto turns bill {pct_s}% below catalogue price; last 30 days: N turns below provider cost (A$Y).'",
          re.fullmatch(rf"At {cfg['mult']:.2f}, Auto turns bill {re.escape(pct_s)}% below catalogue price; last 30 days: [\d,]+ turns? below provider cost \(A\$[\d,]+\.\d\d\)\.", line) is not None, line)
    adm = php("echo '@@'.json_encode(App\\Models\\User::where('email','tester@localtest.dev')->value('id'));")
    pages = kernel("admin-pages", adm)
    check("the line is on the Filament Auto routing page next to the multiplier",
          pages["/admin/manage-auto-routing"]["status"] == 200 and "Auto turns bill" in pages["/admin/manage-auto-routing"]["text"]
          and "Auto credit multiplier" in pages["/admin/manage-auto-routing"]["text"], pages["/admin/manage-auto-routing"]["text"][:300])
    check("dashboard renders (200)", pages["/admin"]["status"] == 200, str(pages["/admin"]["status"]))
    mult2 = php("echo '@@'.json_encode((float)App\\Models\\AutoRoutingConfig::first()->auto_credit_multiplier);")
    check("no pricing change: auto_credit_multiplier untouched", mult2 == cfg["mult"], f"{mult2} {cfg['mult']}")
    php(f"App\\Models\\MessageTokenUsage::where('message_mongo_id','like','p5{RUN}%')->delete();echo '@@1';")


# ---------------------------------------------------------------------------
print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
