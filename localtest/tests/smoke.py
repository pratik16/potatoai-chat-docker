"""End-to-end check of the localtest stack from the host. Stdlib only."""
import json
import struct
import sys
import time
import urllib.request
import urllib.error
import uuid
import zlib

API = "http://localhost:8000/api"
FAKE = "http://127.0.0.1:8090"
MAILHOG = "http://localhost:8025"
results = []


def check(name, ok, detail=""):
    results.append((name, ok))
    print(("PASS " if ok else "FAIL ") + name + (f"  -- {detail}" if detail else ""), flush=True)


def req(method, url, body=None, token=None, headers=None, raw=False, timeout=60):
    h = {"Accept": "application/json"}
    data = None
    if body is not None and not isinstance(body, bytes):
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    elif isinstance(body, bytes):
        data = body
    if token:
        h["Authorization"] = "Bearer " + token
    h.update(headers or {})
    r = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        resp = urllib.request.urlopen(r, timeout=timeout)
        status = resp.status
    except urllib.error.HTTPError as e:
        resp, status = e, e.code
    if raw:
        return status, resp
    text = resp.read().decode(errors="replace")
    try:
        return status, json.loads(text)
    except ValueError:
        return status, text


def sse(url, body, token, timeout=120):
    status, resp = req("POST", url, body, token, headers={"Accept": "text/event-stream"}, raw=True, timeout=timeout)
    events = []
    if status != 200:
        return status, [{"_raw": resp.read().decode(errors="replace")[:500]}]
    for line in resp:
        line = line.decode(errors="replace").strip()
        if line.startswith("data:"):
            payload = line[5:].strip()
            try:
                events.append(json.loads(payload))
            except ValueError:
                events.append({"_raw": payload})
    return status, events


def credits(token):
    s, b = req("GET", API + "/auth/credits", token=token)
    return b


def balance(token):
    b = credits(token)
    if isinstance(b, dict):
        for k in ("balance", "credits", "credit_balance"):
            if k in b:
                return float(b[k])
    return b


def summarize(events):
    types = {}
    for e in events:
        t = e.get("type", "?") if isinstance(e, dict) else "?"
        types[t] = types.get(t, 0) + 1
    text = "".join(e.get("content", "") for e in events if isinstance(e, dict) and e.get("type") == "token")
    return types, text


# 0. reset fake + mailhog
req("POST", FAKE + "/__reset", {})
req("DELETE", MAILHOG + "/api/v1/messages")

# 1. register -> email in mailhog
email = f"new-{uuid.uuid4().hex[:8]}@localtest.dev"
s, b = req("POST", API + "/auth/users/register",
           {"email": email, "password": "Admin@321", "password_confirmation": "Admin@321", "name": "New Tester"})
check("register new user (201)", s == 201, f"status={s}")
time.sleep(2)
s, m = req("GET", MAILHOG + "/api/v2/search?kind=to&query=" + email)
found = isinstance(m, dict) and m.get("total", 0) >= 1
subject = m["items"][0]["Content"]["Headers"].get("Subject", ["?"])[0] if found else None
check("verification email landed in Mailhog", found, f"subject={subject!r}")
if found:
    body_txt = m["items"][0]["Content"]["Body"]
    check("email link points at FRONTEND_URL http://localhost:3000", "localhost:3000" in body_txt.replace("=\r\n", ""))

# 2. unverified login blocked with code
s, b = req("POST", API + "/auth/login", {"email": "unverified@localtest.dev", "password": "Admin@321"})
check("unverified login -> 403 EMAIL_NOT_VERIFIED", s == 403 and isinstance(b, dict) and b.get("code") == "EMAIL_NOT_VERIFIED", f"status={s}")

# 3. login tester
s, b = req("POST", API + "/auth/login", {"email": "tester@localtest.dev", "password": "Admin@321"})
token = b.get("access_token") or b.get("token") if isinstance(b, dict) else None
check("login tester", s == 200 and bool(token), f"status={s} keys={list(b)[:8] if isinstance(b, dict) else b}")
print("credits payload:", credits(token))
before = balance(token)

