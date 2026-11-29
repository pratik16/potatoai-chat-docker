"""Phase 4 checks (replica F003/A08 search, F007 temporary chat, F013 file types, G03 context
notice + continue-summary, F011 memory, F038 credit packs + expiry, §8 subscription code removed)
against the LOCALTEST stack only.

Run after `localtest/up.ps1`:  python -I phase4.py            (all sections)
                               python -I phase4.py s1 s5     (only those sections)
Stdlib only. Refuses to run against anything but localhost.

Contract: replica/contracts/phase4.md (sections 1-6, 8 and "Backend notes").
Stripe is unreachable locally: the checkout payload is checked through Laravel's real HTTP
kernel with only the Stripe gateway faked (phase4_kernel.php, mounted in the app container
at /localtest/tests/), and webhooks are posted to the real endpoint, signed with the
localtest webhook secret (STRIPE_WEBHOOK_SECRET in backend/.env.localtest).
"""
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
        sys.exit(f"phase4.py only runs against the local stack, refusing {_u}")

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

PASSWORD = "Admin@321"
RUN =uuid.uuid4().hex[:8]
WEBHOOK_SECRET = "whsec_localtest_phase4_only"
results = []
ONLY = set(a.lower() for a in sys.argv[1:])


def want(section_id):
    return not ONLY or section_id in ONLY


# ---------------------------------------------------------------------------
# Helpers (same shape as phase3.py)

def check(name, ok, detail=""):
    results.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + (f"  -- {detail}" if detail and not ok else ""), flush=True)


def section(title):
    print(f"\n== {title}", flush=True)


def rand_ip(prefix="203.0.113"):
    return f"{prefix}.{random.randint(1, 254)}"


def call(method, path, token=None, body=None, ip=None, headers=None, timeout=60, raw_body=None):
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
            payload, status = r.read(), r.status
    except urllib.error.HTTPError as e:
        payload, status = e.read(), e.code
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


def artisan(*args, timeout=180):
    out = subprocess.run(["docker", "exec", "potatoai_app", "php", "artisan"] + list(args),
                         capture_output=True, text=True, timeout=timeout)
    return out.returncode, out.stdout + out.stderr


def kernel(*args):
    return docker_php(["/localtest/tests/phase4_kernel.php"] + [str(a) for a in args])


def fresh_user(balance=100, verified=True, prefix="p4"):
    """Registered through the API, then verified and funded directly. Returns (token, uid, email, mongo_id)."""
    email = f"{prefix}-{uuid.uuid4().hex[:10]}@localtest.dev"
    s, b = call("POST", "/auth/users/register",
                body={"email": email, "password": PASSWORD, "password_confirmation": PASSWORD, "name": "Phase 4"})
    uid = (b.get("user") or {}).get("id") if isinstance(b, dict) else None
    if s != 201 or not uid:
        raise RuntimeError(f"register failed: {s} {str(b)[:200]}")
    info = php(f"$u=App\\Models\\User::find({uid});"
               + ("$u->email_verified_at=now();$u->save();" if verified else "")
               + f"App\\Models\\UserCredit::updateOrCreate(['user_id'=>{uid}],['balance'=>{balance}]);"
               + "echo '@@'.json_encode(['mongo'=>$u->mongoId()]);")
    return token_of(b), uid, email, info["mongo"]


def new_chat(token, title="phase4", project_id=None, temporary=None):
    body = {"title": title}
    if project_id:
        body["project_id"] = project_id
    if temporary is not None:
        body["temporary"] = temporary
    s, b = call("POST", "/chats", token, body=body)
    return (b.get("id") or b.get("_id")) if isinstance(b, dict) else None


def get_chat(token, chat_id):
    return call("GET", f"/chats/{chat_id}?limit=200", token)


def multipart(fields, files=()):
    boundary = "----p4" + uuid.uuid4().hex
    out = b""
    for k, v in fields.items():
        out += f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode()
    for name, filename, mime, data in files:
        out += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"; filename=\"{filename}\"\r\n"
                f"Content-Type: {mime}\r\n\r\n").encode() + data + b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return out, f"multipart/form-data; boundary={boundary}"


def send(token, chat_id, content, durable=False, files=(), model=None, timeout=120):
    """Sends one message and reads the SSE stream to the end. Returns (status, events, error_body)."""
    conn = http.client.HTTPConnection("localhost", 8000, timeout=timeout)
    headers = {"Accept": "text/event-stream", "Authorization": "Bearer " + token, "X-Forwarded-For": rand_ip()}
    if files:
        fields = {"content": content}
        if durable:
            fields["durable"] = "1"
        if model:
            fields["model"] = model
        body, ctype = multipart(fields, files)
        headers["Content-Type"] = ctype
    else:
        payload = {"content": content}
        if durable:
            payload["durable"] = True
        if model:
            payload["model"] = model
        body = json.dumps(payload)
        headers["Content-Type"] = "application/json"
    conn.request("POST", f"/api/chats/{chat_id}/messages", body=body, headers=headers)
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


def done_of(events):
    return next((e for e in events if e.get("type") == "done"), None)


def upload(path, token, fields, files):
    data, ctype = multipart(fields, files)
    return call("POST", path, token, raw_body=data, headers={"Content-Type": ctype})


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


def mailhog_messages(to_addr):
    s, b = call("GET", MAILHOG + f"/api/v2/search?kind=to&query={urllib.parse.quote(to_addr)}")
    return ((b or {}).get("items") or []) if isinstance(b, dict) else []


# ---------------------------------------------------------------------------
# Office file fixtures (built here, stdlib zipfile)

def docx_bytes(paragraphs):
    ns = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    body = "".join(
        f"<w:p><w:r><w:t xml:space=\"preserve\">{p.replace('&', '&amp;').replace('<', '&lt;')}</w:t></w:r></w:p>"
        for p in paragraphs)
    doc = f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:document {ns}><w:body>{body}</w:body></w:document>'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        z.writestr("word/document.xml", doc)
    return buf.getvalue()


def xlsx_bytes(rows, sheet_name="Data", second_sheet_rows=None):
    """rows: list of lists; strings become shared strings, numbers stay numbers."""
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    rns = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
    shared, index = [], {}

    def col(i):
        s = ""
        i += 1
        while i:
            i, r = divmod(i - 1, 26)
            s = chr(65 + r) + s
        return s

    def sheet_xml(rs):
        out = []
        for ri, row in enumerate(rs, start=1):
            cells = []
            for ci, v in enumerate(row):
                ref = f"{col(ci)}{ri}"
                if isinstance(v, (int, float)):
                    cells.append(f'<c r="{ref}"><v>{v}</v></c>')
                else:
                    if v not in index:
                        index[v] = len(shared)
                        shared.append(v)
                    cells.append(f'<c r="{ref}" t="s"><v>{index[v]}</v></c>')
            out.append(f'<row r="{ri}">{"".join(cells)}</row>')
        return f'<?xml version="1.0"?><worksheet {ns}><sheetData>{"".join(out)}</sheetData></worksheet>'

    # The second sheet is file sheet1.xml and is listed second: the reader must follow the workbook order.
    first = sheet_xml(rows)
    second = sheet_xml(second_sheet_rows or [["other sheet"]])
    sst = "".join(f"<si><t>{s.replace('&', '&amp;').replace('<', '&lt;')}</t></si>" for s in shared)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        z.writestr("xl/workbook.xml", f'<?xml version="1.0"?><workbook {ns} {rns}><sheets>'
                   f'<sheet name="{sheet_name}" sheetId="1" r:id="rId7"/><sheet name="Other" sheetId="2" r:id="rId3"/></sheets></workbook>')
        z.writestr("xl/_rels/workbook.xml.rels", '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
                   '<Relationship Target="worksheets/sheet2.xml" Id="rId7" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet"/>'
                   '</Relationships>')
        z.writestr("xl/worksheets/sheet2.xml", first)
        z.writestr("xl/worksheets/sheet1.xml", second)
        z.writestr("xl/sharedStrings.xml", f'<?xml version="1.0"?><sst {ns} count="{len(shared)}" uniqueCount="{len(shared)}">{sst}</sst>')
    return buf.getvalue()


def tiny_png():
    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    raw = (b"\x00" + bytes((40, 120, 200)) * 16) * 16
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 16, 16, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def stripe_signed(payload: dict, secret=WEBHOOK_SECRET, ts=None):
    body = json.dumps(payload).encode()
    ts = ts or int(time.time())
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return body, {"Stripe-Signature": f"t={ts},v1={sig}", "Content-Type": "application/json"}


def webhook(event_type, obj, secret=WEBHOOK_SECRET, event_id=None):
    payload = {"id": event_id or "evt_" + uuid.uuid4().hex[:20], "object": "event", "type": event_type,
               "api_version": "2024-06-20", "created": int(time.time()), "data": {"object": obj}}
    body, headers = stripe_signed(payload, secret)
    return call("POST", "/billing/webhook", raw_body=body, headers=headers)


def balance_of(uid):
    return php(f"echo '@@'.json_encode((float) (App\\Models\\UserCredit::where('user_id',{uid})->value('balance') ?? 0));")


# ===========================================================================
# §1 Search across chats (F003, A08)

