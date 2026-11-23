"""Phase 2 checks (replica F001/A05/F037, G01, F024, F035, F030) against the LOCALTEST stack only.

Run after `localtest/up.ps1`:  python -I phase2.py
Stdlib only. Refuses to run against anything but localhost.

Contract: replica/contracts/phase2.md (sections 1-5 and "Backend notes").
Every section works on fresh users registered here, so balances and the open-stream
counter never race other people using tester@ on the shared stack. [fake:slow] replies
(1 token/s for 60 s) are stopped through the stop endpoint whenever the test does not
need them to run out; the one durable reply that does run to the end takes about 60 s.
"""
import base64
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
        sys.exit(f"phase2.py only runs against the local stack, refusing {_u}")
API_HOST, API_PORT = "localhost", 8000

PASSWORD = "Admin@321"
MANUAL_MODEL = "claude-sonnet-4-6"
results = []


# ---------------------------------------------------------------------------
# Helpers (same shape as phase1.py)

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
            raw, status = r.read().decode(errors="replace"), r.status
    except urllib.error.HTTPError as e:
        raw, status = e.read().decode(errors="replace"), e.code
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


def fresh_user(balance, verified=True):
    """Registered through the API, then verified and funded directly. Returns (token, uid)."""
    email = f"p2-{uuid.uuid4().hex[:10]}@localtest.dev"
    s, b = call("POST", "/auth/users/register", ip=rand_ip(),
                body={"email": email, "password": PASSWORD, "password_confirmation": PASSWORD, "name": "Phase 2"})
    uid = (b.get("user") or {}).get("id") if isinstance(b, dict) else None
    if s != 201 or not uid:
        raise RuntimeError(f"register failed: {s} {str(b)[:200]}")
    php(f"$u=App\\Models\\User::find({uid});"
        + ("$u->email_verified_at=now();$u->save();" if verified else "")
        + f"App\\Models\\UserCredit::updateOrCreate(['user_id'=>{uid}],['balance'=>{balance}]);echo '@@1';")
    return token_of(b), uid


def balance_of(token):
    s, b = call("GET", "/auth/credits", token)
    return float(b["credits"]) if isinstance(b, dict) and "credits" in b else None


def ledger_count(uid):
    return php(f"echo '@@'.App\\Models\\CreditLedger::where('user_id',{uid})->count();")


def usage_rows(message_id):
    return php(f"echo '@@'.App\\Models\\MessageTokenUsage::where('message_mongo_id','{message_id}')->count();")


def open_streams(uid):
    return php(f"$k='chat:open_streams:{uid}';$r=Illuminate\\Support\\Facades\\Redis::connection();"
               f"$r->zremrangebyscore($k,'-inf',microtime(true));echo '@@'.(int)$r->zcard($k);")


def new_chat(token, title="phase2"):
    s, b = call("POST", "/chats", token, body={"title": title})
    return (b.get("id") or b.get("_id")) if isinstance(b, dict) else None


def get_chat(token, chat_id):
    return call("GET", f"/chats/{chat_id}?limit=200", token)


def message(token, chat_id, msg_id):
    _, d = get_chat(token, chat_id)
    return next((m for m in (d or {}).get("messages", []) if m.get("id") == msg_id), None)


def fake_calls():
    return call("GET", FAKE + "/__calls")[1] or []


# The localtest stack is shared (other agents and the e2e suite may be chatting at the same
# time), so every fakeai assertion below is scoped to a marker or text unique to this run.
RUN = uuid.uuid4().hex[:8]


def tiny_png():
    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    raw = (b"\x00" + bytes((40, 120, 200)) * 16) * 16
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 16, 16, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def multipart(fields, files=()):
    boundary = "----p2" + uuid.uuid4().hex
    out = b""
    for k, v in fields.items():
        out += f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode()
    for name, filename, mime, data in files:
        out += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"; filename=\"{filename}\"\r\n"
                f"Content-Type: {mime}\r\n\r\n").encode() + data + b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return out, f"multipart/form-data; boundary={boundary}"


class Stream:
    """One chat request held open from the client side (see phase1.py). A 200 stream is read
    in a background thread; anything else is read straight away as JSON. abort() closes the
    socket the way a closed tab or a dropped network does."""

    def __init__(self, token, path, method="POST", fields=None, files=(), json_body=None):
        if json_body is not None:
            data, ctype = json.dumps(json_body).encode(), "application/json"
        else:
            data, ctype = multipart(fields or {}, files)
        self.conn = http.client.HTTPConnection(API_HOST, API_PORT, timeout=120)
        self.conn.request(method, "/api" + path, body=data, headers={
            "Accept": "text/event-stream", "Authorization": "Bearer " + token, "Content-Type": ctype,
            "X-Forwarded-For": rand_ip()})
        self.resp = self.conn.getresponse()
        self.status = self.resp.status
        self.ctype = self.resp.getheader("Content-Type", "")
        self.events, self.body = [], None
        self.started, self.ended = threading.Event(), threading.Event()
        self.token_seen = threading.Event()
        self.ended_at = None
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
                if ev.get("type") == "started":
                    self.started.set()
                if ev.get("type") in ("token", "thinking", "done", "error"):
                    self.token_seen.set()
        except Exception:
            pass
        finally:
            self.ended_at = time.time()
            self.started.set()
            self.token_seen.set()
            self.ended.set()

    def tokens(self):
        return sum(1 for e in self.events if e.get("type") == "token")

    def wait_tokens(self, n, timeout=30):
        deadline = time.time() + timeout
        while time.time() < deadline and self.tokens() < n and not self.ended.is_set():
            time.sleep(0.1)
        return self.tokens() >= n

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

    def first(self, t):
        return next((e for e in self.events if e.get("type") == t), None)

    def done(self):
        return self.first("done")