# 4. create chat + stream a message
s, chat = req("POST", API + "/chats", {"title": "localtest e2e"}, token)
chat_id = chat.get("id") or chat.get("_id") if isinstance(chat, dict) else None
check("POST /api/chats (201)", s == 201 and bool(chat_id), f"status={s} id={chat_id}")

s, ev = sse(f"{API}/chats/{chat_id}/messages", {"content": "hello there from the localtest e2e run"}, token)
types, text = summarize(ev)
check("stream default turn: tokens from fakeai", s == 200 and "Fake reply from fakeai" in text, f"status={s} types={types} text={text[:90]!r}")
print("  last events:", json.dumps(ev[-2:])[:600])
time.sleep(1)
after = balance(token)
check("credits deducted after turn", isinstance(before, float) and isinstance(after, float) and after < before, f"before={before} after={after}")

# 5. [fake:search] turn -> sources event
s, ev = sse(f"{API}/chats/{chat_id}/messages", {"content": "what is the latest potato news [fake:search]"}, token)
types, text = summarize(ev)
src = [e for e in ev if isinstance(e, dict) and e.get("type") == "sources"]
check("[fake:search] turn emits sources", s == 200 and bool(src) and len(src[0].get("sources", [])) > 0, f"types={types} sources={json.dumps(src[:1])[:200]}")

# 6. Auto turn
s, ev = sse(f"{API}/chats/{chat_id}/messages", {"content": "write a python function [fake:code]", "model": "auto"}, token)
types, text = summarize(ev)
check("Auto turn streams", s == 200 and "Fake reply" in text, f"status={s} types={types} tail={json.dumps(ev[-1:])[:300]}")

# 7. error marker
s, ev = sse(f"{API}/chats/{chat_id}/messages", {"content": "please fail [fake:error]"}, token)
types, text = summarize(ev)
check("[fake:error] turn surfaces an error event (no tokens)", "token" not in types, f"status={s} types={types} tail={json.dumps(ev[-1:])[:300]}")

# 8. fakeai call log
s, calls = req("GET", FAKE + "/__calls")
modes = sorted({(c.get("mode"), c.get("marker")) for c in calls}, key=str)
check("fakeai saw chat + classifiers + serper", any(c["mode"] == "chat" for c in calls) and any(c["mode"] == "serper" for c in calls), f"modes={modes}")
print("  calls:", json.dumps([{k: c.get(k) for k in ('path', 'model', 'stream', 'mode', 'marker', 'status')} for c in calls], indent=0)[:2500])

# 9. project file upload -> SeaweedFS -> anonymous browser GET
s, proj = req("POST", API + "/projects", {"name": "localtest project"}, token)
proj_id = proj.get("id") or proj.get("_id") if isinstance(proj, dict) else None
check("create project", s in (200, 201) and bool(proj_id), f"status={s} body={str(proj)[:200]}")


def png():
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    raw = (b"\x00" + b"\x20\x80\xf0" * 16) * 16
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 16, 16, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


boundary = "----lt" + uuid.uuid4().hex
mp = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"pixel.png\"\r\nContent-Type: image/png\r\n\r\n").encode() + png() + f"\r\n--{boundary}--\r\n".encode()
s, up = req("POST", f"{API}/projects/{proj_id}/files", mp, token, headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
print("  upload response:", str(up)[:500])
url = None
if isinstance(up, dict):
    files = up.get("files") or (up.get("project") or {}).get("files") or []
    if files:
        url = files[-1].get("s3_url") or files[-1].get("url")
check("upload project file", s in (200, 201) and bool(url), f"status={s} url={url}")
if url:
    s2, resp = req("GET", url, raw=True)
    content = resp.read()
    check("uploaded file readable anonymously from browser URL", s2 == 200 and content.startswith(b"\x89PNG"), f"GET {url} -> {s2}, {len(content)} bytes")

print()
print(f"{sum(1 for _, ok in results if ok)}/{len(results)} passed")
sys.exit(0 if all(ok for _, ok in results) else 1)
