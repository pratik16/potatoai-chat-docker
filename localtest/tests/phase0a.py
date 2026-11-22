"""Phase 0a checks (replica plan A01, A13, A21) against the LOCALTEST stack only.

Run after `localtest/up.ps1`:  python -I phase0a.py
Stdlib only. Refuses to run against anything but localhost.
"""
import json
import sys
import urllib.error
import urllib.request

API = "http://localhost:8000/api"
assert API.startswith("http://localhost:"), "phase0a.py only runs against the local stack"

results = []


def check(name, ok, detail=""):
    results.append(ok)
    print(("PASS " if ok else "FAIL ") + name + (f"  -- {detail}" if detail else ""), flush=True)


def call(method, path, token=None, body=None):
    data = json.dumps(body if body is not None else {}).encode()
    req = urllib.request.Request(API + path, data=data if method != "GET" else None, method=method)
    req.add_header("Accept", "application/json")
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read().decode()
            return r.status, raw
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def login(email):
    status, raw = call("POST", "/auth/login", body={"email": email, "password": "Admin@321"})
    d = json.loads(raw)
    return d.get("access_token") or d.get("token") or (d.get("data") or {}).get("token")


def code_of(raw):
    try:
        return json.loads(raw).get("code")
    except ValueError:
        return None


tester = login("tester@localtest.dev")      # super_admin in the localtest seed
normal = login("broke@localtest.dev")       # verified, plain user
check("login tester and a normal user", bool(tester and normal))

# A01: unbilled legacy LLM routes are gone
for path in ("/chat/abc/send", "/prompt-enhance", "/gemini-script"):
    s, _ = call("POST", path, tester)
    check(f"A01 POST {path} -> 404", s == 404, f"got {s}")

# A13: video routes not registered while VIDEO_ENABLED is off
for method, path in (("POST", "/videos"), ("GET", "/videos"), ("GET", "/videos/abc/status"), ("POST", "/image-to-video")):
    s, _ = call(method, path, tester)
    check(f"A13 {method} {path} -> 404", s == 404, f"got {s}")

# A21: learning routes are admin-only
s, raw = call("POST", "/communication/seek", normal)
check("A21 normal user on /communication/seek -> 403 LEARNING_NOT_ALLOWED",
      s == 403 and code_of(raw) == "LEARNING_NOT_ALLOWED", f"got {s} {code_of(raw)}")
s, raw = call("GET", "/communication/ping", normal)
check("A21 normal user on /communication/ping -> 403", s == 403, f"got {s}")
s, raw = call("GET", "/communication/ping", tester)
check("A21 admin on /communication/ping -> 200", s == 200, f"got {s}")

# Regression: normal chat API still reachable
s, _ = call("GET", "/chats", tester)
check("regression GET /chats -> 200", s == 200, f"got {s}")

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