def send(token, chat_id, content, durable=False, model=None, client_id=None, files=()):
    fields = {"content": content}
    if durable:
        fields["durable"] = "1"
    if model:
        fields["model"] = model
    if client_id:
        fields["client_message_id"] = client_id
    return Stream(token, f"/chats/{chat_id}/messages", fields=fields, files=files)


def regenerate(token, chat_id, msg_id, content, **extra):
    return Stream(token, f"/chats/{chat_id}/messages/{msg_id}", method="PATCH",
                  json_body={"content": content, **extra})


def stop(token, chat_id, assistant_id=None):
    return call("POST", f"/chats/{chat_id}/stop", token,
                body={"assistant_message_id": assistant_id} if assistant_id else {})


def complete_turn(token, chat_id, content, **kw):
    st = send(token, chat_id, content, **kw).wait()
    d = st.done()
    if st.status != 200 or not d:
        raise RuntimeError(f"turn failed: {st.status} {st.body or st.types()}")
    return d["message_id"], st


def wait_until(pred, timeout=20, step=0.5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        v = pred()
        if v:
            return v
        time.sleep(step)
    return pred()


# ---------------------------------------------------------------------------
section("F001 durable reply survives a dropped connection")

tok, uid = fresh_user(1000)
chat = new_chat(tok)
bal0, led0 = balance_of(tok), ledger_count(uid)
st = send(tok, chat, "[fake:slow] durable one", durable=True)
st.started.wait(20)
started = st.first("started") or {}
aid = started.get("assistant_message_id")
check("F001 durable send: first event is `started` with chat_id, user_message_id, assistant_message_id",
      st.status == 200 and st.types()[:1] == ["started"] and started.get("chat_id") == chat
      and started.get("user_message_id") and aid, f"status={st.status} first={st.events[:1]}")
st.wait_tokens(3)
m = wait_until(lambda: (lambda x: x if x and len(x.get("content") or "") > 0 else None)(message(tok, chat, aid)), timeout=6)
_, d = get_chat(tok, chat)
check("F001 while generating: GET shows the reply with status streaming, partial content, chat streaming: true",
      m and m.get("status") == "streaming" and "tick" in (m.get("content") or "") and d.get("streaming") is True,
      f"status={(m or {}).get('status')} content={(m or {}).get('content')!r} streaming={d.get('streaming')}")
check("F001 the open-stream slot is held while generating (1 open)", open_streams(uid) == 1, f"open={open_streams(uid)}")

st.abort()
time.sleep(1.5)
len_a = len((message(tok, chat, aid) or {}).get("content") or "")
time.sleep(4)
len_b = len((message(tok, chat, aid) or {}).get("content") or "")
check("F001 after the client disconnects the saved content keeps growing (progress saves)", len_b > len_a,
      f"{len_a} -> {len_b} chars")
check("F001 the slot stays held after the client left (generation still running)", open_streams(uid) == 1,
      f"open={open_streams(uid)}")
check("F001 nothing billed before the reply ends", ledger_count(uid) == led0, f"ledger {led0}->{ledger_count(uid)}")

final = wait_until(lambda: (lambda x: x if x and x.get("status") != "streaming" else None)(message(tok, chat, aid)),
                   timeout=90, step=2)
check("F001 the reply finishes on its own: status done, all 60 ticks saved",
      final and final.get("status") == "done" and "tick60" in (final.get("content") or ""),
      f"status={(final or {}).get('status')} tail={str((final or {}).get('content'))[-30:]!r}")
check("F001 billed exactly once: one ledger row, one usage row, credits_deducted > 0, balance dropped",
      ledger_count(uid) == led0 + 1 and usage_rows(aid) == 1 and (final or {}).get("credits_deducted", 0) > 0
      and balance_of(tok) < bal0, f"ledger {led0}->{ledger_count(uid)} usage={usage_rows(aid)} "
      f"credits={(final or {}).get('credits_deducted')}")
check("F001 the slot is released when generation really ends", wait_until(lambda: open_streams(uid) == 0, 10),
      f"open={open_streams(uid)}")
_, d = get_chat(tok, chat)
check("F001 afterwards: chat streaming: false, message_count 2", d.get("streaming") is False and d.get("message_count") == 2,
      f"streaming={d.get('streaming')} count={d.get('message_count')}")

# Regression (seen by web): a progress save once wrote `sources` past the model's `array` cast, and
# GET /chats/{id} then 500'd on json_decode. A searching durable reply, read mid-stream and at the end.
st = send(tok, chat, f"[fake:search] [fake:slow] latest potato news {RUN}", durable=True)
st.started.wait(20)
said = (st.first("started") or {}).get("assistant_message_id")
st.wait_tokens(3)
time.sleep(2)  # past one progress save, which now carries the sources
s_mid, d_mid = get_chat(tok, chat)
m_mid = next((m for m in (d_mid or {}).get("messages", []) if m.get("id") == said), {}) if isinstance(d_mid, dict) else {}
check("F001 GET mid-stream of a searching durable reply -> 200, status streaming, sources saved as a list",
      s_mid == 200 and m_mid.get("status") == "streaming" and isinstance(m_mid.get("sources"), list) and len(m_mid["sources"]) > 0
      and "sources" in st.types(), f"status={s_mid} msg_status={m_mid.get('status')} sources={str(m_mid.get('sources'))[:80]}")
stop(tok, chat, said)
st.wait(15)
s_end, d_end = get_chat(tok, chat)
m_end = next((m for m in (d_end or {}).get("messages", []) if m.get("id") == said), {}) if isinstance(d_end, dict) else {}
check("F001 GET after the final save of that reply -> 200 with the sources kept",
      s_end == 200 and m_end.get("status") == "stopped" and len(m_end.get("sources") or []) > 0,
      f"status={s_end} msg_status={m_end.get('status')} sources={len(m_end.get('sources') or [])}")

# JSON body form of the flag.
st = Stream(tok, f"/chats/{chat}/messages", json_body={"content": "json durable", "durable": True}).wait()
check("F001 JSON {durable: true} works too: started ... done with message_id == assistant_message_id, status done",
      st.types()[:1] == ["started"] and (st.done() or {}).get("message_id") == (st.first("started") or {}).get("assistant_message_id")
      and (st.done() or {}).get("status") == "done", f"types={st.types()[:2]} done={st.done()}")


# ---------------------------------------------------------------------------
section("F037 stop endpoint")

tok, uid = fresh_user(1000)
chat = new_chat(tok)
led0 = ledger_count(uid)
st = send(tok, chat, "[fake:slow] stop me", durable=True)
st.started.wait(20)
aid = (st.first("started") or {}).get("assistant_message_id")
st.wait_tokens(3)
t_req = time.time()
s, b = stop(tok, chat, aid)
t0 = time.time()
check("F037 stop with assistant_message_id during a durable reply -> 200 {stopped: true}",
      s == 200 and b == {"stopped": True}, f"status={s} body={b}")
st.wait(10)
done = st.done() or {}
# [fake:slow] sends a token every second and the flag is checked between tokens, so up to
# ~1 s passes before the next check, then the partial reply is saved and billed.
check("F037 the open stream ends with done, status stopped, within 2.5 s of the stop answer",
      done.get("status") == "stopped" and done.get("message_id") == aid and st.ended_at and st.ended_at - t0 < 2.5,
      f"done={ {k: done.get(k) for k in ('status', 'message_id')} } stop call={t0 - t_req:.2f}s then end after {(st.ended_at or 0) - t0:.2f}s")
m = message(tok, chat, aid) or {}
check("F037 the partial reply is kept with status stopped and billed once",
      m.get("status") == "stopped" and "tick1" in (m.get("content") or "") and "tick30" not in (m.get("content") or "")
      and (m.get("credits_deducted") or 0) > 0 and ledger_count(uid) == led0 + 1,
      f"status={m.get('status')} content={m.get('content')!r} credits={m.get('credits_deducted')}")
check("F037 the slot is released after a stop", wait_until(lambda: open_streams(uid) == 0, 10), f"open={open_streams(uid)}")

s, b = stop(tok, chat, aid)
check("F037 stopping a finished reply -> 200 {stopped: false}", s == 200 and b == {"stopped": False}, f"{s} {b}")
s, b = stop(tok, chat)
check("F037 chat-wide stop with nothing streaming -> 200 {stopped: false}", s == 200 and b == {"stopped": False}, f"{s} {b}")
other_tok, _ = fresh_user(10)
s, b = stop(other_tok, chat)
check("F037 another user's chat -> 404 NOT_FOUND", s == 404 and code_of(b) == "NOT_FOUND", f"{s} {b}")
s, b = stop(tok, "not-a-chat-id")
check("F037 a malformed chat id -> 404 NOT_FOUND (not 500)", s == 404 and code_of(b) == "NOT_FOUND", f"{s} {b}")

# A flag left behind (set again for the finished run) must never stop the next reply.
php(f"Illuminate\\Support\\Facades\\Redis::connection()->setex('chat:stop:{aid}',900,'1');echo '@@1';")
s, _ = stop(tok, chat)  # chat-wide, nothing streaming: sets nothing
nid, nst = complete_turn(tok, chat, "next reply after a stale flag", durable=True)
check("F037 a stale flag (old run + chat-wide stop with nothing streaming) does not stop the next reply",
      (nst.done() or {}).get("status") == "done" and (message(tok, chat, nid) or {}).get("status") == "done",
      f"done={(nst.done() or {}).get('status')}")

# Non-durable streams can be stopped chat-wide.
st = send(tok, chat, "[fake:slow] old client, stop me")
st.wait_tokens(2)
s, b = stop(tok, chat)
st.wait(10)
done = st.done() or {}
check("F037 non-durable stream: chat-wide stop -> stopped: true, stream ends with done status stopped, message saved stopped",
      b == {"stopped": True} and done.get("status") == "stopped"
      and (message(tok, chat, done.get("message_id")) or {}).get("status") == "stopped" and "started" not in st.types(),
      f"stop={b} done={done.get('status')} types={st.types()[:2]}")


# ---------------------------------------------------------------------------
section("F001 non-durable behaviour unchanged")

tok, uid = fresh_user(500)
chat = new_chat(tok)
st = send(tok, chat, f"[fake:nd-{RUN}] [fake:slow] old app abort")
st.wait_tokens(2)
st.abort()
check("F001 non-durable: a client abort frees the slot within 20 s", wait_until(lambda: open_streams(uid) == 0, 20),
      f"open={open_streams(uid)}")
check("F001 non-durable: generation stopped (fakeai saw the backend hang up)",
      wait_until(lambda: any(c.get("status") == "client_disconnected" and c.get("marker") == f"nd-{RUN}" for c in fake_calls()), 10))
_, d = get_chat(tok, chat)
reply = next((m for m in d["messages"] if m["role"] == "assistant"), {})
n1 = len(reply.get("content") or "")
time.sleep(3)
_, d = get_chat(tok, chat)
reply2 = next((m for m in d["messages"] if m["role"] == "assistant"), {})
check("F001 non-durable: partial reply saved once at the end (status stopped), no `started` event, and it does not grow",
      reply.get("status") == "stopped" and "tick1" in (reply.get("content") or "") and len(reply2.get("content") or "") == n1
      and "started" not in st.types(), f"status={reply.get('status')} {n1} -> {len(reply2.get('content') or '')}")
st = send(tok, chat, "plain old send").wait()
check("F001 non-durable normal send: no `started`, done carries status done and the route fields",
      "started" not in st.types() and (st.done() or {}).get("status") == "done"
      and (st.done() or {}).get("route_reason") == "manual", f"types={st.types()[:2]} done={st.done()}")


# ---------------------------------------------------------------------------
section("F001 retries, regenerate, STREAM_LIMIT, STREAM_INTERRUPTED")

tok, uid = fresh_user(1000)
chat = new_chat(tok)
cid = "p2-" + uuid.uuid4().hex[:10]
st = send(tok, chat, "[fake:slow] retry me", durable=True, client_id=cid)
st.started.wait(20)
aid = (st.first("started") or {}).get("assistant_message_id")
led0 = ledger_count(uid)
st2 = send(tok, chat, "[fake:slow] retry me", durable=True, client_id=cid)
check("F001 a resend with the same client_message_id while generating -> 409 REPLY_IN_PROGRESS with assistant_message_id",
      st2.status == 409 and code_of(st2.body) == "REPLY_IN_PROGRESS" and st2.body.get("assistant_message_id") == aid,
      f"status={st2.status} body={st2.body}")
_, d = get_chat(tok, chat)
check("F001 the REPLY_IN_PROGRESS retry wrote nothing (still 1 user + 1 assistant)",
      len(d["messages"]) == 2, f"messages={len(d['messages'])}")
stop(tok, chat, aid)
st.wait(10)
st3 = send(tok, chat, "[fake:slow] retry me", durable=True, client_id=cid)
check("F001 after it stopped, the same client_message_id -> 409 DUPLICATE_MESSAGE_ID (unchanged)",
      st3.status == 409 and code_of(st3.body) == "DUPLICATE_MESSAGE_ID", f"status={st3.status} body={st3.body}")
check("F001 billed once for the stopped reply, nothing for the two retries", ledger_count(uid) == led0 + 1,
      f"ledger {led0}->{ledger_count(uid)}")

# An errored durable reply: kept with error_code; a retry answers the same user message again.
chat_e = new_chat(tok)
cid_e = "p2-" + uuid.uuid4().hex[:10]
st = send(tok, chat_e, "transient [fake:error]", durable=True, client_id=cid_e).wait()
err = st.first("error") or {}
eaid = (st.first("started") or {}).get("assistant_message_id")
m = message(tok, chat_e, eaid) or {}
check("F001 provider error on a durable reply: error frame, message saved with status error + error_code PROVIDER_ERROR",
      err.get("code") == "PROVIDER_ERROR" and m.get("status") == "error" and m.get("error_code") == "PROVIDER_ERROR",
      f"error={err} msg_status={m.get('status')} code={m.get('error_code')}")
# A durable reply can share its user message's millisecond; force that, so the retry must not miss it.
php(f"$c=Illuminate\\Support\\Facades\\DB::connection('mongodb')->getCollection('messages');"
    f"$u=$c->findOne(['chat_id'=>'{chat_e}','role'=>'user']);"
    f"$c->updateMany(['chat_id'=>'{chat_e}','role'=>'assistant'],['$set'=>['created_at'=>$u['created_at']]]);echo '@@1';")
# The provider recovers (strip the marker from the stored user message), then the client retries.
php(f"App\\Models\\Message::where('chat_id','{chat_e}')->where('role','user')->update(['content'=>'transient']);echo '@@1';")
st = send(tok, chat_e, "transient", durable=True, client_id=cid_e).wait()
_, d = get_chat(tok, chat_e)
check("F001 retrying an errored reply with its client_message_id answers it again (errored reply replaced, 2 messages)",
      st.status == 200 and (st.done() or {}).get("status") == "done" and len(d["messages"]) == 2
      and d["messages"][1].get("status") == "done" and d.get("message_count") == 2,
      f"status={st.status} body={st.body} msgs={[(m['role'], m.get('status')) for m in d['messages']]} count={d.get('message_count')}")

# Regenerate with durable. The first reply is forced into its user message's millisecond, which a
# strict `created_at >` boundary used to miss (reply left behind, history ending on an assistant turn).
chat_r = new_chat(tok)
complete_turn(tok, chat_r, "regenerate this", durable=True)
php(f"$c=Illuminate\\Support\\Facades\\DB::connection('mongodb')->getCollection('messages');"
    f"$u=$c->findOne(['chat_id'=>'{chat_r}','role'=>'user']);"
    f"$c->updateMany(['chat_id'=>'{chat_r}','role'=>'assistant'],['$set'=>['created_at'=>$u['created_at']]]);echo '@@1';")
_, d = get_chat(tok, chat_r)
umid = d["messages"][0]["id"]
st = regenerate(tok, chat_r, umid, "regenerate this", durable=True).wait()
started = st.first("started") or {}
_, d = get_chat(tok, chat_r)
check("F001 durable regenerate: started (user_message_id = the edited message) ... done; reply is_branch_root, status done",
      started.get("user_message_id") == umid and (st.done() or {}).get("message_id") == started.get("assistant_message_id")
      and len(d["messages"]) == 2 and d["messages"][1].get("is_branch_root") is True and d["messages"][1].get("status") == "done",
      f"started={started} msgs={len(d['messages'])}")
rid = "p2-r-" + uuid.uuid4().hex[:8]
st = regenerate(tok, chat_r, umid, "[fake:slow] regenerate this", durable=True, client_message_id=rid)
st.started.wait(20)
raid = (st.first("started") or {}).get("assistant_message_id")
st2 = regenerate(tok, chat_r, umid, "[fake:slow] regenerate this", durable=True, client_message_id=rid)
_, d = get_chat(tok, chat_r)
check("F001 regenerate retry while generating -> 409 REPLY_IN_PROGRESS, nothing edited or deleted",
      st2.status == 409 and code_of(st2.body) == "REPLY_IN_PROGRESS" and st2.body.get("assistant_message_id") == raid
      and len(d["messages"]) == 2, f"status={st2.status} body={st2.body} msgs={len(d['messages'])}")
stop(tok, chat_r, raid)
st.wait(10)
check("F001 stopping a durable regenerate -> done status stopped", (st.done() or {}).get("status") == "stopped", f"{st.done()}")

# STREAM_LIMIT still counts durable streams whose clients left.
tok2, uid2 = fresh_user(1000)
chats = [new_chat(tok2) for _ in range(3)]
a = send(tok2, chats[0], "[fake:slow] one", durable=True)
b_ = send(tok2, chats[1], "[fake:slow] two", durable=True)
a.wait_tokens(1)
b_.wait_tokens(1)
a.abort()
b_.abort()
time.sleep(3)
c = send(tok2, chats[2], "third")
check("F001 STREAM_LIMIT counts durable streams after their clients left: 2 open, 3rd -> 429 STREAM_LIMIT",
      open_streams(uid2) == 2 and c.status == 429 and code_of(c.body) == "STREAM_LIMIT", f"open={open_streams(uid2)} third={c.status}")
for ch in chats[:2]:
    stop(tok2, ch)
check("F001 stopping both frees both slots", wait_until(lambda: open_streams(uid2) == 0, 10), f"open={open_streams(uid2)}")
_, d = get_chat(tok2, chats[0])
check("F001 a durable reply stopped after its client left is saved stopped",
      d["messages"][-1].get("status") == "stopped", f"status={d['messages'][-1].get('status')}")

# A reply stuck in streaming for > 10 min (worker killed) reads as STREAM_INTERRUPTED.
chat_s = new_chat(tok)
stuck = php(f"$m=App\\Models\\Message::create(['chat_id'=>'{chat_s}','role'=>'assistant','content'=>'half','status'=>'streaming']);"
            f"Illuminate\\Support\\Facades\\DB::connection('mongodb')->getCollection('messages')->updateOne("
            f"['_id'=>new MongoDB\\BSON\\ObjectId((string)$m->_id)],"
            f"['$set'=>['updated_at'=>new MongoDB\\BSON\\UTCDateTime((time()-660)*1000),'created_at'=>new MongoDB\\BSON\\UTCDateTime((time()-660)*1000)]]);"
            f"echo '@@'.json_encode((string)$m->_id);")
fresh = php(f"$m=App\\Models\\Message::create(['chat_id'=>'{chat_s}','role'=>'assistant','content'=>'live','status'=>'streaming']);"
            f"echo '@@'.json_encode((string)$m->_id);")
_, d = get_chat(tok, chat_s)
ms = {m["id"]: m for m in d["messages"]}
check("F001 a reply stuck in streaming > 10 min reads as status error, error_code STREAM_INTERRUPTED",
      ms.get(stuck, {}).get("status") == "error" and ms.get(stuck, {}).get("error_code") == "STREAM_INTERRUPTED",
      f"{ms.get(stuck)}")
check("F001 a recent streaming reply is left alone (still streaming, chat streaming: true)",
      ms.get(fresh, {}).get("status") == "streaming" and d.get("streaming") is True, f"{ms.get(fresh, {}).get('status')}")
php(f"App\\Models\\Message::where('_id','{fresh}')->update(['status'=>'done']);echo '@@1';")


# ---------------------------------------------------------------------------
section("G01 model transparency")

tok, uid = fresh_user(1000)
chat = new_chat(tok)
mid, st = complete_turn(tok, chat, "manual pick please", model=MANUAL_MODEL)
m = message(tok, chat, mid) or {}
check("G01 manual: no model_route event; done and GET carry model, model_name, requested_model, route_reason manual",
      "model_route" not in st.types() and m.get("model") == MANUAL_MODEL and m.get("model_name")
      and m.get("requested_model") == MANUAL_MODEL and m.get("route_reason") == "manual"
      and (st.done() or {}).get("route_reason") == "manual",
      f"types={sorted(set(st.types()))} msg={ {k: m.get(k) for k in ('model', 'model_name', 'requested_model', 'route_reason')} }")

mid, st = complete_turn(tok, chat, "[fake:code] write a function that sorts a list", model="auto", durable=True)
m = message(tok, chat, mid) or {}
route = st.first("model_route") or {}
types = st.types()
check("G01 auto: model_route after started and before the first token, with requested_model auto, route_reason auto",
      route.get("route_reason") == "auto" and route.get("requested_model") == "auto" and route.get("model") and route.get("model_name")
      and types.index("model_route") == 1 and types.index("model_route") < types.index("token"),
      f"route={route} order={types[:4]}")
check("G01 auto: GET stores the routed model with requested_model auto, route_reason auto",
      m.get("route_reason") == "auto" and m.get("requested_model") == "auto" and m.get("model") == route.get("model")
      and m.get("model_name") == route.get("model_name"), f"{ {k: m.get(k) for k in ('model', 'requested_model', 'route_reason')} }")

png = tiny_png()
mid, st = complete_turn(tok, chat, "what is in this picture?", model=MANUAL_MODEL,
                        files=[("files[]", "p.png", "image/png", png)])
m = message(tok, chat, mid) or {}
route = st.first("model_route") or {}
check("G01 vision swap: model_route route_reason vision_swap, requested_model is the pick, model is the vision model",
      route.get("route_reason") == "vision_swap" and route.get("requested_model") == MANUAL_MODEL
      and route.get("model") and route.get("model") != MANUAL_MODEL, f"route={route} types={st.types()[:3]}")
check("G01 vision swap: GET stores it", m.get("route_reason") == "vision_swap" and m.get("requested_model") == MANUAL_MODEL
      and m.get("model") == route.get("model"), f"{ {k: m.get(k) for k in ('model', 'requested_model', 'route_reason')} }")

st = send(tok, chat, "make the background blue", model=MANUAL_MODEL, files=[("files[]", "e.png", "image/png", png)]).wait()
route, done = st.first("model_route") or {}, st.done() or {}
check("G01 image edit = fallback: model_route then done with route_reason fallback and the edit model",
      route.get("route_reason") == "fallback" and done.get("route_reason") == "fallback" and done.get("requested_model") == MANUAL_MODEL
      and done.get("model_used") != MANUAL_MODEL, f"route={route} done={ {k: done.get(k) for k in ('model_used', 'route_reason')} }")

legacy = php(f"$m=App\\Models\\Message::create(['chat_id'=>'{chat}','role'=>'assistant','content'=>'old','model'=>'{MANUAL_MODEL}']);"
             f"echo '@@'.json_encode((string)$m->_id);")
m = message(tok, chat, legacy) or {}
check("G01 a pre-Phase-2 message: status done, model_name filled from the catalogue, requested_model/route_reason null",
      m.get("status") == "done" and m.get("model_name") and m.get("requested_model") is None and m.get("route_reason") is None, f"{m}")


# ---------------------------------------------------------------------------
section("F024 cost estimate: POST /chats/estimate")

tok, uid = fresh_user(1000)
chat = new_chat(tok)
complete_turn(tok, chat, "some history first", model=MANUAL_MODEL)
bal0, led0 = balance_of(tok), ledger_count(uid)
s, e1 = call("POST", "/chats/estimate", tok, body={"chat_id": chat, "model": MANUAL_MODEL, "content": "how are you"})
call("POST", "/chats/estimate", tok, body={"chat_id": chat, "model": "auto", "content": f"[fake:est-{RUN}] auto estimate, no classifier"})
check("F024 manual model: 200, tight number (min == max, not a range), model_resolved = the pick",
      s == 200 and e1["credits_min"] == e1["credits_max"] > 0 and e1["is_range"] is False and e1["model_resolved"] == MANUAL_MODEL
      and {"balance", "free_topup", "affordable", "assumed_output_tokens"} <= set(e1), f"{s} {e1}")
s, ea = call("POST", "/chats/estimate", tok, body={"chat_id": chat, "model": "auto", "content": "please write me a poem about the sea"})
check("F024 Auto: a range (min < max), model_resolved null", s == 200 and ea["is_range"] is True and ea["credits_min"] < ea["credits_max"]
      and ea["model_resolved"] is None, f"{s} {ea}")
s, eimg = call("POST", "/chats/estimate", tok, body={"chat_id": chat, "model": MANUAL_MODEL, "content": "how are you",
                                                      "attachments": [{"mime": "image/png", "size": 50000}]})
check("F024 an image attachment changes it: vision swap model_resolved, different number",
      s == 200 and eimg["model_resolved"] != MANUAL_MODEL and eimg["credits_max"] != e1["credits_max"], f"{s} {eimg}")
s, edoc = call("POST", "/chats/estimate", tok, body={"chat_id": chat, "model": MANUAL_MODEL, "content": "how are you",
                                                      "attachments": [{"mime": "text/plain", "size": 40000}]})
check("F024 a document attachment raises it", s == 200 and edoc["credits_max"] > e1["credits_max"], f"{edoc['credits_max']} vs {e1['credits_max']}")
s, esr = call("POST", "/chats/estimate", tok, body={"chat_id": chat, "model": MANUAL_MODEL, "content": "how are you", "web_search": True})
check("F024 web_search raises it", s == 200 and esr["credits_max"] > e1["credits_max"], f"{esr['credits_max']} vs {e1['credits_max']}")
s, enew = call("POST", "/chats/estimate", tok, body={"model": MANUAL_MODEL, "content": "how are you"})
check("F024 without chat_id (new chat): cheaper than with history", s == 200 and enew["credits_max"] < e1["credits_max"], f"{s} {enew}")
check("F024 no side effects: no charge, no ledger row, no provider call",
      balance_of(tok) == bal0 and ledger_count(uid) == led0 and not any(c.get("marker") == f"est-{RUN}" for c in fake_calls()),
      f"balance {bal0}->{balance_of(tok)} calls={[c.get('mode') for c in fake_calls() if c.get('marker') == f'est-{RUN}']}")
s, b = call("POST", "/chats/estimate", tok, body={"model": "no-such-model", "content": "x"})
check("F024 an unknown model -> 404 MODEL_NOT_FOUND (same as a send)", s == 404 and code_of(b) == "MODEL_NOT_FOUND", f"{s} {b}")
other_tok, _ = fresh_user(10)
s, b = call("POST", "/chats/estimate", other_tok, body={"chat_id": chat, "model": MANUAL_MODEL, "content": "x"})
check("F024 another user's chat_id -> 404 NOT_FOUND", s == 404 and code_of(b) == "NOT_FOUND", f"{s} {b}")
s, b = call("POST", "/chats/estimate", tok, body={"model": MANUAL_MODEL, "attachments": "nope"})
check("F024 bad input -> 422 VALIDATION_ERROR", s == 422 and code_of(b) == "VALIDATION_ERROR", f"{s} {b}")
utok, _ = fresh_user(5, verified=False)
s, b = call("POST", "/chats/estimate", utok, body={"model": MANUAL_MODEL, "content": "x"})
check("F024 an unverified account can estimate (200), and gets no free_topup", s == 200 and b.get("free_topup") is None, f"{s} {b}")

# Parity with the real gate: affordable == the send passes preflight.
ptok, puid = fresh_user(1000)
pchat = new_chat(ptok)
complete_turn(ptok, pchat, "parity history", model=MANUAL_MODEL)
_, pe = call("POST", "/chats/estimate", ptok, body={"chat_id": pchat, "model": MANUAL_MODEL, "content": "parity check"})
reserve = php("echo '@@'.json_encode((float)(App\\Models\\CreditsConfig::first()?->reserve_percent ?? 20));")
need = pe["credits_max"] * (1 + reserve / 100)
php(f"App\\Models\\UserCredit::where('user_id',{puid})->update(['balance'=>{need - 0.05}]);echo '@@1';")
_, pe_low = call("POST", "/chats/estimate", ptok, body={"chat_id": pchat, "model": MANUAL_MODEL, "content": "parity check"})
st_low = send(ptok, pchat, "parity check", model=MANUAL_MODEL)
php(f"App\\Models\\UserCredit::where('user_id',{puid})->update(['balance'=>{need + 0.05}]);echo '@@1';")
_, pe_ok = call("POST", "/chats/estimate", ptok, body={"chat_id": pchat, "model": MANUAL_MODEL, "content": "parity check"})
st_ok = send(ptok, pchat, "parity check", model=MANUAL_MODEL).wait()
check("F024 estimate matches the real gate: just below -> affordable false and the send gets 402; just above -> true and 200",
      pe_low["affordable"] is False and st_low.status == 402 and pe_ok["affordable"] is True and st_ok.status == 200,
      f"need={need:.4f} low=({pe_low['affordable']},{st_low.status}) ok=({pe_ok['affordable']},{st_ok.status})")

floor = php("echo '@@'.json_encode((float)(App\\Models\\CreditsConfig::first()?->daily_credit_grant ?? 50));")
ftok, fuid = fresh_user(round(floor / 2, 2))
_, fe = call("POST", "/chats/estimate", ftok, body={"model": MANUAL_MODEL, "content": "x"})
ft = fe.get("free_topup") or {}
check("F024 free_topup: a balance under the daily floor shows {amount: floor - balance, at: ISO8601 in the next 24 h}",
      abs((ft.get("amount") or 0) - (floor - round(floor / 2, 2))) < 0.01 and isinstance(ft.get("at"), str) and "T" in ft["at"],
      f"floor={floor} free_topup={ft}")
check("F024 free_topup is null at or above the floor (balance 1000)", e1.get("free_topup") is None, f"{e1.get('free_topup')}")

php(f"for($i=0;$i<60;$i++){{Illuminate\\Support\\Facades\\RateLimiter::hit('rate:estimate:{uid}',60);}}echo '@@1';")
s, b = call("POST", "/chats/estimate", tok, body={"model": MANUAL_MODEL, "content": "x"})
check("F024 own limiter: the 61st call in a minute -> 429 RATE_LIMIT_EXCEEDED with retry_after_seconds",
      s == 429 and code_of(b) == "RATE_LIMIT_EXCEEDED" and 0 < (b.get("retry_after_seconds") or 0) <= 60, f"{s} {b}")
st = send(tok, chat, "sending still works while estimates are limited").wait()
check("F024 the estimate limiter does not touch sending", st.status == 200 and st.done(), f"{st.status}")


# ---------------------------------------------------------------------------
section("F035 custom instructions")

tok, uid = fresh_user(500)
s, b = call("GET", "/user/settings", tok)
check("F035 GET /user/settings: custom_instructions defaults to {enabled: false, about_you: '', response_style: ''}",
      s == 200 and b.get("custom_instructions") == {"enabled": False, "about_you": "", "response_style": ""}, f"{b.get('custom_instructions')}")
ci = {"enabled": True, "about_you": "I grow potatoes in Tasmania.", "response_style": "Answer like a pirate."}
s, b = call("PUT", "/user/settings", tok, body={"custom_instructions": ci})
check("F035 PUT round-trips", s == 200 and b.get("custom_instructions") == ci, f"{s} {b.get('custom_instructions') if isinstance(b, dict) else b}")
s, b = call("GET", "/user/settings", tok)
check("F035 GET after PUT returns it", b.get("custom_instructions") == ci, f"{b.get('custom_instructions')}")
s, b = call("PUT", "/user/settings", tok, body={"custom_instructions": {"about_you": "x" * 1501}})
check("F035 about_you over 1500 chars -> 422 VALIDATION_ERROR with errors['custom_instructions.about_you'], nothing saved",
      s == 422 and code_of(b) == "VALIDATION_ERROR" and "custom_instructions.about_you" in (b.get("errors") or {})
      and call("GET", "/user/settings", tok)[1].get("custom_instructions") == ci, f"{s} {b}")
s, b = call("PUT", "/user/settings", tok, body={"custom_instructions": {"response_style": "y" * 1501}})
check("F035 response_style over 1500 chars -> 422", s == 422 and "custom_instructions.response_style" in (b.get("errors") or {}), f"{s}")
s, b = call("PUT", "/user/settings", tok, body={"custom_instructions": {"about_you": "a" * 1500}})
check("F035 exactly 1500 chars is accepted; a partial object keeps the other fields",
      s == 200 and b["custom_instructions"]["about_you"] == "a" * 1500 and b["custom_instructions"]["response_style"] == ci["response_style"]
      and b["custom_instructions"]["enabled"] is True, f"{s}")
call("PUT", "/user/settings", tok, body={"custom_instructions": ci})

chat = new_chat(tok)
call("PATCH", f"/chats/{chat}", tok, body={"system_prompt": f"CHAT-PROMPT-{RUN}"})
complete_turn(tok, chat, "hello with instructions")
sys_text = next((c.get("system") or "" for c in reversed(fake_calls()) if c.get("mode") == "chat" and f"CHAT-PROMPT-{RUN}" in (c.get("system") or "")), "")
check("F035 send: the provider's system prompt carries the delimited block with both texts",
      "<user_custom_instructions>" in sys_text and "potatoes in Tasmania" in sys_text and "like a pirate" in sys_text, sys_text[:300])
check("F035 order: custom instructions before the chat's own system prompt",
      0 <= sys_text.find("<user_custom_instructions>") < sys_text.find(f"CHAT-PROMPT-{RUN}"), sys_text[:300])
_, d = get_chat(tok, chat)
regenerate(tok, chat, d["messages"][0]["id"], "hello with instructions").wait()
sys_text = next((c.get("system") or "" for c in reversed(fake_calls()) if c.get("mode") == "chat" and f"CHAT-PROMPT-{RUN}" in (c.get("system") or "")), "")
check("F035 regenerate: the block reaches the provider too", "potatoes in Tasmania" in sys_text, sys_text[:200])
call("PUT", "/user/settings", tok, body={"custom_instructions": {"enabled": False}})
complete_turn(tok, chat, "hello without instructions")
sys_text = next((c.get("system") or "" for c in reversed(fake_calls()) if c.get("mode") == "chat" and f"CHAT-PROMPT-{RUN}" in (c.get("system") or "")), "")
check("F035 disabled: nothing is added (texts kept for later)",
      "user_custom_instructions" not in sys_text and call("GET", "/user/settings", tok)[1]["custom_instructions"]["about_you"] == ci["about_you"],
      sys_text[:200])


# ---------------------------------------------------------------------------
section("F030 automatic titles")

tok, uid = fresh_user(500)
first = f"Tell T{RUN} about growing potatoes in cold climates, especially frost"
expected_title = f"Fake Title Tell T{RUN} about"
chat = new_chat(tok, title=first[:60])
led0 = ledger_count(uid)
st = send(tok, chat, first, durable=True).wait()
s, d = get_chat(tok, chat)
check("F030 right after the first reply: title_pending true (or the title is already written)",
      d.get("title_pending") is True or str(d.get("title")).startswith("Fake Title"), f"pending={d.get('title_pending')} title={d.get('title')}")
titled = wait_until(lambda: (lambda x: x if x.get("title") == expected_title else None)(get_chat(tok, chat)[1]), timeout=20, step=1)
check("F030 the title is set by the job within 20 s", titled and titled.get("title") == expected_title
      and titled.get("title_pending") is False, f"title={(titled or get_chat(tok, chat)[1]).get('title')}")
s, lst = call("GET", "/chats", tok)
check("F030 GET /chats lists the new title with title_pending false",
      any(c.get("id") == chat and c.get("title") == expected_title and c.get("title_pending") is False for c in lst.get("data", [])))
calls = fake_calls()
check("F030 one title call went to CHAT_TITLE_MODEL (mode title), and the user was billed for the reply only",
      sum(1 for c in calls if c.get("mode") == "title" and f"T{RUN}" in (c.get("reply") or "")) == 1 and ledger_count(uid) == led0 + 1,
      f"title calls={[c.get('reply') for c in calls if c.get('mode') == 'title']} ledger {led0}->{ledger_count(uid)}")
complete_turn(tok, chat, "and in hot climates?")
time.sleep(5)
check("F030 the second reply does not retitle", get_chat(tok, chat)[1].get("title") == expected_title
      and sum(1 for c in fake_calls() if c.get("mode") == "title" and f"T{RUN}" in (c.get("reply") or "")) == 1)

renamed = new_chat(tok, title=f"How R{RUN} store potatoes over winter")
call("PATCH", f"/chats/{renamed}", tok, body={"title": "My potato notes"})
complete_turn(tok, renamed, f"How R{RUN} store potatoes over winter")
time.sleep(8)
check("F030 a chat the user renamed is never retitled (and no title call is made)",
      get_chat(tok, renamed)[1].get("title") == "My potato notes"
      and not any(c.get("mode") == "title" and f"R{RUN}" in (c.get("reply") or "") for c in fake_calls()),
      f"title={get_chat(tok, renamed)[1].get('title')}")
custom = new_chat(tok, title="Something the user typed")
complete_turn(tok, custom, "hello there friend")
time.sleep(5)
check("F030 a title that is not the automatic one is left alone", get_chat(tok, custom)[1].get("title") == "Something the user typed")
nc = new_chat(tok, title="New Chat")
complete_turn(tok, nc, "[fake:title-error] what is a good fertiliser")
time.sleep(6)
_, d = get_chat(tok, nc)
check("F030 a failed title call leaves the title and clears title_pending", d.get("title") == "New Chat" and d.get("title_pending") is False,
      f"title={d.get('title')} pending={d.get('title_pending')}")


# ---------------------------------------------------------------------------
print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