if want("s1"):
    section("§1 search: user_id on messages, backfill, search API")
    tok, uid, email, mongo = fresh_user()
    tok_b, uid_b, _, mongo_b = fresh_user(prefix="p4b")
    word = "zanzibar" + RUN
    chat1 = new_chat(tok, title=f"Trip planning {word}")
    st, ev, _ = send(tok, chat1, f"Tell me about kumquat{RUN} orchards please")
    d = done_of(ev)
    check("a send still streams and ends with done", st == 200 and d is not None, f"{st} {ev[-1:] if ev else ''}")
    rows = php(f"echo '@@'.json_encode(App\\Models\\Message::where('chat_id','{chat1}')->get(['role','user_id'])->map(fn($m)=>[$m->role,$m->user_id])->all());")
    check("new messages carry user_id = the chat owner's mongo id (user and assistant)",
          len(rows) == 2 and all(r[1] == mongo for r in rows), str(rows))

    chat2 = new_chat(tok, title="Second chat")
    st, ev, _ = send(tok, chat2, f"durable kumquat{RUN} question here", durable=True)
    rows = php(f"echo '@@'.json_encode(App\\Models\\Message::where('chat_id','{chat2}')->pluck('user_id')->all());")
    check("durable replies carry user_id too", rows and all(r == mongo for r in rows), str(rows))

    # Backfill: strip user_id from this user's messages, then run the command.
    php("Illuminate\\Support\\Facades\\DB::connection('mongodb')->getMongoDB()->selectCollection('messages')"
        f"->updateMany(['chat_id'=>['$in'=>['{chat1}','{chat2}']]],['$unset'=>['user_id'=>'']]);echo '@@1';")
    rc, out = artisan("messages:backfill-user-id", "--dry-run")
    missing = php(f"echo '@@'.json_encode(App\\Models\\Message::whereIn('chat_id',['{chat1}','{chat2}'])->whereNull('user_id')->count());")
    check("backfill --dry-run reports and writes nothing", rc == 0 and "dry run" in out and missing == 4, f"{rc} {out[-300:]} missing={missing}")
    rc, out = artisan("messages:backfill-user-id", "--batch=7", "--sleep=0")
    rows = php(f"echo '@@'.json_encode(App\\Models\\Message::whereIn('chat_id',['{chat1}','{chat2}'])->pluck('user_id')->all());")
    check("backfill fills user_id from the chat (small batches)", rc == 0 and rows and all(r == mongo for r in rows), f"{out[-300:]} {rows}")
    rc, out = artisan("messages:backfill-user-id")
    check("backfill re-run is a no-op ('0 messages updated')", rc == 0 and "\n0 messages updated" in "\n" + out.split("\n", 1)[1], out[-300:])
    idx = php("$db=Illuminate\\Support\\Facades\\DB::connection('mongodb')->getMongoDB();"
              "$n=fn($c)=>array_map(fn($i)=>$i->getName(),iterator_to_array($db->selectCollection($c)->listIndexes()));"
              "echo '@@'.json_encode(['m'=>$n('messages'),'c'=>$n('chats')]);")
    check("text indexes exist: messages_user_content_text and chats_user_title_text",
          "messages_user_content_text" in idx["m"] and "chats_user_title_text" in idx["c"], str(idx))

    s, b = call("GET", f"/chats/search?q=kumquat{RUN}", tok)
    res = (b or {}).get("results") or []
    check("search finds message matches, one result per chat", s == 200 and sorted(r["chat_id"] for r in res) == sorted([chat1, chat2]), f"{s} {str(b)[:300]}")
    r0 = res[0] if res else {}
    check("result shape: chat_id, title, project_id, updated_at, match, message_id, snippet, role",
          all(k in r0 for k in ("chat_id", "title", "project_id", "updated_at", "match", "message_id", "snippet", "role"))
          and "next_cursor" in b, str(r0)[:300])
    check("message match: match=message, role set, snippet marks the term",
          r0.get("match") == "message" and r0.get("role") in ("user", "assistant") and f"<mark>kumquat{RUN}</mark>" in (r0.get("snippet") or ""),
          str(r0)[:300])
    s, b = call("GET", f"/chats/search?q={word}", tok)
    res = (b or {}).get("results") or []
    check("title match: match=title, message_id null", s == 200 and len(res) == 1 and res[0]["chat_id"] == chat1
          and res[0]["match"] == "title" and res[0]["message_id"] is None and "<mark>" in res[0]["snippet"], str(b)[:300])
    s, b = call("GET", f"/chats/search?q={word[:-3]}", tok)
    check("a partial word still finds the title (substring)", s == 200 and any(r["chat_id"] == chat1 for r in (b or {}).get("results", [])), str(b)[:200])

    php(f"App\\Models\\Message::create(['chat_id'=>'{chat1}','role'=>'user','content'=>'<script>alert(1)</script> kumquat{RUN} & co']);echo '@@1';")
    s, b = call("GET", f"/chats/search?q=kumquat{RUN}%20alert", tok)
    snip = next((r["snippet"] for r in (b or {}).get("results", []) if r["chat_id"] == chat1), "")
    check("snippet is HTML-escaped except <mark>", "<script>" not in snip and "&lt;script&gt;" in snip and "<mark>" in snip, snip)
    php(f"$long=str_repeat('filler words here ', 60).'needle{RUN} '.str_repeat('more words after ', 60);"
        f"App\\Models\\Message::create(['chat_id'=>'{chat2}','role'=>'assistant','content'=>$long]);echo '@@1';")
    s, b = call("GET", f"/chats/search?q=needle{RUN}", tok)
    snip = ((b or {}).get("results") or [{}])[0].get("snippet", "")
    plain = snip.replace("<mark>", "").replace("</mark>", "")
    check("snippet is about 160 characters around the match, with ellipses", 120 <= len(plain) <= 170 and plain.startswith("…")
          and plain.endswith("…") and f"<mark>needle{RUN}</mark>" in snip, f"{len(plain)} {snip}")

    s, b = call("GET", f"/chats/search?q=kumquat{RUN}", tok_b)
    check("isolation: another user finds nothing of these chats", s == 200 and b.get("results") == [], str(b)[:200])
    chat_b = new_chat(tok_b, title=f"B kumquat{RUN}")
    s, b = call("GET", f"/chats/search?q=kumquat{RUN}", tok)
    check("isolation: user A never sees user B's chat", chat_b not in [r["chat_id"] for r in b.get("results", [])])

    for i in range(3):
        php(f"App\\Models\\Chat::create(['user_id'=>'{mongo}','title'=>'page{RUN} chat {i}','message_count'=>0]);echo '@@1';")
    s, b = call("GET", f"/chats/search?q=page{RUN}&limit=2", tok)
    s2, b2 = call("GET", f"/chats/search?q=page{RUN}&limit=2&cursor={urllib.parse.quote(b.get('next_cursor') or '')}", tok)
    ids = [r["chat_id"] for r in b.get("results", [])] + [r["chat_id"] for r in b2.get("results", [])]
    check("cursor pagination: limit 2 then the rest, no repeats, next_cursor null at the end",
          len(b.get("results", [])) == 2 and b.get("next_cursor") and len(ids) == 3 and len(set(ids)) == 3 and b2.get("next_cursor") is None,
          f"{b.get('next_cursor')} {ids} {b2.get('next_cursor')}")

    tmp = new_chat(tok, title=f"secret kumquat{RUN}", temporary=True)
    send(tok, tmp, f"temporary kumquat{RUN} text")
    s, b = call("GET", f"/chats/search?q=kumquat{RUN}", tok)
    check("temporary chats are never in search (title or messages)", tmp not in [r["chat_id"] for r in b.get("results", [])], str(b)[:200])

    php(f"App\\Models\\Chat::create(['user_id'=>'{mongo}','title'=>'gAAAAABlegacyciphertextkumquat{RUN}','message_count'=>0]);echo '@@1';")
    s, b = call("GET", f"/chats/search?q=gAAAAAB", tok)
    check("a legacy encrypted title is never matched", s == 200 and b.get("results") == [], str(b)[:200])

    for q in ("a", " a ", "x" * 201):
        s, b = call("GET", f"/chats/search?q={urllib.parse.quote(q)}", tok)
        check(f"q of {len(q.strip())} chars: 422 SEARCH_QUERY_INVALID", s == 422 and code_of(b) == "SEARCH_QUERY_INVALID", f"{s} {b}")
    s, b = call("GET", "/chats/search", tok)
    check("no q: 422 SEARCH_QUERY_INVALID", s == 422 and code_of(b) == "SEARCH_QUERY_INVALID")
    s, b = call("GET", f"/chats?search=Trip", tok)
    check("GET /chats?search= (title filter, RN) still works", s == 200 and any(c["id"] == chat1 for c in b.get("data", [])), str(b)[:200])

    # 60 real requests take longer than the one-minute window on the Windows host (each
    # localhost call costs ~2-3 s), so the limiter is pre-filled the way phase2.py does for
    # the estimate: one real call, 59 hits in-process, then the 61st real call.
    tok_r, uid_r, *_ = fresh_user(prefix="p4r")
    first = call("GET", "/chats/search?q=hello", tok_r)[0]
    php(f"for($i=0;$i<59;$i++){{Illuminate\\Support\\Facades\\RateLimiter::hit('rate:chat-search:{uid_r}',60);}}echo '@@1';")
    s, b = call("GET", "/chats/search?q=hello", tok_r)
    check("61st search in a minute: 429 RATE_LIMIT_EXCEEDED + retry_after_seconds",
          first == 200 and s == 429 and code_of(b) == "RATE_LIMIT_EXCEEDED" and b.get("retry_after_seconds", 0) > 0,
          f"{first} {s} {b}")


# ===========================================================================
# §2 Temporary chat (F007)

