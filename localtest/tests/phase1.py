"""Phase 1 checks (replica plan F005, F004, A04, A06) against the LOCALTEST stack only.

Run after `localtest/up.ps1`:  python -I phase1.py
Stdlib only. Refuses to run against anything but localhost.

Contract: replica/contracts/phase1.md (items 1, 2, 3, 5 and "Backend notes").
Every section works on fresh users registered here, so balances and the open-stream
counter never race other people using tester@ on the shared stack. The [fake:slow]
streams (1 token/s for 60 s) are always aborted before the section ends.
"""
import concurrent.futures
import http.client
import json
import random
import socket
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
for _u in (API, FAKE):
    _host = urllib.parse.urlparse(_u).hostname
    if _host not in ("localhost", "127.0.0.1"):
        sys.exit(f"phase1.py only runs against the local stack, refusing {_u}")
API_HOST, API_PORT = "localhost", 8000

PASSWORD = "Admin@321"
STREAM_LIMIT_MESSAGE = "You already have 2 replies generating. Wait for one to finish or stop it."
results = []


# ---------------------------------------------------------------------------
# Helpers (same shape as phase0b.py)

def check(name, ok, detail=""):
    results.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + (f"  -- {detail}" if detail else ""), flush=True)


def section(title):
    print(f"\n== {title}", flush=True)


def rand_ip(prefix="203.0.113"):
    return f"{prefix}.{random.randint(1, 254)}"


def call(method, path, token=None, body=None, ip=None, headers=None, timeout=60):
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
    if ip:
        h["X-Forwarded-For"] = ip
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw, status, ct = r.read().decode(errors="replace"), r.status, r.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        raw, status, ct = e.read().decode(errors="replace"), e.code, e.headers.get("Content-Type", "")
    try:
        return status, json.loads(raw) if raw else None
    except ValueError:
        return status, raw


def code_of(body):
    return body.get("code") if isinstance(body, dict) else None


def token_of(body):
    return (body.get("token") or body.get("access_token")) if isinstance(body, dict) else None


def php(code):
    """Run PHP inside the app container (tinker) and return the JSON it echoes after '@@'."""
    out = subprocess.run(["docker", "exec", "potatoai_app", "php", "artisan", "tinker", "--execute", code],
                         capture_output=True, text=True, timeout=180)
    for line in reversed(out.stdout.splitlines()):
        if line.startswith("@@"):
            return json.loads(line[2:])
    raise RuntimeError(f"tinker returned no result: {out.stdout[-500:]} {out.stderr[-500:]}")


def register(ip=None):
    email = f"p1-{uuid.uuid4().hex[:10]}@localtest.dev"
    s, b = call("POST", "/auth/users/register", ip=ip or rand_ip(),
                body={"email": email, "password": PASSWORD, "password_confirmation": PASSWORD, "name": "Phase 1"})
    uid = (b.get("user") or {}).get("id") if isinstance(b, dict) else None
    return s, b, email, token_of(b), uid


def fresh_user(balance, verified=True):
    """Registered through the API, then verified and funded directly. Returns (token, uid, email)."""
    s, b, email, token, uid = register()
    if s != 201 or not uid:
        raise RuntimeError(f"register failed: {s} {str(b)[:200]}")
    php(f"$u=App\\Models\\User::find({uid});"
        + ("$u->email_verified_at=now();$u->save();" if verified else "")
        + f"App\\Models\\UserCredit::updateOrCreate(['user_id'=>{uid}],['balance'=>{balance}]);echo '@@1';")
    return token, uid, email


def balance_of(token):
    s, b = call("GET", "/auth/credits", token)
    return float(b["credits"]) if isinstance(b, dict) and "credits" in b else None


def ledger_count(uid):
    return php(f"echo '@@'.App\\Models\\CreditLedger::where('user_id',{uid})->count();")