if want("s2"):
    section("§2 temporary chats")
    tok, uid, email, mongo = fresh_user()
    s, b = call("POST", "/chats", tok, body={"title": "tmp", "temporary": True})
    tmp = b.get("id") if isinstance(b, dict) else None
    check("POST /chats {temporary: true} → 201, temporary: true", s == 201 and b.get("temporary") is True, f"{s} {b}")
    normal = new_chat(tok, title="normal")
    s, b = get_chat(tok, normal)
    check("an ordinary chat says temporary: false", b.get("temporary") is False)
    st, ev, _ = send(tok, tmp, "hello from a temporary chat")
    d = done_of(ev)
    check("streaming and billing unchanged in a temporary chat", st == 200 and d and d.get("credits_deducted", 0) > 0, str(d)[:200])
    s, b = get_chat(tok, tmp)
    check("GET /chats/{id} carries temporary: true", s == 200 and b.get("temporary") is True and len(b.get("messages", [])) == 2)
    s, b = call("GET", "/chats?per_page=50", tok)
    ids = [c["id"] for c in b.get("data", [])]
    check("not in GET /chats; ordinary chats are", tmp not in ids and normal in ids, str(ids))
    time.sleep(3)
    s, b = get_chat(tok, tmp)
    check("no title job for a temporary chat", b.get("title") == "tmp" and b.get("title_pending") is False, str(b.get("title")))

    s, b = call("POST", f"/chats/{tmp}/share", tok)
    check("share: 409 TEMPORARY_CHAT", s == 409 and code_of(b) == "TEMPORARY_CHAT", f"{s} {b}")
    s, b = call("GET", f"/chats/{tmp}/share", tok)
    check("share (deprecated GET alias): 409 TEMPORARY_CHAT", s == 409 and code_of(b) == "TEMPORARY_CHAT", f"{s} {b}")
    msg_id = (get_chat(tok, tmp)[1].get("messages") or [{}])[0].get("id")
    s, b = call("POST", f"/chats/{tmp}/branch", tok, body={"from_message_id": msg_id, "mode": "branch"})
    check("branch: 409 TEMPORARY_CHAT", s == 409 and code_of(b) == "TEMPORARY_CHAT", f"{s} {b}")
    s, b = call("POST", "/projects", tok, body={"name": "P4 project"})
    pid = b.get("id") if isinstance(b, dict) else None
    s, b = call("PATCH", f"/chats/{tmp}/move", tok, body={"project_id": pid})
    check("move into a project: 409 TEMPORARY_CHAT", s == 409 and code_of(b) == "TEMPORARY_CHAT", f"{s} {b}")
    s, b = call("POST", "/chats", tok, body={"title": "t", "temporary": True, "project_id": pid})
    check("create a temporary chat inside a project: 409 TEMPORARY_CHAT", s == 409 and code_of(b) == "TEMPORARY_CHAT", f"{s} {b}")
    s, b = call("POST", f"/chats/{tmp}/continue-summary", tok)
    check("continue-summary: 409 TEMPORARY_CHAT", s == 409 and code_of(b) == "TEMPORARY_CHAT", f"{s} {b}")

    # Prune: a temporary chat with an attachment, aged 25 h; a fresh one and an old ordinary one stay.
    old_tmp = new_chat(tok, title="old tmp", temporary=True)
    st, ev, _ = send(tok, old_tmp, "file in a temporary chat", files=[("files[]", "note.txt", "text/plain", b"temporary file body")])
    key = php(f"echo '@@'.json_encode(App\\Models\\MessageAttachment::where('chat_id','{old_tmp}')->value('s3_key'));")
    old_normal = new_chat(tok, title="old normal")
    php(f"App\\Models\\Chat::whereIn('_id',['{old_tmp}','{old_normal}'])->update(['last_message_at'=>now()->subHours(25)]);echo '@@1';")
    rc, out = artisan("chats:prune-temporary")
    left = php("echo '@@'.json_encode(["
               f"'old_tmp'=>App\\Models\\Chat::where('_id','{old_tmp}')->exists(),"
               f"'msgs'=>App\\Models\\Message::where('chat_id','{old_tmp}')->count(),"
               f"'atts'=>App\\Models\\MessageAttachment::where('chat_id','{old_tmp}')->count(),"
               f"'tmp'=>App\\Models\\Chat::where('_id','{tmp}')->exists(),"
               f"'normal'=>App\\Models\\Chat::where('_id','{old_normal}')->exists()]);")
    check("chats:prune-temporary deletes a temporary chat 24 h after its last message (chat, messages, attachment rows)",
          rc == 0 and not left["old_tmp"] and left["msgs"] == 0 and left["atts"] == 0, f"{out[-200:]} {left}")
    check("a fresh temporary chat and an old ordinary chat are kept", left["tmp"] and left["normal"], str(left))
    gone = wait_until(lambda: not php(f"echo '@@'.json_encode(Illuminate\\Support\\Facades\\Storage::disk('s3')->exists('{key}'));"), timeout=30)
    check("…and its stored file", key and gone, str(key))
    sched = artisan("schedule:list")[1]
    import re as _re
    check("chats:prune-temporary is scheduled hourly",
          _re.search(r"^\s*0\s+\*\s+\*\s+\*\s+\*\s+php artisan chats:prune-temporary", sched, _re.M) is not None, sched[-400:])
    s, b = call("DELETE", f"/chats/{tmp}", tok)
    check("DELETE /chats/{id} deletes a temporary chat immediately", s == 200 and not php(f"echo '@@'.json_encode(App\\Models\\Chat::where('_id','{tmp}')->exists());"))

    # Export excludes temporary chats.
    tmp2 = new_chat(tok, title="tmp2 for export", temporary=True)
    send(tok, tmp2, "temporary export check")
    s, b = call("POST", "/user/export", tok)
    ok = wait_until(lambda: (call("GET", "/user/export/status", tok)[1] or {}).get("status") == "ready", timeout=90, step=1.5)
    st = call("GET", "/user/export/status", tok)[1] or {}
    names = []
    if ok and st.get("download_path"):
        with urllib.request.urlopen(API.replace("/api", "") + st["download_path"], timeout=60) as r:
            names = zipfile.ZipFile(io.BytesIO(r.read())).namelist()
    check("the data export leaves temporary chats out (ordinary ones are in)",
          ok and f"chats/{normal}.json" in names and f"chats/{tmp2}.json" not in names, str(names)[:300])


# ===========================================================================
# §3 More file types (F013)

if want("s3"):
    section("§3 docx / csv / xlsx extraction, 50k cap, codes, estimate")
    tok, uid, email, mongo = fresh_user(balance=500)
    chat = new_chat(tok, title="files")

    def last_user_attachment(chat_id):
        return php(f"$m=App\\Models\\Message::where('chat_id','{chat_id}')->where('role','user')->orderBy('created_at','desc')->first();"
                   "echo '@@'.json_encode(['raw'=>$m->getAttributes()['attachments'] ?? [], 'api'=>$m->attachments]);")

    def provider_saw(t0):
        calls = [c for c in fake_calls() if c.get("ts", 0) >= t0 - 1 and c.get("mode") == "chat"]
        return calls

    docx = docx_bytes(["Quarterly report", f"Revenue grew by 12 percent docx{RUN}", "Tab\tseparated"])
    st, ev, err = send(tok, chat, "summarise the attached", files=[("files[]", "report.docx", DOCX, docx)])
    att = last_user_attachment(chat)
    raw = (att["raw"] or [{}])[0]
    check("docx: accepted, paragraphs extracted", st == 200 and f"Revenue grew by 12 percent docx{RUN}" in (raw.get("extracted_text") or "")
          and "Quarterly report\nRevenue" in (raw.get("extracted_text") or ""), f"{st} {err} {str(raw)[:300]}")
    check("docx: truncated false, extracted_chars set; the API hides the text",
          raw.get("truncated") is False and raw.get("extracted_chars") == len(raw.get("extracted_text") or "")
          and "extracted_text" not in (att["api"] or [{}])[0] and (att["api"] or [{}])[0].get("truncated") is False, str(att["api"])[:300])
    d = done_of(ev)
    check("done carries user_attachments with truncated/extracted_chars (no s3 key or text)",
          d and (d.get("user_attachments") or [{}])[0].get("filename") == "report.docx"
          and "s3_key" not in d["user_attachments"][0] and "extracted_text" not in d["user_attachments"][0], str(d)[:300])

    rows = [["name", "qty", "note"]] + [[f"item{i}", i, f"comma, here {RUN}" if i == 1 else "plain"] for i in range(1, 600)]
    xlsx = xlsx_bytes(rows, second_sheet_rows=[["WRONG SHEET"]])
    st, ev, err = send(tok, chat, "read the sheet", files=[("files[]", "stock.xlsx", XLSX, xlsx)])
    raw = (last_user_attachment(chat)["raw"] or [{}])[0]
    text = raw.get("extracted_text") or ""
    lines = text.split("\n")
    check("xlsx: the workbook's first sheet (not sheet1.xml), shared strings resolved, as CSV",
          st == 200 and lines[0] == "name,qty,note" and lines[1] == f'item1,1,"comma, here {RUN}"' and "WRONG SHEET" not in text,
          f"{st} {err} {lines[:3]}")
    check("xlsx: first 500 rows only, truncated with a rows notice",
          raw.get("truncated") is True and "item499,499,plain" in text and "item500," not in text
          and text.rstrip().endswith("[Truncated: showing the first 500 rows of stock.xlsx]"), text[-200:])

    csv = ("﻿city;temp\n" + "".join(f"Town{i};{i}\n" for i in range(700))).encode("utf-8")
    st, ev, err = send(tok, chat, "read csv", files=[("files[]", "temps.csv", "text/csv", csv)])
    raw = (last_user_attachment(chat)["raw"] or [{}])[0]
    text = raw.get("extracted_text") or ""
    check("csv: BOM stripped, ; delimiter re-written as commas, first 500 rows",
          st == 200 and text.startswith("city,temp\nTown0,0") and "Town498,498" in text and "Town499," not in text
          and raw.get("truncated") is True, f"{st} {err} {text[:60]!r} {text[-80:]!r}")
    latin = "naïve café;1\n".encode("cp1252")
    st, ev, err = send(tok, chat, "latin1 csv", files=[("files[]", "latin.csv", "text/csv", latin)])
    raw = (last_user_attachment(chat)["raw"] or [{}])[0]
    check("csv in Windows-1252 is read as text", st == 200 and "naïve café,1" in (raw.get("extracted_text") or ""), str(raw.get("extracted_text"))[:80])

    big = ("abcdefghij" * 6000).encode()  # 60,000 chars
    t0 = time.time()
    st, ev, err = send(tok, chat, "big text", files=[("files[]", "big.txt", "text/plain", big)])
    raw = (last_user_attachment(chat)["raw"] or [{}])[0]
    text = raw.get("extracted_text") or ""
    check("txt over 50,000 characters: cut at 50,000 + the visible notice line, truncated true, extracted_chars 50000",
          st == 200 and text.startswith("abcdefghij") and text.endswith("[Truncated: showing the first 50,000 characters of big.txt]")
          and len(text.split("\n\n[Truncated")[0]) == 50000 and raw.get("truncated") is True and raw.get("extracted_chars") == 50000,
          f"{st} {err} len={len(text)} {raw.get('extracted_chars')}")
    bigdoc = docx_bytes(["word " * 2000 for _ in range(8)])  # ~80k chars
    st, ev, err = send(tok, chat, "big docx", files=[("files[]", "long.docx", DOCX, bigdoc)])
    raw = (last_user_attachment(chat)["raw"] or [{}])[0]
    check("docx over the cap: truncated with the 50,000-character notice", st == 200 and raw.get("truncated") is True
          and (raw.get("extracted_text") or "").endswith("[Truncated: showing the first 50,000 characters of long.docx]"), f"{st} {err}")
    st, ev, err = send(tok, chat, "small md", files=[("files[]", "notes.md", "text/markdown", b"# Title\n\nbody")])
    raw = (last_user_attachment(chat)["raw"] or [{}])[0]
    check("md (existing type) still works, gets truncated false + extracted_chars", st == 200 and raw.get("extracted_text") == "# Title\n\nbody"
          and raw.get("truncated") is False and raw.get("extracted_chars") == 13, str(raw)[:200])

    before = php(f"echo '@@'.json_encode(App\\Models\\Message::where('chat_id','{chat}')->count());")
    st, ev, err = send(tok, chat, "exe", files=[("files[]", "tool.exe", "application/octet-stream", b"MZ\x00\x00")])
    check("unsupported type: 422 ATTACHMENT_UNSUPPORTED", st == 422 and code_of(err) == "ATTACHMENT_UNSUPPORTED", f"{st} {err}")
    st, ev, err = send(tok, chat, "bad docx", files=[("files[]", "ok.txt", "text/plain", b"fine"), ("files[]", "broken.docx", DOCX, b"not a zip at all")])
    check("damaged docx: 422 ATTACHMENT_UNREADABLE with the filename", st == 422 and code_of(err) == "ATTACHMENT_UNREADABLE"
          and err.get("filename") == "broken.docx", f"{st} {err}")
    st, ev, err = send(tok, chat, "bad xlsx", files=[("files[]", "broken.xlsx", XLSX, docx)])
    check("an xlsx that is really a docx: 422 ATTACHMENT_UNREADABLE", st == 422 and code_of(err) == "ATTACHMENT_UNREADABLE", f"{st} {err}")
    after = php(f"echo '@@'.json_encode(App\\Models\\Message::where('chat_id','{chat}')->count());")
    check("a refused upload adds no message", before == after, f"{before} {after}")
    many = [("files[]", f"f{i}.txt", "text/plain", b"x") for i in range(6)]
    st, ev, err = send(tok, chat, "many", files=many)
    check("6 files: 422 (count limit unchanged)", st == 422 and code_of(err) in ("ATTACHMENT_TOO_MANY", "VALIDATION_ERROR"), f"{st} {err}")

    s, b = call("POST", "/projects", tok, body={"name": "P4 files"})
    pid = b.get("id")
    s, b = upload(f"/projects/{pid}/files", tok, {}, [("file", "spec.docx", DOCX, docx)])
    f0 = ((b or {}).get("files") or [{}])[-1]
    check("project file: docx accepted, text extracted, truncated/extracted_chars on the entry",
          s == 200 and f"docx{RUN}" in (f0.get("text_information") or "") and f0.get("truncated") is False and f0.get("extracted_chars", 0) > 0, f"{s} {str(b)[:300]}")
    s, b = upload(f"/projects/{pid}/files", tok, {}, [("file", "big.txt", "text/plain", big)])
    f1 = ((b or {}).get("files") or [{}])[-1]
    check("project file: txt over the cap is truncated", s == 200 and f1.get("truncated") is True and f1.get("extracted_chars") == 50000, f"{s} {str(f1)[:200]}")
    s, b = upload(f"/projects/{pid}/files", tok, {}, [("file", "x.exe", "application/octet-stream", b"MZ")])
    check("project file: unsupported → 422 ATTACHMENT_UNSUPPORTED", s == 422 and code_of(b) == "ATTACHMENT_UNSUPPORTED", f"{s} {b}")
    s, b = call("GET", "/projects/file-limits", tok)
    check("project file limits list the new types", s == 200 and all(t in b.get("allowed_types", []) for t in ("docx", "csv", "xlsx", "txt", "md")), str(b)[:200])

    base = call("POST", "/chats/estimate", tok, body={"model": None, "content": "hello"})[1]
    s, e1 = call("POST", "/chats/estimate", tok, body={"content": "hello", "attachments": [{"type": "txt", "size_bytes": 40000}]})
    s2, e2 = call("POST", "/chats/estimate", tok, body={"content": "hello", "attachments": [{"type": "txt", "size_bytes": 4_000_000}]})
    s3, e3 = call("POST", "/chats/estimate", tok, body={"content": "hello", "attachments": [{"type": "txt", "size_bytes": 200_000}]})
    s4, e4 = call("POST", "/chats/estimate", tok, body={"content": "hello", "attachments": [{"type": "image", "size_bytes": 1000}]})
    s5, e5 = call("POST", "/chats/estimate", tok, body={"content": "hello", "attachments": [{"mime": "text/plain", "size": 40000}]})
    s6, e6 = call("POST", "/chats/estimate", tok, body={"content": "hello", "attachments": [{"type": "exe", "size_bytes": 1}]})
    check("estimate: {type, size_bytes} adds tokens for the document", s == 200 and e1["credits_max"] > base["credits_max"], f"{base} {e1}")
    check("estimate: a document counts at most 50,000 characters (4 MB == 200 kB)", s2 == 200 and e2["credits_max"] == e3["credits_max"], f"{e2} {e3}")
    check("estimate: Phase 2 {mime, size} still accepted and equal to the typed form", s5 == 200 and e5["credits_max"] == e1["credits_max"], f"{e5} {e1}")
    check("estimate: image type accepted", s4 == 200, f"{s4} {e4}")
    check("estimate: unknown type → 422 VALIDATION_ERROR", s6 == 422 and code_of(e6) == "VALIDATION_ERROR", f"{s6} {e6}")


# ===========================================================================
# §4 Context notice + continue-summary (G03)

if want("s4"):
    section("§4 dropped turns on done + stored; continue-summary")
    tok, uid, email, mongo = fresh_user(balance=500)
    slug = php("echo '@@'.json_encode(App\\Models\\AiModel::where('is_active',true)->where('type','text')->orderBy('sort_order')->value('slug'));")
    window = php(f"echo '@@'.json_encode(App\\Models\\AiModel::where('slug','{slug}')->value('context_window'));")
    chat = new_chat(tok, title=f"Long chat {RUN}")
    # 10 old turns of ~1,000 tokens each.
    php("$c='" + chat + "';for($i=0;$i<10;$i++){"
        "App\\Models\\Message::create(['chat_id'=>$c,'role'=>'user','content'=>\"old question $i \".str_repeat('q',1990)]);"
        "App\\Models\\Message::create(['chat_id'=>$c,'role'=>'assistant','content'=>\"old answer $i \".str_repeat('a',1990)]);}"
        "App\\Models\\Chat::where('_id',$c)->update(['message_count'=>20]);echo '@@1';")
    try:
        php(f"App\\Models\\AiModel::where('slug','{slug}')->update(['context_window'=>6000]);echo '@@1';")
        st, ev, err = send(tok, chat, "short new question", model=slug)
        d = done_of(ev) or {}
        ctx = d.get("context") or {}
        check("done carries context {dropped_turns, kept_turns} when ContextBuilder drops turns",
              st == 200 and ctx.get("dropped_turns", 0) >= 7 and ctx.get("kept_turns", 0) >= 2
              and ctx.get("dropped_turns") + ctx.get("kept_turns") == 11 and ctx.get("dropped_messages") == 2 * ctx.get("dropped_turns"),
              f"{st} {err} {ctx}")
        s, b = get_chat(tok, chat)
        last = (b.get("messages") or [{}])[-1]
        check("the reply stores context_dropped_turns (GET /chats/{id} after a reload)",
              last.get("role") == "assistant" and last.get("context_dropped_turns") == ctx.get("dropped_turns")
              and last.get("context_dropped_messages") == ctx.get("dropped_messages"), str({k: last.get(k) for k in ("role", "context_dropped_turns")}))
        first = (b.get("messages") or [{}])[0]
        check("messages that dropped nothing say context_dropped_turns 0", first.get("context_dropped_turns") == 0)
        st, ev, err = send(tok, chat, "durable question too", model=slug, durable=True)
        d2 = done_of(ev) or {}
        stored = php(f"echo '@@'.json_encode(App\\Models\\Message::find('{d2.get('message_id')}')?->context_dropped_turns);")
        check("durable replies store it too", st == 200 and (d2.get("context") or {}).get("dropped_turns", 0) > 0 and stored == d2["context"]["dropped_turns"], f"{d2.get('context')} {stored}")
    finally:
        php(f"App\\Models\\AiModel::where('slug','{slug}')->update(['context_window'=>{json.dumps(window)}]);echo '@@1';")
    short = new_chat(tok, title="short")
    st, ev, err = send(tok, short, "hello there")
    check("a short chat drops nothing: no context on done", st == 200 and "context" not in (done_of(ev) or {"context": 1}))

    section("§4 continue-summary")
    s, b = call("POST", "/projects", tok, body={"name": "P4 summary"})
    pid = b.get("id")
    s, b = call("PATCH", f"/chats/{chat}/move", tok, body={"project_id": pid})
    bal0 = balance_of(uid)
    t0 = time.time()
    s, b = call("POST", f"/chats/{chat}/continue-summary", tok)
    new = (b or {}).get("chat") or {}
    check("POST /chats/{id}/continue-summary → 201 {chat}", s == 201 and new.get("id"), f"{s} {str(b)[:300]}")
    check("the new chat: '<old title> (continued)', same model and project, continued_from",
          new.get("title") == f"Long chat {RUN} (continued)" and new.get("project_id") == pid
          and (new.get("continued_from") or {}).get("chat_id") == chat and new.get("model") == get_chat(tok, chat)[1].get("model"), str(new)[:300])
    s, nb = get_chat(tok, new.get("id"))
    msgs = nb.get("messages") or []
    check("it starts with one assistant message, kind summary, holding the summary",
          len(msgs) == 1 and msgs[0]["role"] == "assistant" and msgs[0].get("kind") == "summary"
          and msgs[0]["content"].startswith("Fake summary of"), str(msgs)[:300])
    calls = [c for c in fake_calls() if c.get("ts", 0) >= t0 - 1 and c.get("mode") == "summary"]
    check("one summary call to the cheap model, provider.data_collection deny", len(calls) == 1
          and (calls[0].get("provider") or {}).get("data_collection") == "deny", str(calls)[:300])
    check("a chat that fits is summarised whole (24 messages)", calls and (calls[0].get("reply") or "").startswith("Fake summary of 24 messages"),
          str(calls)[:200])
    huge = new_chat(tok, title="huge")
    php("$c='" + huge + "';for($i=0;$i<80;$i++){App\\Models\\Message::create(['chat_id'=>$c,'role'=>$i%2?'assistant':'user',"
        "'content'=>\"msg $i \".str_repeat('lorem ',330)]);}echo '@@1';")
    t2 = time.time()
    s, b = call("POST", f"/chats/{huge}/continue-summary", tok)
    reply = next((c.get("reply") or "" for c in fake_calls() if c.get("ts", 0) >= t2 - 1 and c.get("mode") == "summary"), "")
    import re as _re
    m = _re.match(r"Fake summary of (\d+) messages\. First: msg (\d+) .*Last: msg (\d+) ", reply)
    check("input capped at ~120k characters (~30k tokens), keeping the most recent messages, in order",
          s == 201 and m and 50 <= int(m.group(1)) < 80 and int(m.group(2)) == 80 - int(m.group(1)) and m.group(3) == "79", reply)
    check("house cost: the balance is unchanged", balance_of(uid) == bal0, f"{bal0} {balance_of(uid)}")
    t1 = time.time()
    st, ev, err = send(tok, new["id"], "continue from there")
    chat_calls = [c for c in fake_calls() if c.get("ts", 0) >= t1 - 1 and c.get("mode") == "chat"]
    check("later turns see the summary in the system prompt",
          st == 200 and chat_calls and "Summary of the earlier conversation" in (chat_calls[-1].get("system") or "")
          and "Fake summary of" in chat_calls[-1].get("system", ""), str(chat_calls[-1:])[:300])

    empty = new_chat(tok, title="empty")
    s, b = call("POST", f"/chats/{empty}/continue-summary", tok)
    check("an empty chat: 422 CHAT_EMPTY", s == 422 and code_of(b) == "CHAT_EMPTY", f"{s} {b}")
    tok2, *_ = fresh_user(prefix="p4o")
    s, b = call("POST", f"/chats/{chat}/continue-summary", tok2)
    check("another user's chat: 404 NOT_FOUND", s == 404 and code_of(b) == "NOT_FOUND", f"{s} {b}")
    bad = new_chat(tok2, title="bad")
    send(tok2, bad, "please [fake:summary-error] fail")
    s, b = call("POST", f"/chats/{bad}/continue-summary", tok2)
    check("the model fails: 503 SUMMARY_UNAVAILABLE, no chat created", s == 503 and code_of(b) == "SUMMARY_UNAVAILABLE", f"{s} {b}")
    ok_chat = new_chat(tok2, title="ok")
    send(tok2, ok_chat, "something to summarise")
    codes = [call("POST", f"/chats/{ok_chat}/continue-summary", tok2)[0] for _ in range(9)]
    s, b = call("POST", f"/chats/{ok_chat}/continue-summary", tok2)
    check("11th continue-summary in an hour (incl. the failed one): 429 RATE_LIMIT_EXCEEDED",
          codes.count(201) == 9 and s == 429 and code_of(b) == "RATE_LIMIT_EXCEEDED" and b.get("retry_after_seconds", 0) > 0, f"{codes} {s} {b}")