def open_streams(uid):
    """Members of the user's open-stream set, after dropping expired leases (what acquire sees)."""
    return php(f"$k='chat:open_streams:{uid}';$r=Illuminate\\Support\\Facades\\Redis::connection();"
               f"$r->zremrangebyscore($k,'-inf',microtime(true));"
               f"echo '@@'.json_encode(['open'=>(int)$r->zcard($k),'ttl'=>(int)$r->ttl($k)]);")


def new_chat(token, title="phase1"):
    s, b = call("POST", "/chats", token, body={"title": title})
    return (b.get("id") or b.get("_id")) if isinstance(b, dict) else None


def get_chat(token, chat_id):
    return call("GET", f"/chats/{chat_id}?limit=200", token)


def multipart(content):
    boundary = "----p1" + uuid.uuid4().hex
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"content\"\r\n\r\n{content}\r\n"
            f"--{boundary}--\r\n").encode()
    return body, f"multipart/form-data; boundary={boundary}"


class Stream:
    """One chat request held open from the client side.

    Mirrors what the clients do: POST /chats/{id}/messages as multipart, or the
    regenerate PATCH as JSON, both with Accept: text/event-stream. A 200 stream is read
    in a background thread; anything else (402, 429, ...) is read straight away as JSON.
    abort() closes the socket the way a closed tab or the Stop button does.
    """

    def __init__(self, token, path, method="POST", content=None, json_body=None):
        if json_body is not None:
            data, ctype = json.dumps(json_body).encode(), "application/json"
        else:
            data, ctype = multipart(content)
        self.conn = http.client.HTTPConnection(API_HOST, API_PORT, timeout=120)
        self.conn.request(method, "/api" + path, body=data, headers={
            "Accept": "text/event-stream", "Authorization": "Bearer " + token, "Content-Type": ctype,
            "X-Forwarded-For": rand_ip()})
        self.resp = self.conn.getresponse()
        self.status = self.resp.status
        self.ctype = self.resp.getheader("Content-Type", "")
        self.events, self.body = [], None
        self.first_token, self.ended = threading.Event(), threading.Event()
        if self.status == 200 and "event-stream" in self.ctype:
            threading.Thread(target=self._read, daemon=True).start()
        else:
            raw = self.resp.read().decode(errors="replace")
            try:
                self.body = json.loads(raw)
            except ValueError:
                self.body = raw
            self.ended.set()
            self.conn.close()

    def _read(self):
        try:
            for line in self.resp:
                line = line.decode(errors="replace").strip()
                if not line.startswith("data: "):
                    continue
                payload = line[6:]
                if payload == "[DONE]":
                    break
                try:
                    ev = json.loads(payload)
                except ValueError:
                    continue
                self.events.append(ev)
                if ev.get("type") in ("token", "thinking", "done", "error"):
                    self.first_token.set()
        except Exception:
            pass
        finally:
            self.first_token.set()
            self.ended.set()

    def abort(self):
        try:
            self.conn.sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        self.conn.close()

    def wait(self, timeout=90):
        self.ended.wait(timeout)
        return self

    def types(self):
        return [e.get("type") for e in self.events]

    def done(self):
        return next((e for e in self.events if e.get("type") == "done"), None)


def send(token, chat_id, content):
    return Stream(token, f"/chats/{chat_id}/messages", content=content)


def regenerate(token, chat_id, msg_id, content, **extra):
    return Stream(token, f"/chats/{chat_id}/messages/{msg_id}", method="PATCH",
                  json_body={"content": content, **extra})


def complete_turn(token, chat_id, content):
    st = send(token, chat_id, content).wait()
    d = st.done()
    if st.status != 200 or not d:
        raise RuntimeError(f"turn failed: {st.status} {st.body or st.types()}")
    return d["message_id"]