# ===========================================================================
# §5 Memory across chats (F011)

if want("s5"):
    section("§5 memory: default on, remember/forget, extraction, injection, API, export, deletion")
    tok, uid, email, mongo = fresh_user(balance=500)
    s, b = call("GET", "/user/settings", tok)
    check("a new user: memory_enabled true, memory_notice_seen false", b.get("memory_enabled") is True and b.get("memory_notice_seen") is False, str(b)[:200])
    s, b = call("GET", "/auth/me", tok)
    check("GET /auth/me says memory_enabled true too", isinstance(b, dict) and (b.get("memory_enabled", (b.get("user") or {}).get("memory_enabled")) is True), str(b)[:200])
    check("existing users were switched on by the migration",
          php("echo '@@'.json_encode(App\\Models\\User::where('memory_enabled',false)->count());") == 0)
    s, b = call("GET", "/user/memories", tok)
    check("GET /user/memories: enabled, notice_seen false, empty list, limit 100",
          s == 200 and b.get("enabled") is True and b.get("notice_seen") is False and b.get("memories") == [] and b.get("limit") == 100, str(b))
    s, b = call("POST", "/user/memories/notice-seen", tok)
    s2, b2 = call("GET", "/user/memories", tok)
    check("POST /user/memories/notice-seen → notice_seen true (once)", s == 200 and b2.get("notice_seen") is True
          and call("GET", "/user/settings", tok)[1].get("memory_notice_seen") is True)

    chat = new_chat(tok, title="mem")
    st, ev, _ = send(tok, chat, "Remember that I prefer metric units.")
    d = done_of(ev) or {}
    check("'Remember that …' is saved at once: done.memory_updated true, no extraction queued",
          st == 200 and d.get("memory_updated") is True and d.get("memory_pending") is False, str(d)[:300])
    s, b = call("GET", "/user/memories", tok)
    mems = b.get("memories") or []
    check("…and listed: text 'I prefer metric units', source_chat_id", len(mems) == 1 and mems[0]["text"] == "I prefer metric units"
          and mems[0]["source_chat_id"] == chat and mems[0]["id"], str(mems))
    s, cb = get_chat(tok, chat)
    check("the stored reply says memory_updated true", (cb.get("messages") or [{}])[-1].get("memory_updated") is True)
    st, ev, _ = send(tok, chat, "remember that I prefer metric units")
    check("the same fact again is not saved twice", done_of(ev).get("memory_updated") is False and len(call("GET", "/user/memories", tok)[1]["memories"]) == 1)
    st, ev, _ = send(tok, chat, "Do you remember when we talked about Rome?")
    check("'remember when …?' is a question: nothing saved", done_of(ev).get("memory_updated") is False
          and len(call("GET", "/user/memories", tok)[1]["memories"]) == 1)

    t0 = time.time()
    st, ev, _ = send(tok, chat, "My name is Priya and I work as a nurse in Perth. Can you plan a week of dinners?")
    d = done_of(ev) or {}
    check("an ordinary message of 20+ characters: memory_pending true (extraction queued on light)", d.get("memory_pending") is True
          and d.get("memory_updated") is False, str(d)[:200])
    got = wait_until(lambda: [m["text"] for m in call("GET", "/user/memories", tok)[1]["memories"] if "Priya" in m["text"]], timeout=40)
    check("the extraction job saves the fact the model found", got == ["My name is Priya and I work as a nurse in Perth"], str(got))
    # Only the call for this message: the earlier "Do you remember when…?" question (20+
    # characters, not a command) queues its own extraction, which may land in this window.
    mcalls = [c for c in fake_calls() if c.get("ts", 0) >= t0 - 1 and c.get("mode") == "memory" and "Priya" in (c.get("reply") or "")]
    check("one memory call, cheap model, JSON mode, data_collection deny",
          len(mcalls) == 1 and (mcalls[0].get("provider") or {}).get("data_collection") == "deny", str(mcalls)[:300])
    msg_flag = wait_until(lambda: php(f"echo '@@'.json_encode(App\\Models\\Message::find('{d.get('message_id')}')?->memory_updated);"), timeout=10)
    check("the reply that led to it gets memory_updated true afterwards", msg_flag is True, str(msg_flag))
    bal = balance_of(uid)
    t1 = time.time()
    st, ev, _ = send(tok, chat, "What is the capital city of Australia then?")
    d = done_of(ev) or {}
    time.sleep(3)
    check("nothing durable: no memory saved", len(call("GET", "/user/memories", tok)[1]["memories"]) == 2)
    check("memory calls are house cost: only the chat reply was charged",
          abs((bal - balance_of(uid)) - d.get("credits_deducted", 0)) < 0.0001, f"{bal} {balance_of(uid)} {d.get('credits_deducted')}")
    st, ev, _ = send(tok, chat, "ok thanks")
    check("a short message (< 20 characters): no extraction", done_of(ev).get("memory_pending") is False)

    t2 = time.time()
    chat2 = new_chat(tok, title="another chat")
    st, ev, _ = send(tok, chat2, "What should I cook tonight?")
    sysmsg = next((c.get("system") or "" for c in fake_calls() if c.get("ts", 0) >= t2 - 1 and c.get("mode") == "chat"), "")
    check("a new chat's system prompt carries the memories, newest first",
          "<user_memory>" in sysmsg and sysmsg.index("Priya") < sysmsg.index("metric units"), sysmsg[-500:])

    # Edit / delete / isolation / validation
    mems = call("GET", "/user/memories", tok)[1]["memories"]
    metric = next(m for m in mems if "metric" in m["text"])
    s, b = call("PATCH", f"/user/memories/{metric['id']}", tok, body={"text": "I prefer metric units and Celsius"})
    check("PATCH /user/memories/{id} edits the text", s == 200 and b["memory"]["text"] == "I prefer metric units and Celsius", f"{s} {b}")
    for bad in ("", "   ", "x" * 301, None):
        s, b = call("PATCH", f"/user/memories/{metric['id']}", tok, body={"text": bad})
        check(f"PATCH with text of {len(bad) if isinstance(bad, str) else bad}: 422 MEMORY_TEXT_INVALID",
              s == 422 and code_of(b) == "MEMORY_TEXT_INVALID", f"{s} {b}")
    tok2, uid2, _, mongo2 = fresh_user(prefix="p4m")
    s, b = call("PATCH", f"/user/memories/{metric['id']}", tok2, body={"text": "hijack"})
    s2, b2 = call("DELETE", f"/user/memories/{metric['id']}", tok2)
    check("another user's memory: 404 NOT_FOUND on PATCH and DELETE", s == 404 and s2 == 404 and code_of(b) == "NOT_FOUND" and code_of(b2) == "NOT_FOUND")
    s, b = call("DELETE", "/user/memories/not-an-id", tok)
    check("an id that is not an ObjectId: 404 NOT_FOUND", s == 404 and code_of(b) == "NOT_FOUND", f"{s} {b}")
    check("user B's list is empty", call("GET", "/user/memories", tok2)[1]["memories"] == [])

    st, ev, _ = send(tok, chat, "Forget that I prefer metric units")
    left = [m["text"] for m in call("GET", "/user/memories", tok)[1]["memories"]]
    check("'Forget that …' deletes the matching memory at once (done.memory_updated true)",
          done_of(ev).get("memory_updated") is True and not any("metric" in t for t in left) and any("Priya" in t for t in left), str(left))
    st, ev, _ = send(tok, chat, "forget it")
    check("'forget it' carries nothing to match: deletes nothing", done_of(ev).get("memory_updated") is False
          and len(call("GET", "/user/memories", tok)[1]["memories"]) == 1)

    # Temporary chat and memory off
    tmp = new_chat(tok, title="tmp", temporary=True)
    t3 = time.time()
    st, ev, _ = send(tok, tmp, "Remember that my cat is called Biscuit")
    sysmsg = next((c.get("system") or "" for c in fake_calls() if c.get("ts", 0) >= t3 - 1 and c.get("mode") == "chat"), "")
    check("temporary chat: nothing saved, no memories in the prompt",
          done_of(ev).get("memory_updated") is False and done_of(ev).get("memory_pending") is False
          and "<user_memory>" not in sysmsg and len(call("GET", "/user/memories", tok)[1]["memories"]) == 1, sysmsg[-200:])
    s, b = call("PUT", "/user/memories/settings", tok, body={"enabled": False})
    check("PUT /user/memories/settings {enabled: false}", s == 200 and b.get("enabled") is False and call("GET", "/user/settings", tok)[1]["memory_enabled"] is False)
    s, b = call("PUT", "/user/memories/settings", tok, body={})
    check("PUT /user/memories/settings without enabled: 422 VALIDATION_ERROR", s == 422 and code_of(b) == "VALIDATION_ERROR", f"{s} {b}")
    t4 = time.time()
    st, ev, _ = send(tok, chat2, "Remember that I live in Perth near the beach. My dog is called Rex.")
    sysmsg = next((c.get("system") or "" for c in fake_calls() if c.get("ts", 0) >= t4 - 1 and c.get("mode") == "chat"), "")
    time.sleep(2)
    check("memory off: nothing saved, nothing injected, no extraction",
          done_of(ev).get("memory_updated") is False and done_of(ev).get("memory_pending") is False and "<user_memory>" not in sysmsg
          and not [c for c in fake_calls() if c.get("ts", 0) >= t4 - 1 and c.get("mode") == "memory"], sysmsg[-200:])
    check("memory off keeps the saved memories", len(call("GET", "/user/memories", tok)[1]["memories"]) == 1)
    call("PUT", "/user/settings", tok, body={"memory_enabled": True})
    check("PUT /user/settings memory_enabled true switches it back on", call("GET", "/user/memories", tok)[1]["enabled"] is True)

    # Cap of 100, oldest dropped
    php("$u=App\\Models\\User::find(" + str(uid) + ");$s=app(App\\Services\\Memory\\MemoryService::class);"
        "for($i=0;$i<100;$i++){$s->save($u,\"Cap fact number $i about topic \".md5((string)$i));usleep(2000);}echo '@@1';")
    s, b = call("GET", "/user/memories", tok)
    texts = [m["text"] for m in b["memories"]]
    check("at most 100 memories per user: the oldest are dropped", b["count"] == 100 and not any("Priya" in t for t in texts)
          and texts[0].startswith("Cap fact number 99"), f"{b['count']} {texts[:1]} {texts[-1:]}")
    sysmsg_len = php("$u=App\\Models\\User::find(" + str(uid) + ");echo '@@'.json_encode(mb_strlen(app(App\\Services\\Memory\\MemoryService::class)->promptBlock($u,null)));")
    check("the prompt block is capped (~2,000 characters of memories)", 1500 < sysmsg_len < 2500, str(sysmsg_len))

    # Export and deletion
    s, b = call("POST", "/user/export", tok)
    ok = wait_until(lambda: (call("GET", "/user/export/status", tok)[1] or {}).get("status") == "ready", timeout=90, step=1.5)
    st = call("GET", "/user/export/status", tok)[1] or {}
    exported = []
    if ok and st.get("download_path"):
        with urllib.request.urlopen(API.replace("/api", "") + st["download_path"], timeout=60) as r:
            z = zipfile.ZipFile(io.BytesIO(r.read()))
            exported = json.loads(z.read("memories.json")) if "memories.json" in z.namelist() else []
            readme = z.read("README.txt").decode()
    check("the data export has memories.json (all 100) and README lists it", len(exported) == 100 and "memories.json" in readme, str(len(exported)))
    s, b = call("DELETE", "/user/memories", tok)
    check("DELETE /user/memories deletes them all", s == 200 and b.get("deleted") == 100 and call("GET", "/user/memories", tok)[1]["count"] == 0, f"{s} {b}")
    php("$u=App\\Models\\User::find(" + str(uid2) + ");app(App\\Services\\Memory\\MemoryService::class)->save($u,'User B fact to be deleted');echo '@@1';")
    s, b = call("DELETE", "/user", tok2, body={"password": PASSWORD, "confirmation": "DELETE"})
    gone = wait_until(lambda: php(f"echo '@@'.json_encode(App\\Models\\Memory::where('user_id','{mongo2}')->count()===0);"), timeout=60)
    check("account deletion removes the user's memories", s in (200, 202) and gone, f"{s} {b}")
    s, b = call("GET", "/privacy/processors")
    check("privacy processors mention memories", s == 200 and any("memor" in p.get("data", "") for p in b.get("processors", [])) or s == 200 and not b.get("processors"), str(b)[:200])