def wait_until(pred, timeout=20, step=0.5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        v = pred()
        if v:
            return v
        time.sleep(step)
    return pred()


# ---------------------------------------------------------------------------
section("F005 feedback: POST /chats/{id}/messages/{msgId}/feedback")

tok, uid, _ = fresh_user(500)
chat = new_chat(tok)
reply_id = complete_turn(tok, chat, "hello there")
_, detail = get_chat(tok, chat)
msgs = detail.get("messages", []) if isinstance(detail, dict) else []
user_msg_id = next((m["id"] for m in msgs if m.get("role") == "user"), None)


def feedback_rows(msg_id):
    return php(f"echo '@@'.json_encode(App\\Models\\MessageFeedback::where('message_id','{msg_id}')->get(['vote','user_id'])->toArray());")


def shown_vote(msg_id):
    _, d = get_chat(tok, chat)
    m = next((m for m in (d or {}).get("messages", []) if m.get("id") == msg_id), {})
    return m.get("feedback", "missing")


check("F005 GET /chats/{id} carries feedback: null on a reply nobody rated", shown_vote(reply_id) is None,
      f"feedback={shown_vote(reply_id)!r}")

s, b = call("POST", f"/chats/{chat}/messages/{reply_id}/feedback", tok, body={"vote": "up"})
check("F005 vote up -> 200 {message, message_id, vote: up}",
      s == 200 and isinstance(b, dict) and b.get("vote") == "up" and b.get("message_id") == reply_id
      and isinstance(b.get("message"), str), f"status={s} body={b}")
check("F005 GET /chats/{id} shows feedback: up", shown_vote(reply_id) == "up", f"feedback={shown_vote(reply_id)!r}")

s, b = call("POST", f"/chats/{chat}/messages/{reply_id}/feedback", tok, body={"vote": "up"})
rows = feedback_rows(reply_id)
check("F005 same vote again -> 200, still exactly one row (idempotent, not a toggle)",
      s == 200 and b.get("vote") == "up" and len(rows) == 1 and rows[0]["vote"] == "up", f"status={s} rows={rows}")

s, b = call("POST", f"/chats/{chat}/messages/{reply_id}/feedback", tok, body={"vote": "down"})
rows = feedback_rows(reply_id)
check("F005 opposite vote -> 200 vote: down, the row is replaced (one row)",
      s == 200 and b.get("vote") == "down" and len(rows) == 1 and rows[0]["vote"] == "down", f"status={s} rows={rows}")
check("F005 GET /chats/{id} shows feedback: down", shown_vote(reply_id) == "down")

s, b = call("POST", f"/chats/{chat}/messages/{reply_id}/feedback", tok, body={"vote": None})
rows = feedback_rows(reply_id)
check("F005 vote: null clears it -> 200 vote: null, no row left",
      s == 200 and isinstance(b, dict) and "vote" in b and b["vote"] is None and rows == [], f"status={s} body={b} rows={rows}")
check("F005 GET /chats/{id} shows feedback: null after clearing", shown_vote(reply_id) is None)

s, b = call("POST", f"/chats/{chat}/messages/{reply_id}/feedback", tok, body={"vote": None})
check("F005 clearing twice is harmless (200)", s == 200, f"status={s}")

for bad, label in (({"vote": "meh"}, "vote: meh"), ({}, "no vote key")):
    s, b = call("POST", f"/chats/{chat}/messages/{reply_id}/feedback", tok, body=bad)
    check(f"F005 {label} -> 422 VALIDATION_ERROR with errors.vote",
          s == 422 and code_of(b) == "VALIDATION_ERROR" and "vote" in (b.get("errors") or {}), f"status={s} body={b}")

other_tok, other_uid, _ = fresh_user(50)
s, b = call("POST", f"/chats/{chat}/messages/{reply_id}/feedback", other_tok, body={"vote": "down"})
check("F005 another user's chat -> 404 NOT_FOUND and nothing stored",
      s == 404 and code_of(b) == "NOT_FOUND" and feedback_rows(reply_id) == [], f"status={s} body={b}")
s, b = call("POST", f"/chats/{chat}/messages/{user_msg_id}/feedback", tok, body={"vote": "up"})
check("F005 rating the user's own message -> 404 NOT_FOUND", s == 404 and code_of(b) == "NOT_FOUND", f"status={s} body={b}")
other_chat = new_chat(other_tok)
other_reply = complete_turn(other_tok, other_chat, "hi")
s, b = call("POST", f"/chats/{chat}/messages/{other_reply}/feedback", tok, body={"vote": "up"})
check("F005 a message from a different chat -> 404 NOT_FOUND", s == 404 and code_of(b) == "NOT_FOUND", f"status={s}")
s, b = call("POST", f"/chats/{chat}/messages/not-an-id/feedback", tok, body={"vote": "up"})
check("F005 a malformed message id -> 404 NOT_FOUND (not 500)", s == 404 and code_of(b) == "NOT_FOUND", f"status={s}")

php(f"$u=App\\Models\\User::find({uid});$u->email_verified_at=null;$u->save();echo '@@1';")
s, b = call("POST", f"/chats/{chat}/messages/{reply_id}/feedback", tok, body={"vote": "up"})
check("F005 an unverified account can still rate (no `verified` gate: it costs nothing)",
      s == 200 and b.get("vote") == "up", f"status={s} body={b}")
php(f"$u=App\\Models\\User::find({uid});$u->email_verified_at=now();$u->save();echo '@@1';")


# ---------------------------------------------------------------------------
section("F004 regenerate: PATCH /chats/{id}/messages/{msgId}")

tok, uid, _ = fresh_user(500)
chat = new_chat(tok)
for text in ("first question", "second question", "third question"):
    complete_turn(tok, chat, text)
_, d = get_chat(tok, chat)
msgs = d["messages"]
first_user = msgs[0]
check("F004 setup: 3 turns = 6 messages, message_count 6",
      len(msgs) == 6 and d.get("message_count") == 6, f"messages={len(msgs)} message_count={d.get('message_count')}")

s, b = call("PATCH", f"/chats/{chat}/messages/{msgs[1]['id']}", tok, body={"content": "x"})
check("F004 PATCH on an assistant message -> 404 (the id must be the USER message)", s == 404, f"status={s} body={b}")
other_tok, _, _ = fresh_user(50)
s, b = call("PATCH", f"/chats/{chat}/messages/{first_user['id']}", other_tok, body={"content": "x"})
check("F004 PATCH on another user's chat -> 404", s == 404, f"status={s}")
s, b = call("PATCH", f"/chats/{chat}/messages/{first_user['id']}", tok, body={})
check("F004 PATCH without content -> 422 VALIDATION_ERROR", s == 422 and code_of(b) == "VALIDATION_ERROR", f"status={s}")

# Refused for credits: nothing may be edited or deleted (it used to delete first, then refuse).
php(f"App\\Models\\UserCredit::where('user_id',{uid})->update(['balance'=>0]);echo '@@1';")
st = regenerate(tok, chat, first_user["id"], "first question, edited")
_, d = get_chat(tok, chat)
check("F004 regenerate with 0 credits -> 402 INSUFFICIENT_CREDITS as JSON, before any stream",
      st.status == 402 and "json" in st.ctype and code_of(st.body) == "INSUFFICIENT_CREDITS", f"status={st.status} body={st.body}")
check("F004 a refused regenerate leaves the chat untouched (6 messages, original text)",
      len(d["messages"]) == 6 and d["messages"][0]["content"] == "first question" and not d["messages"][0].get("edited_at"),
      f"messages={len(d['messages'])} first={d['messages'][0]['content']!r}")
php(f"App\\Models\\UserCredit::where('user_id',{uid})->update(['balance'=>500]);echo '@@1';")

st = regenerate(tok, chat, first_user["id"], "first question, edited", model="no-such-model")
_, d = get_chat(tok, chat)
check("F004 regenerate with an unknown model -> 404 MODEL_NOT_FOUND, chat untouched",
      st.status == 404 and code_of(st.body) == "MODEL_NOT_FOUND" and len(d["messages"]) == 6
      and d["messages"][0]["content"] == "first question", f"status={st.status} body={st.body} messages={len(d['messages'])}")

before = balance_of(tok)
st = regenerate(tok, chat, first_user["id"], "first question, edited", client_message_id="p1-regen-" + uuid.uuid4().hex[:8]).wait()
done = st.done() or {}
_, d = get_chat(tok, chat)
msgs = d["messages"]
check("F004 regenerate streams token(s) then done with message_id and credits_deducted",
      st.status == 200 and "token" in st.types() and done.get("message_id") and done.get("credits_deducted", 0) > 0,
      f"status={st.status} types={st.types()[-4:]} done={ {k: done.get(k) for k in ('message_id', 'credits_deducted')} }")
check("F004 every later message is deleted: [edited user message, new reply]",
      len(msgs) == 2 and msgs[0]["id"] == first_user["id"] and msgs[1]["id"] == done.get("message_id"),
      f"ids={[m['role'] for m in msgs]}")
check("F004 the user message is edited in place (content + edited_at), the reply is is_branch_root",
      msgs[0]["content"] == "first question, edited" and msgs[0].get("edited_at") and msgs[1].get("is_branch_root") is True,
      f"user={msgs[0]['content']!r} edited_at={msgs[0].get('edited_at')} branch_root={msgs[1].get('is_branch_root')}")
check("F004 message_count follows the real message count (2)", d.get("message_count") == 2, f"message_count={d.get('message_count')}")
check("F004 regenerate is billed (balance drops)", balance_of(tok) < before, f"{before} -> {balance_of(tok)}")

regen_id = "p1-dup-" + uuid.uuid4().hex[:8]
regenerate(tok, chat, first_user["id"], "first question, again", client_message_id=regen_id).wait()
st = regenerate(tok, chat, first_user["id"], "first question, again", client_message_id=regen_id)
check("F004 the same client_message_id twice -> 409 DUPLICATE_MESSAGE_ID with message_id",
      st.status == 409 and code_of(st.body) == "DUPLICATE_MESSAGE_ID" and st.body.get("message_id"), f"status={st.status} body={st.body}")

st = regenerate(tok, chat, first_user["id"], "[fake:think] first question").wait()
done = st.done() or {}
_, d = get_chat(tok, chat)
reply = d["messages"][-1]
check("F004 regenerate keeps thinking out of the answer: thinking events, thinking_content saved",
      "thinking" in st.types() and "Thinking about" not in (reply.get("content") or "")
      and "Thinking about" in (reply.get("thinking_content") or ""),
      f"types={sorted(set(st.types()))} content={str(reply.get('content'))[:60]!r} thinking={str(reply.get('thinking_content'))[:40]!r}")


# ---------------------------------------------------------------------------
section("A04 open-stream cap: 429 STREAM_LIMIT")

limit = php("echo '@@'.json_encode(config('services.chat.max_open_streams'));")
check("A04 CHAT_MAX_OPEN_STREAMS resolves to 2 on localtest", limit == 2, f"limit={limit}")

tok, uid, _ = fresh_user(1000)
chat_a, chat_b, chat_c, chat_d = (new_chat(tok) for _ in range(4))
c_user = None
complete_turn(tok, chat_c, "a finished turn to regenerate later")
_, d = get_chat(tok, chat_c)
c_user = d["messages"][0]["id"]
c_count = len(d["messages"])

s1 = send(tok, chat_a, "[fake:slow] one")
s2 = send(tok, chat_b, "[fake:slow] two")
started = s1.first_token.wait(30) and s2.first_token.wait(30)
check("A04 two [fake:slow] streams are open", s1.status == 200 and s2.status == 200 and started,
      f"statuses={s1.status},{s2.status}")
state = open_streams(uid)
check("A04 Redis holds 2 leases for the user, with a TTL (<= stream_slot_ttl)",
      state["open"] == 2 and 0 < state["ttl"] <= 600, f"{state}")

bal_before, ledger_before = balance_of(tok), ledger_count(uid)
_, d = get_chat(tok, chat_d)
d_before = len(d["messages"])
s3 = send(tok, chat_d, "a third one")
check("A04 3rd stream -> 429 STREAM_LIMIT as application/json, exact contract body",
      s3.status == 429 and "application/json" in s3.ctype and s3.body == {"code": "STREAM_LIMIT", "message": STREAM_LIMIT_MESSAGE, "limit": 2},
      f"status={s3.status} ct={s3.ctype} body={s3.body}")
_, d = get_chat(tok, chat_d)
check("A04 the refused turn charged nothing and stored nothing",
      balance_of(tok) == bal_before and ledger_count(uid) == ledger_before and len(d["messages"]) == d_before,
      f"balance {bal_before}->{balance_of(tok)} ledger {ledger_before}->{ledger_count(uid)} messages {d_before}->{len(d['messages'])}")

s4 = regenerate(tok, chat_c, c_user, "regenerate while two are open")
_, d = get_chat(tok, chat_c)
check("A04 regenerate counts toward the cap: 429 STREAM_LIMIT, nothing deleted",
      s4.status == 429 and code_of(s4.body) == "STREAM_LIMIT" and len(d["messages"]) == c_count,
      f"status={s4.status} body={s4.body} messages={len(d['messages'])}/{c_count}")

s1.abort()
released = wait_until(lambda: open_streams(uid)["open"] == 1, timeout=20)
check("A04 a client abort releases its slot (2 -> 1 within 20 s)", released, f"{open_streams(uid)}")
s5 = send(tok, chat_d, "allowed again").wait()
check("A04 after the abort a new stream is allowed (200 + done)", s5.status == 200 and s5.done(),
      f"status={s5.status} body={s5.body} types={s5.types()[-3:]}")
s2.abort()
check("A04 every slot is released at the end (0 open)", wait_until(lambda: open_streams(uid)["open"] == 0, timeout=20),
      f"{open_streams(uid)}")

# Release on normal finish and on provider error: with a cap of 2, a third sequential
# stream would be refused if either path leaked its slot.
tok2, uid2, _ = fresh_user(500)
chat2 = new_chat(tok2)
oks = [send(tok2, chat2, f"short {i}").wait().status for i in range(3)]
check("A04 three finished streams in a row all pass (slot released on done)", oks == [200, 200, 200], f"{oks}")
errs = [send(tok2, chat2, f"[fake:error] e{i}").wait() for i in range(3)]
check("A04 three provider-error streams in a row all pass (slot released on error)",
      [e.status for e in errs] == [200, 200, 200] and all("error" in e.types() for e in errs),
      f"{[(e.status, e.types()[-2:]) for e in errs]}")
check("A04 nothing left open after done/error streams", open_streams(uid2)["open"] == 0, f"{open_streams(uid2)}")

# Atomicity: 5 at once on a fresh user. Exactly 2 may stream.
tok3, uid3, _ = fresh_user(1000)
chats3 = [new_chat(tok3) for _ in range(5)]
gate = threading.Barrier(5)


def fire(chat_id):
    gate.wait()
    return send(tok3, chat_id, "[fake:slow] race")


with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
    racers = list(pool.map(fire, chats3))
codes = sorted(r.status for r in racers)
check("A04 5 simultaneous streams: exactly 2 x 200 and 3 x 429 STREAM_LIMIT",
      codes == [200, 200, 429, 429, 429] and all(code_of(r.body) == "STREAM_LIMIT" for r in racers if r.status == 429),
      f"codes={codes}")
for r in racers:
    r.abort()
check("A04 race streams released after abort (0 open)", wait_until(lambda: open_streams(uid3)["open"] == 0, timeout=20),
      f"{open_streams(uid3)}")

# A refusal that happens inside the controller (402) must not hold a slot either.
tok4, uid4, _ = fresh_user(0)
chat4 = new_chat(tok4)
r402 = [send(tok4, chat4, "no money").status for _ in range(3)]
check("A04 three 402 refusals in a row stay 402 (a JSON refusal releases its slot)",
      r402 == [402, 402, 402] and open_streams(uid4)["open"] == 0, f"{r402} {open_streams(uid4)}")


# ---------------------------------------------------------------------------
section("A06 legacy chat API and standalone image POSTs removed")

tok, uid, email = fresh_user(50)
username = php(f"echo '@@'.json_encode(App\\Models\\User::find({uid})->username);")
chat = new_chat(tok)
DELETED = [
    ("GET", "/chat-history"), ("POST", "/chat"), ("GET", f"/chat/{chat}"), ("DELETE", f"/chat/{chat}"),
    ("POST", f"/chat/{chat}/message"), ("PATCH", f"/chat/{chat}/title"), ("DELETE", f"/auth/users/{username}"),
    ("POST", "/qwen-image"), ("POST", "/gemini-image"), ("POST", "/image-edit"), ("POST", "/product-shot"),
]
for method, path in DELETED:
    s, b = call(method, path, tok, body={"prompt": "a potato", "title": "t", "content": "c", "role": "user"} if method in ("POST", "PATCH") else None)
    check(f"A06 {method} {path.replace(chat, '{id}').replace(str(username), '{username}')} -> 404", s == 404, f"got {s}")
# GET /images is still registered on the same URI, so the router answers 405, not 404.
s, b = call("POST", "/images", tok, body={"prompt": "a potato"})
check("A06 POST /images -> 405 METHOD_NOT_ALLOWED (GET /images stays)", s == 405 and code_of(b) == "METHOD_NOT_ALLOWED",
      f"got {s} {b}")
s, _ = call("GET", f"/chats/{chat}", tok)
check("A06 the chat the legacy calls targeted is intact (Phase 3 GET -> 200)", s == 200, f"got {s}")
check("A06 the account the legacy DELETE targeted still exists",
      php(f"echo '@@'.json_encode(App\\Models\\User::find({uid}) !== null);") is True)

aid = php(f"$u=App\\Models\\User::find({uid});$a=App\\Models\\Asset::create(['user_id'=>(string)$u->mongoId(),"
          f"'prompt'=>'phase1 kept route','status'=>'done','type'=>'image','provider'=>'openrouter',"
          f"'url'=>'http://127.0.0.1:9000/potatoai-localtest/phase1.png']);echo '@@'.json_encode((string)$a->_id);")
s, b = call("GET", "/images", tok)
check("A06 kept: GET /images -> 200 {items, total}", s == 200 and isinstance(b, dict) and {"items", "total"} <= set(b), f"got {s}")
s, b = call("GET", f"/images/{aid}", tok)
check("A06 kept: GET /images/{id} -> 200", s == 200, f"got {s}")
s, b = call("GET", f"/images/{aid}/status", tok)
check("A06 kept: GET /images/{id}/status -> 200 with status done", s == 200 and b.get("status") == "done", f"got {s} {b}")
s, _ = call("GET", f"/images/{aid}/status", other_tok)
check("A06 kept: another user's asset status -> 404", s == 404, f"got {s}")
s, _ = call("DELETE", f"/images/{aid}", tok)
s2, _ = call("GET", f"/images/{aid}", tok)
check("A06 kept: DELETE /images/{id} -> 204, then GET -> 404", s == 204 and s2 == 404, f"delete={s} get={s2}")

s, b = call("DELETE", "/user", tok, body={"confirmation": "DELETE", "password": "wrong-password"})
check("A06 DELETE /api/user with a wrong password -> 422, account kept",
      s == 422 and php(f"echo '@@'.json_encode(App\\Models\\User::find({uid}) !== null);") is True, f"got {s}")
s, b = call("DELETE", "/user", tok, body={"confirmation": "DELETE", "password": PASSWORD})
# Phase 3 (contract phase3.md §2): deletion is now 202 ACCOUNT_DELETION_STARTED and runs as a queued job.
check("A06 account deletion still works through DELETE /api/user -> 202 ACCOUNT_DELETION_STARTED",
      s == 202 and code_of(b) == "ACCOUNT_DELETION_STARTED", f"got {s} {b}")
gone = None
for _ in range(45):
    gone = php(f"echo '@@'.json_encode(App\\Models\\User::find({uid}) === null);")
    if gone is True:
        break
    time.sleep(2)
s, _ = call("POST", "/auth/login", body={"email": email, "password": PASSWORD}, ip=rand_ip())
check("A06 the deleted account is gone and cannot log in", gone is True and s == 401, f"gone={gone} login={s}")


# ---------------------------------------------------------------------------
print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