# ===========================================================================
# §6 Credit packs (F038) + expiry

def lots_of(uid):
    return php(f"echo '@@'.json_encode(App\\Models\\CreditPurchase::where('user_id',{uid})->orderBy('id')->get()"
               "->map(fn($p)=>['id'=>$p->id,'rem'=>(float)$p->credits_remaining,'status'=>$p->status,'exp'=>$p->expires_at->toIso8601String(),"
               "'refunded'=>(float)$p->refunded_credits,'short'=>(float)$p->refund_shortfall,'expired'=>(float)$p->expired_credits])->all());")


def ledger_types(uid):
    return php(f"echo '@@'.json_encode(App\\Models\\CreditLedger::where('user_id',{uid})->orderBy('id')->get(['type','amount_decimal'])"
               "->map(fn($l)=>[$l->type,(float)$l->amount_decimal])->all());")


def session_obj(uid, pack="pack_10", credits=6500, amount=1000, paid=True, sid=None, pi=None, mode="payment", meta=True):
    sid = sid or "cs_test_" + uuid.uuid4().hex[:16]
    obj = {"id": sid, "object": "checkout.session", "mode": mode, "payment_status": "paid" if paid else "unpaid",
           "status": "complete", "client_reference_id": str(uid), "customer": f"cus_fake_{uid}",
           "payment_intent": pi or "pi_" + uuid.uuid4().hex[:16], "amount_total": amount, "currency": "aud",
           "metadata": {"user_id": str(uid), "pack_code": pack, "credits": str(credits)} if meta else {}}
    return obj


def deduct(uid, amount):
    php(f"$u=App\\Models\\User::find({uid});echo '@@'.json_encode(app(App\\Services\\CreditService::class)->deduct($u,{amount},'phase4 test'));")


if want("s6"):
    section("§6 packs, checkout (fake Stripe), signed webhook, refund, expiry, spend order")
    tok, uid, email, mongo = fresh_user(balance=100)
    s, b = call("GET", "/billing/packs", tok)
    packs = (b or {}).get("packs") or []
    check("GET /billing/packs: the three AUD packs in order",
          s == 200 and [(p["code"], p["credits"], p["price_cents"], p["currency"]) for p in packs]
          == [("pack_5", 3000, 500, "AUD"), ("pack_10", 6500, 1000, "AUD"), ("pack_20", 14000, 2000, "AUD")]
          and all(set(p) == {"code", "name", "credits", "price_cents", "currency"} for p in packs), str(b))
    check("GET /billing/packs needs sign-in", call("GET", "/billing/packs")[0] == 401)

    s, b = call("POST", "/billing/packs/pack_nope/checkout", tok)
    check("unknown pack: 404 PACK_NOT_FOUND", s == 404 and code_of(b) == "PACK_NOT_FOUND", f"{s} {b}")
    php("App\\Models\\CreditPack::where('code','pack_20')->update(['active'=>false]);echo '@@1';")
    s, b = call("POST", "/billing/packs/pack_20/checkout", tok)
    hidden = "pack_20" not in [p["code"] for p in call("GET", "/billing/packs", tok)[1]["packs"]]
    php("App\\Models\\CreditPack::where('code','pack_20')->update(['active'=>true]);echo '@@1';")
    check("an inactive pack: not listed, checkout 404 PACK_NOT_FOUND", s == 404 and code_of(b) == "PACK_NOT_FOUND" and hidden, f"{s} {b}")
    tok_u, uid_u, *_ = fresh_user(verified=False, prefix="p4u")
    s, b = call("POST", "/billing/packs/pack_5/checkout", tok_u)
    check("unverified email: 403 EMAIL_NOT_VERIFIED", s == 403 and code_of(b) == "EMAIL_NOT_VERIFIED", f"{s} {b}")
    s, b = call("POST", "/billing/packs/pack_5/checkout", tok)
    check("Stripe not configured (no STRIPE_SECRET): 503 BILLING_UNAVAILABLE", s == 503 and code_of(b) == "BILLING_UNAVAILABLE", f"{s} {b}")

    out = kernel("checkout", uid, "pack_10", "twice")
    r0 = (out.get("responses") or [{}])[0]
    sess = (out.get("sessions") or [{}])[0]
    check("checkout (fake gateway): 200 {checkout_url, session_id}", r0.get("status") == 200
          and (r0.get("body") or {}).get("checkout_url", "").startswith("https://checkout.stripe.test/") and r0["body"].get("session_id"), str(r0))
    li = (sess.get("line_items") or [{}])[0]
    check("Session: payment mode, inline price_data (aud, 1000, quantity 1), no price id",
          sess.get("mode") == "payment" and li.get("quantity") == 1 and "price" not in li
          and (li.get("price_data") or {}).get("currency") == "aud" and li["price_data"].get("unit_amount") == 1000
          and "12 months" in json.dumps(li["price_data"].get("product_data")), json.dumps(sess)[:400])
    check("Session: client_reference_id, metadata {user_id, pack_code, credits}, also on the payment intent",
          sess.get("client_reference_id") == str(uid) and sess.get("metadata") == {"user_id": str(uid), "pack_code": "pack_10", "credits": "6500"}
          and (sess.get("payment_intent_data") or {}).get("metadata") == sess.get("metadata"), json.dumps(sess)[:400])
    check("Session: success /usage?purchase=success&session_id={CHECKOUT_SESSION_ID}, cancel /usage?purchase=cancelled",
          sess.get("success_url", "").endswith("/usage?purchase=success&session_id={CHECKOUT_SESSION_ID}")
          and sess.get("cancel_url", "").endswith("/usage?purchase=cancelled"), f"{sess.get('success_url')} {sess.get('cancel_url')}")
    check("the Stripe customer is created once and reused (users.stripe_id)",
          out.get("customers") == [["created", f"cus_fake_{uid}"], ["reused", f"cus_fake_{uid}"]] and out.get("stripe_id") == f"cus_fake_{uid}"
          and sess.get("customer") == f"cus_fake_{uid}", str(out.get("customers")))
    out = kernel("checkout-error", uid, "pack_5")
    check("Stripe fails while creating the session: 503 BILLING_UNAVAILABLE",
          (out.get("responses") or [{}])[0].get("status") == 503 and code_of(out["responses"][0].get("body")) == "BILLING_UNAVAILABLE", str(out)[:300])

    # Webhook signature
    body, headers = stripe_signed({"id": "evt_x", "type": "checkout.session.completed", "data": {"object": session_obj(uid)}}, secret="whsec_wrong")
    s, b = call("POST", "/billing/webhook", raw_body=body, headers=headers)
    check("webhook with a bad signature: 400 INVALID_SIGNATURE, nothing granted", s == 400 and code_of(b) == "INVALID_SIGNATURE" and lots_of(uid) == [], f"{s} {b}")
    s, b = call("POST", "/billing/webhook", raw_body=b'{"type":"checkout.session.completed"}', headers={"Content-Type": "application/json"})
    check("webhook without a signature: 400 INVALID_SIGNATURE", s == 400 and code_of(b) == "INVALID_SIGNATURE", f"{s} {b}")
    old_ts = int(time.time()) - 3600
    body, headers = stripe_signed({"id": "evt_old", "type": "ping", "data": {"object": {}}}, ts=old_ts)
    check("webhook signed an hour ago (replay): 400", call("POST", "/billing/webhook", raw_body=body, headers=headers)[0] == 400)

    # Grant
    bal0 = balance_of(uid)
    sobj = session_obj(uid, "pack_10", 6500, 1000)
    s, b = webhook("checkout.session.completed", sobj)
    lots = lots_of(uid)
    check("checkout.session.completed (paid): 200, +6,500 credits, one lot", s == 200 and b.get("received") is True
          and balance_of(uid) == bal0 + 6500 and len(lots) == 1 and lots[0]["rem"] == 6500, f"{s} {b} {balance_of(uid)} {lots}")
    check("ledger type purchase", ["purchase", 6500.0] in ledger_types(uid), str(ledger_types(uid)))
    s, b = webhook("checkout.session.completed", sobj)
    s2, b2 = webhook("checkout.session.async_payment_succeeded", sobj)
    check("the same session again (new event ids, both event types): granted once", s == 200 and s2 == 200
          and balance_of(uid) == bal0 + 6500 and len(lots_of(uid)) == 1, f"{balance_of(uid)}")
    s, b = call("GET", "/billing/purchases", tok)
    p0 = ((b or {}).get("purchases") or [{}])[0]
    exp = p0.get("expires_at", "")
    from datetime import datetime, timezone, timedelta
    try:
        days = (datetime.fromisoformat(exp) - datetime.now(timezone.utc)).days
    except ValueError:
        days = -1
    check("GET /billing/purchases: date, pack, credits, amount, status, credits_remaining, expires_at (+12 months)",
          s == 200 and p0.get("pack_code") == "pack_10" and p0.get("credits") == 6500 and p0.get("amount_cents") == 1000
          and p0.get("currency") == "AUD" and p0.get("status") == "paid" and p0.get("credits_remaining") == 6500
          and p0.get("created_at") and 362 <= days <= 366, f"{p0} days={days}")
    check("GET /billing/purchases: session_id is the Checkout Session id (web success page matches on it)",
          p0.get("session_id") == sobj["id"], f"{p0.get('session_id')} vs {sobj['id']}")
    s, b = call("GET", "/billing/credits/expiring", tok)
    check("GET /billing/credits/expiring: purchased_remaining, lots, next_expiry_at",
          s == 200 and b.get("purchased_remaining") == 6500 and b.get("lots") == [{"credits_remaining": 6500, "expires_at": exp}]
          and b.get("next_expiry_at") == exp, str(b))
    s, b = call("GET", "/user/credits", tok)
    check("the balance endpoint is unchanged for old clients (balance includes purchased credits)", s == 200 and b.get("balance") == bal0 + 6500, str(b))

    unpaid = session_obj(uid, "pack_5", 3000, 500, paid=False)
    s, b = webhook("checkout.session.completed", unpaid)
    check("a completed but unpaid session grants nothing", s == 200 and len(lots_of(uid)) == 1, str(lots_of(uid)))
    unpaid["payment_status"] = "paid"
    s, b = webhook("checkout.session.async_payment_succeeded", unpaid)
    check("…and async_payment_succeeded grants it then", s == 200 and len(lots_of(uid)) == 2 and balance_of(uid) == bal0 + 9500, str(lots_of(uid)))
    s, b = webhook("checkout.session.completed", session_obj(uid, meta=False))
    s2, b2 = webhook("customer.subscription.updated", {"id": "sub_x", "object": "subscription"})
    s3, b3 = webhook("invoice.paid", {"id": "in_x", "object": "invoice", "customer": f"cus_fake_{uid}", "subscription": "sub_x"})
    check("a session that is not a pack, and subscription/invoice events: 200 received, ignored",
          s == s2 == s3 == 200 and len(lots_of(uid)) == 2 and balance_of(uid) == bal0 + 9500)

    # Spend order: free first, then the lot that expires soonest.
    tok2, uid2, *_ = fresh_user(balance=100, prefix="p4s")
    webhook("checkout.session.completed", session_obj(uid2, "pack_10", 6500, 1000, sid=f"cs_late_{RUN}"))
    webhook("checkout.session.completed", session_obj(uid2, "pack_5", 3000, 500, sid=f"cs_soon_{RUN}"))
    php(f"App\\Models\\CreditPurchase::where('stripe_session_id','cs_soon_{RUN}')->update(['expires_at'=>now()->addMonths(2)]);echo '@@1';")
    deduct(uid2, 60)
    l = lots_of(uid2)
    check("spending 60 of 100 free credits leaves both lots whole", [x["rem"] for x in l] == [6500, 3000] and balance_of(uid2) == 9540, str(l))
    deduct(uid2, 140)
    l = lots_of(uid2)
    check("spending past the free credits takes the lot that expires soonest first (pack_5, bought later)",
          [x["rem"] for x in l] == [6500, 2900] and balance_of(uid2) == 9400, str(l))
    st, ev, _ = send(tok2, new_chat(tok2, "spend"), "hello spend order")
    spent = (done_of(ev) or {}).get("credits_deducted", 0)
    l = lots_of(uid2)
    check("a chat reply is charged to the same lot (deductForMessage path)", st == 200 and spent > 0
          and abs(l[1]["rem"] - (2900 - spent)) < 0.001 and l[0]["rem"] == 6500, f"{spent} {l}")
    php(f"$u=App\\Models\\User::find({uid2});app(App\\Services\\Admin\\AdminUserService::class)->adjustCredits($u,-3000,'deduction','phase4 admin debit');echo '@@1';")
    l = lots_of(uid2)
    check("an admin debit spills from the soon lot into the later one", l[1]["rem"] == 0 and abs(l[0]["rem"] - (6500 - (3000 - (2900 - spent)))) < 0.001, str(l))

    # Daily grant counts only the free part.
    target = php("echo '@@'.json_encode((float) App\\Models\\CreditsConfig::first()->daily_credit_grant);")
    before = balance_of(uid2)
    # The command tops up every verified user on the shared stack. Undo it for everyone
    # but this test user afterwards, so seeded fixtures (broke@ = 0, used by phase0b)
    # keep their balances.
    mark = php("echo '@@'.json_encode((int) App\\Models\\CreditLedger::max('id'));")
    rc, outp = artisan("credits:daily-grant")
    php(f"foreach(App\\Models\\CreditLedger::where('id','>',{mark})->where('type','daily_grant')->where('user_id','!=',{uid2})->get() as $l)"
        "{App\\Models\\UserCredit::where('user_id',$l->user_id)->decrement('balance',(float)$l->amount_decimal);"
        "App\\Models\\UserCredit::where('user_id',$l->user_id)->decrement('lifetime_earned',(float)$l->amount_decimal);$l->delete();}echo '@@1';")
    check("credits:daily-grant tops up the FREE part even when purchased credits are held",
          rc == 0 and abs(balance_of(uid2) - (before + target)) < 0.001, f"{before} {balance_of(uid2)} target={target} {outp[-200:]}")

    # Refunds
    tok3, uid3, *_ = fresh_user(balance=0, prefix="p4r")
    pi = "pi_ref_" + RUN
    webhook("checkout.session.completed", session_obj(uid3, "pack_10", 6500, 1000, pi=pi))
    deduct(uid3, 1000)
    s, b = webhook("charge.refunded", {"id": "ch_" + RUN, "object": "charge", "payment_intent": pi, "amount": 1000, "amount_refunded": 500, "refunded": False})
    l = lots_of(uid3)[0]
    check("partial refund (half): takes back half the credits (3,250), from the lot first, status partially_refunded",
          s == 200 and balance_of(uid3) == 2250 and l["rem"] == 2250 and l["refunded"] == 3250 and l["status"] == "partially_refunded", f"{balance_of(uid3)} {l}")
    deduct(uid3, 2000)
    s, b = webhook("charge.refunded", {"id": "ch_" + RUN, "object": "charge", "payment_intent": pi, "amount": 1000, "amount_refunded": 1000, "refunded": True})
    l = lots_of(uid3)[0]
    check("full refund after spending: balance taken to zero, never below; the shortfall is recorded",
          balance_of(uid3) == 0 and l["rem"] == 0 and l["refunded"] == 3500 and l["short"] == 3000 and l["status"] == "refunded", f"{balance_of(uid3)} {l}")
    lt = ledger_types(uid3)
    check("ledger type purchase_refund (negative), twice", [t for t in lt if t[0] == "purchase_refund"] == [["purchase_refund", -3250.0], ["purchase_refund", -250.0]], str(lt))
    webhook("charge.refunded", {"id": "ch_" + RUN, "object": "charge", "payment_intent": pi, "amount": 1000, "amount_refunded": 1000, "refunded": True})
    check("the same refund event again changes nothing", lots_of(uid3)[0] == l and balance_of(uid3) == 0)
    s, b = webhook("charge.refunded", {"id": "ch_unknown", "object": "charge", "payment_intent": "pi_unknown", "amount": 500, "amount_refunded": 500})
    check("a refund for an unknown payment: 200, ignored", s == 200)
    tok4, uid4, *_ = fresh_user(balance=40, prefix="p4f")
    pi4 = "pi_free_" + RUN
    webhook("checkout.session.completed", session_obj(uid4, "pack_5", 3000, 500, pi=pi4))
    webhook("charge.refunded", {"id": "ch4", "object": "charge", "payment_intent": pi4, "amount": 500, "amount_refunded": 500})
    check("a refund of an unspent pack removes exactly its credits; free credits stay", balance_of(uid4) == 40 and lots_of(uid4)[0]["rem"] == 0)

    # Expiry
    tok5, uid5, email5, _ = fresh_user(balance=100, prefix="p4e")
    webhook("checkout.session.completed", session_obj(uid5, "pack_5", 3000, 500, sid=f"cs_exp_{RUN}"))
    webhook("checkout.session.completed", session_obj(uid5, "pack_10", 6500, 1000, sid=f"cs_keep_{RUN}"))
    deduct(uid5, 600)  # 100 free + 500 from the pack_5 lot
    php(f"App\\Models\\CreditPurchase::where('stripe_session_id','cs_exp_{RUN}')->update(['expires_at'=>now()->subMinute(),'paid_at'=>now()->subMonths(12)->subMinute()]);echo '@@1';")
    rc, outp = artisan("credits:expire-purchases", "--no-reminders")
    l = lots_of(uid5)
    check("credits:expire-purchases removes what is left of an expired lot (2,500), ledger expiry",
          rc == 0 and balance_of(uid5) == 6500 and l[0]["rem"] == 0 and l[0]["expired"] == 2500 and l[0]["status"] == "expired"
          and ["expiry", -2500.0] in ledger_types(uid5), f"{balance_of(uid5)} {l} {outp[-200:]}")
    check("an unexpired lot is untouched", l[1]["rem"] == 6500 and l[1]["status"] == "paid")
    rc, outp = artisan("credits:expire-purchases", "--no-reminders")
    check("run again: nothing more is removed (once per lot)", balance_of(uid5) == 6500 and len([t for t in ledger_types(uid5) if t[0] == "expiry"]) == 1)
    s, b = call("GET", "/billing/credits/expiring", tok5)
    check("expiring list drops the expired lot", b.get("purchased_remaining") == 6500 and len(b.get("lots", [])) == 1, str(b))
    tok6, uid6, *_ = fresh_user(balance=0, prefix="p4g")
    webhook("checkout.session.completed", session_obj(uid6, "pack_5", 3000, 500, sid=f"cs_neg_{RUN}"))
    php(f"App\\Models\\UserCredit::where('user_id',{uid6})->update(['balance'=>120]);"
        f"App\\Models\\CreditPurchase::where('stripe_session_id','cs_neg_{RUN}')->update(['expires_at'=>now()->subMinute()]);echo '@@1';")
    artisan("credits:expire-purchases", "--no-reminders")
    check("expiry never takes the balance below zero", balance_of(uid6) == 0 and lots_of(uid6)[0]["expired"] == 120, f"{balance_of(uid6)} {lots_of(uid6)}")

    # Reminder 30 days before
    php(f"App\\Models\\CreditPurchase::where('stripe_session_id','cs_keep_{RUN}')->update(['expires_at'=>now()->addDays(10)]);echo '@@1';")
    rc, outp = artisan("credits:expire-purchases")
    got = wait_until(lambda: [m for m in mailhog_messages(email5) if "expire" in json.dumps(m.get("Content", {}).get("Headers", {}).get("Subject", [])).lower()], timeout=20)
    check("a lot with credits left that expires within 30 days: one reminder email (Mailhog)", got and len(got) == 1, f"{outp[-200:]} {len(got or [])}")
    artisan("credits:expire-purchases")
    time.sleep(1)
    again = [m for m in mailhog_messages(email5) if "expire" in json.dumps(m.get("Content", {}).get("Headers", {}).get("Subject", [])).lower()]
    check("…sent only once", len(again) == 1, str(len(again)))
    sched = artisan("schedule:list")[1]
    check("credits:expire-purchases is scheduled daily; credits:topup is not", "credits:expire-purchases" in sched and "credits:topup" not in sched, sched[-500:])

    # Admin
    rl = artisan("route:list", "--path=admin/credit-packs")[1]
    check("Filament: Billing > Credit packs resource (list, create, edit)", "admin/credit-packs/create" in rl and "admin/credit-packs/{record}/edit" in rl, rl[-300:])


# ===========================================================================
# §8 Subscription code removed

if want("s8"):
    section("§8 plan routes 404, plan / is_pro_only gone, schema dropped")
    tok, uid, email, mongo = fresh_user()
    for method, path in [("GET", "/billing/prices"), ("POST", "/billing/create-checkout-session"), ("POST", "/billing/create-portal-session"),
                         ("GET", "/billing/subscription"), ("GET", "/billing/success")]:
        s, b = call(method, path, tok)
        check(f"{method} {path}: 404", s == 404 and code_of(b) == "NOT_FOUND", f"{s} {b}")
    s, b = call("POST", "/auth/login", body={"email": email, "password": PASSWORD})
    check("sign-in response: user has no plan", s == 200 and isinstance(b.get("user"), dict) and "plan" not in b["user"], str(b.get("user"))[:300])
    s, b = call("GET", "/auth/me", tok)
    me = b.get("user", b) if isinstance(b, dict) else {}
    check("GET /auth/me: no plan", s == 200 and "plan" not in me and "plan" not in b, str(b)[:200])
    s, b = call("GET", "/user/settings", tok)
    check("GET /user/settings: no plan", s == 200 and "plan" not in b, str(b)[:200])
    s, b = call("GET", "/user/credits", tok)
    check("GET /user/credits: balance kept, plan and plan_monthly_credits gone", s == 200 and "balance" in b and "plan" not in b and "plan_monthly_credits" not in b, str(b))
    s, b = call("GET", "/models", tok)
    models = b if isinstance(b, list) else (b.get("models") or b.get("data") or [])
    check("GET /models: no is_pro_only anywhere", s == 200 and models and "is_pro_only" not in json.dumps(b), json.dumps(b)[:200])
    s, b = call("POST", "/user/api-keys", tok, body={"name": "k", "scopes": ["chat"]})
    check("developer API keys: still refused for everyone (as for the free tier), now 403 API_KEYS_UNAVAILABLE",
          s == 403 and code_of(b) == "API_KEYS_UNAVAILABLE", f"{s} {b}")
    made = [call("POST", "/projects", tok, body={"name": f"P{i}"})[0] for i in range(6)]
    check("six projects for one user: no plan cap (unchanged)", made == [201] * 6 or all(m in (200, 201) for m in made), str(made))
    schema = php("$S='Illuminate\\Support\\Facades\\Schema';echo '@@'.json_encode(["
                 "'users'=>array_values(array_intersect(['stripe_customer_id','stripe_subscription_id','subscription_status','subscription_price_id','subscription_interval','subscription_currency','subscription_current_period_end','last_monthly_credit_at','plan'],$S::getColumnListing('users'))),"
                 "'cashier'=>array_values(array_intersect(['stripe_id','pm_type','pm_last_four','trial_ends_at'],$S::getColumnListing('users'))),"
                 "'plans'=>$S::hasTable('subscription_plans')||$S::hasTable('plan_prices'),"
                 "'cashier_tables'=>$S::hasTable('subscriptions')&&$S::hasTable('subscription_items'),"
                 "'pro'=>$S::hasColumn('ai_models','is_pro_only'),"
                 "'cfg'=>array_values(array_intersect(['free_plan_monthly_credits','pro_plan_monthly_credits','team_plan_monthly_credits'],$S::getColumnListing('credits_config')))]);")
    check("users: our plan/subscription columns dropped; Cashier's stripe_id/pm_*/trial_ends_at kept",
          schema["users"] == [] and schema["cashier"] == ["stripe_id", "pm_type", "pm_last_four", "trial_ends_at"], str(schema))
    check("subscription_plans and plan_prices dropped; Cashier's subscriptions tables kept", schema["plans"] is False and schema["cashier_tables"] is True, str(schema))
    check("ai_models.is_pro_only and the monthly plan-grant config columns dropped", schema["pro"] is False and schema["cfg"] == [], str(schema))
    cmds = artisan("list", "credits")[1]
    check("artisan: credits:daily-grant and credits:expire-purchases are there", "credits:daily-grant" in cmds and "credits:expire-purchases" in cmds, cmds[-400:])


# ---------------------------------------------------------------------------
print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
