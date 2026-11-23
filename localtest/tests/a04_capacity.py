"""A04 capacity check: long SSE streams must not lock out /up, the API or the admin panel.

Runs against the LOCALTEST stack only:  python -I a04_capacity.py [options]
Stdlib only. Refuses to run against anything but localhost.

Two phases:
  1. LOAD      K concurrent `[fake:slow]` chat streams (default: www max_children - 2).
               /up, /api/auth/config and /admin/login must each answer "fast": no slower than
               their own idle latency (measured first) plus --slack seconds. Relative, because
               Laravel on a Windows bind mount already takes ~1-1.5s per request when idle.
  2. SATURATE  as many streams as the chat (www) pool has workers, so it is completely busy.
               /admin/login must still answer fast, because nginx routes
               /admin, /livewire and /filament to the separate `admin` FPM pool (A04).
               /up and /api are reported, not asserted: they share the chat pool on purpose,
               so /up truthfully goes slow when a user's request could not be served either.

Per-worker memory of every php-fpm process is sampled inside potatoai_app (from /proc;
the container has no ps) while the streams are open and printed per pool. That table is
where the production max_children figure in docker/A04-RUNBOOK.md comes from.

Streams are closed by the client as soon as the probes are done. The backend notices
the abort on the next token (connection_aborted()), so workers come back within ~2s and
a run holds the pool for roughly --hold seconds, not the fake's full 60s.

Each stream uses its own user (a04-load-N@localtest.dev, created on first use, topped up
to 1000 credits every run), so the per-user open-stream cap (STREAM_LIMIT, default 2)
never refuses one.
"""
import argparse
import http.client
import json
import random
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

HOST, PORT = "127.0.0.1", 8000  # not "localhost": on Windows that tries ::1 first and adds ~0.6s per connection
API = f"http://{HOST}:{PORT}/api"
BASE = f"http://{HOST}:{PORT}"
if urllib.parse.urlparse(API).hostname not in ("localhost", "127.0.0.1"):
    sys.exit("a04_capacity.py only runs against the local stack")

PASSWORD = "Admin@321"
APP = "potatoai_app"
results = []


def check(name, ok, detail=""):
    results.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + (f"  -- {detail}" if detail else ""), flush=True)


def info(msg):
    print("     " + msg, flush=True)


def rand_ip():
    return f"198.51.100.{random.randint(1, 254)}"


def call(method, path, token=None, body=None, ip=None, timeout=30):
    data, h = None, {"Accept": "application/json"}
    if body is not None:
        data, h["Content-Type"] = json.dumps(body).encode(), "application/json"
    if token:
        h["Authorization"] = "Bearer " + token
    h["X-Forwarded-For"] = ip or rand_ip()
    req = urllib.request.Request(API + path, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw, status = r.read().decode(errors="replace"), r.status
    except urllib.error.HTTPError as e:
        raw, status = e.read().decode(errors="replace"), e.code
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, raw


def docker(*args, stdin=None, timeout=180):
    # stdin goes in as bytes: text mode on Windows would turn LF into CRLF and break `sh -s`.
    out = subprocess.run(["docker", *args], input=stdin.encode() if stdin else None, capture_output=True, timeout=timeout)
    out.stdout, out.stderr = out.stdout.decode(errors="replace"), out.stderr.decode(errors="replace")
    return out


def tinker(code):
    out = docker("exec", APP, "php", "artisan", "tinker", "--execute", code)
    for line in reversed(out.stdout.splitlines()):
        if line.startswith("@@"):
            return json.loads(line[2:])
    raise RuntimeError(f"tinker returned no result: {out.stdout[-400:]} {out.stderr[-400:]}")


# ---------------------------------------------------------------------------
# FPM pool layout and memory, read from inside the app container.

def fpm_pools():
    """{pool: {key: value}} from `php-fpm -tt` (the effective, merged config)."""
    out = docker("exec", APP, "php-fpm", "-tt")
    pools, cur = {}, None
    for line in (out.stdout + out.stderr).splitlines():
        m = re.search(r"NOTICE:\s+\[(\w+)\]\s*$", line)
        if m:
            cur = m.group(1)
            if cur != "global":
                pools[cur] = {}
            continue
        m = re.search(r"NOTICE:\s+(\S+) = (.*)$", line)
        if m and cur and cur != "global":
            pools[cur][m.group(1)] = m.group(2).strip()
    return pools


MEM_SH = r"""
for p in /proc/[0-9]*; do
  c=$(tr '\0' ' ' < $p/cmdline 2>/dev/null) || continue
  case "$c" in php-fpm*) ;; *) continue;; esac
  printf '%s|%s|%s|%s|%s|%s\n' "${p#/proc/}" "$c" \
    "$(awk '/^VmRSS/{print $2}' $p/status)" "$(awk '/^RssAnon/{print $2}' $p/status)" \
    "$(awk '/^RssShmem/{print $2}' $p/status)" "$(awk '/^VmHWM/{print $2}' $p/status)"
done
echo "cgroup|$(cat /sys/fs/cgroup/memory.current 2>/dev/null)|$(cat /sys/fs/cgroup/memory.peak 2>/dev/null)"
"""


def fpm_memory():
    """Per-pool worker memory in MiB: count, anon (private) max/mean, rss max, shmem max, hwm max."""
    out = docker("exec", "-i", "-u", "root", APP, "sh", "-s", stdin=MEM_SH, timeout=30).stdout
    pools, cg = {}, (None, None)
    for line in out.splitlines():
        parts = line.split("|")
        if parts[0] == "cgroup":
            cg = tuple(int(x) / 2**20 if x.strip().isdigit() else None for x in parts[1:3])
            continue
        if len(parts) != 6:
            continue
        _, cmd, rss, anon, shm, hwm = parts
        m = re.search(r"pool (\w+)", cmd)
        name = m.group(1) if m else "master"
        pools.setdefault(name, []).append(tuple(int(x or 0) / 1024 for x in (rss, anon, shm, hwm)))
    return pools, cg


def print_memory(label, pools, cg):
    info(f"memory [{label}]  cgroup current={cg[0] or 0:.0f} MiB peak-since-start={cg[1] or 0:.0f} MiB")
    for name, rows in sorted(pools.items()):
        anon = [r[1] for r in rows]
        info(f"  {name:<7} n={len(rows):<2} anon max={max(anon):6.1f} mean={sum(anon)/len(anon):6.1f} MiB"
             f"  rss max={max(r[0] for r in rows):6.1f}  shmem(opcache) max={max(r[2] for r in rows):6.1f}"
             f"  hwm max={max(r[3] for r in rows):6.1f}  anon sum={sum(anon):6.1f}")


# ---------------------------------------------------------------------------
# Users and streams.

def ensure_users(n):
    """a04-load-1..n@localtest.dev: verified, 1000 credits, plain users. Returns tokens."""
    emails = [f"a04-load-{i}@localtest.dev" for i in range(1, n + 1)]
    for email in emails:
        s, b = call("POST", "/auth/login", body={"email": email, "password": PASSWORD})
        if s in (401, 404, 422):
            call("POST", "/auth/users/register",
                 body={"email": email, "password": PASSWORD, "password_confirmation": PASSWORD, "name": "A04 load"})
    got = tinker(
        "$n=0;foreach(" + json.dumps(emails).replace('"', "'") + " as $e){"
        "$u=App\\Models\\User::where('email',$e)->first(); if(!$u){continue;}"
        "$u->email_verified_at=$u->email_verified_at??now();$u->save();"
        "$c=App\\Models\\UserCredit::firstOrNew(['user_id'=>$u->id]);$c->balance=1000;"
        "$c->lifetime_earned=max((float)($c->lifetime_earned??0),1000);$c->lifetime_spent=$c->lifetime_spent??0;$c->save();$n++;}"
        "echo '@@'.$n;")
    tokens = []
    for email in emails:
        s, b = call("POST", "/auth/login", body={"email": email, "password": PASSWORD})
        tok = (b.get("token") or b.get("access_token")) if isinstance(b, dict) else None
        if not tok:
            raise RuntimeError(f"login failed for {email}: {s} {str(b)[:200]}")
        tokens.append(tok)
    return tokens, got


class Stream(threading.Thread):
    """One `[fake:slow]` chat stream, held open until `stop` is set, then closed by the client."""

    def __init__(self, token, stop):
        super().__init__(daemon=True)
        self.token, self.stop = token, stop
        self.status, self.t_headers, self.t_first, self.tokens, self.error = None, None, None, 0, None

    def run(self):
        t0 = time.monotonic()
        try:
            s, b = call("POST", "/chats", self.token, body={"title": "a04 capacity"})
            chat_id = (b.get("id") or b.get("_id")) if isinstance(b, dict) else None
            if not chat_id:
                raise RuntimeError(f"create chat {s}")
            boundary = "----a04" + uuid.uuid4().hex
            body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"content\"\r\n\r\n"
                    f"a04 capacity [fake:slow]\r\n--{boundary}--\r\n").encode()
            conn = http.client.HTTPConnection(HOST, PORT, timeout=120)
            t0 = time.monotonic()
            conn.request("POST", f"/api/chats/{chat_id}/messages", body=body, headers={
                "Authorization": "Bearer " + self.token, "Accept": "text/event-stream",
                "Content-Type": f"multipart/form-data; boundary={boundary}", "X-Forwarded-For": rand_ip()})
            resp = conn.getresponse()
            self.status, self.t_headers = resp.status, time.monotonic() - t0
            if resp.status != 200:
                resp.read()
                return
            while not self.stop.is_set():
                line = resp.fp.readline()
                if not line:
                    break
                if b'"type":"token"' in line:
                    self.tokens += 1
                    if self.t_first is None:
                        self.t_first = time.monotonic() - t0
            conn.sock.close()  # client abort; the backend stops on its next token
        except Exception as e:  # noqa: BLE001 -- reported, not raised
            self.error = f"{type(e).__name__}: {e}"


def probe(url, timeout):
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"Accept": "text/html,application/json"}),
                                    timeout=timeout) as r:
            r.read()
            return r.status, time.monotonic() - t0
    except urllib.error.HTTPError as e:
        return e.code, time.monotonic() - t0
    except Exception:  # noqa: BLE001 -- a timeout is the interesting result
        return "timeout", time.monotonic() - t0


PATHS = ("/up", "/api/auth/config", "/admin/login")


def probe_all(probe_timeout, tries=3):
    timings = {}
    for path in PATHS:
        worst, statuses = 0.0, []
        for _ in range(tries):
            st, dt = probe(BASE + path, probe_timeout)
            statuses.append(st)
            worst = max(worst, dt)
            if st == "timeout":
                break
        timings[path] = (statuses, worst)
        info(f"  probe {path:<18} statuses={statuses} worst={worst:.2f}s")
    return timings


def run_phase(label, tokens, hold, probe_timeout):
    stop = threading.Event()
    streams = [Stream(t, stop) for t in tokens]
    for s in streams:
        s.start()
    # Wait until every stream is producing tokens (each one now pins an FPM worker).
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and not all(s.tokens >= 2 or s.status not in (None, 200) or s.error
                                                  for s in streams):
        time.sleep(0.5)
    live = sum(1 for s in streams if s.tokens >= 1)
    first = [s.t_first for s in streams if s.t_first]
    info(f"{label}: {live}/{len(streams)} streams producing tokens"
         + (f", first token after {min(first):.1f}-{max(first):.1f}s" if first else "")
         + (f", other statuses {sorted({str(s.status) for s in streams if s.status != 200})}" if any(s.status != 200 for s in streams) else "")
         + (f", errors {[s.error for s in streams if s.error][:2]}" if any(s.error for s in streams) else ""))

    pools, cg = fpm_memory()
    print_memory(f"{label}, {live} streams open", pools, cg)

    timings = probe_all(probe_timeout)

    t_hold_end = time.monotonic() + max(0, hold - 0)
    while time.monotonic() < t_hold_end and any(s.is_alive() for s in streams):
        time.sleep(0.5)
    stop.set()
    for s in streams:
        s.join(timeout=10)
    return live, timings


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--streams", type=int, help="streams in the LOAD phase (default: www max_children - 2)")
    # 4s, not less: on Windows + Docker Desktop the idle latency alone swings 0.5-1.7s, and
    # 12 streams plus other people's tests add CPU noise. A request queued behind the
    # streams instead waits for one to finish (60s with [fake:slow]) and hits the 10s
    # probe timeout, so 4s still cleanly separates "served" from "locked out".
    ap.add_argument("--slack", type=float, default=4.0,
                    help="seconds a probe may be slower than its idle latency and still count as fast")
    ap.add_argument("--hold", type=float, default=3.0, help="seconds to keep streams open after probing")
    ap.add_argument("--no-saturate", action="store_true", help="skip the SATURATE phase")
    args = ap.parse_args()
    probe_timeout = 10.0

    pools = fpm_pools()
    www = pools.get("www", {})
    www_max = int(www.get("pm.max_children", "5"))
    admin = pools.get("admin")
    print("== FPM pools (effective config from php-fpm -tt)")
    for name, cfg in pools.items():
        info(f"[{name}] listen={cfg.get('listen')} pm={cfg.get('pm')} max_children={cfg.get('pm.max_children')} "
             f"max_requests={cfg.get('pm.max_requests')} request_terminate_timeout={cfg.get('request_terminate_timeout')} "
             f"clear_env={cfg.get('clear_env')}")
    check("A04 a separate `admin` FPM pool exists", admin is not None,
          f"pools={list(pools)}")

    load_k = args.streams or max(1, www_max - 2)
    sat_k = www_max
    need = max(load_k, 0 if args.no_saturate else sat_k)
    tokens, _ = ensure_users(need)

    pools0, cg0 = fpm_memory()
    print("\n== Idle")
    print_memory("idle", pools0, cg0)
    probe_all(probe_timeout, tries=1)  # warm-up (opcache, route cache), not counted
    idle = probe_all(probe_timeout)
    limit = {p: idle[p][1] + args.slack for p in PATHS}
    info("fast = idle worst + slack: " + ", ".join(f"{p} <= {limit[p]:.2f}s" for p in PATHS))

    print(f"\n== LOAD: {load_k} concurrent [fake:slow] streams (www max_children={www_max})")
    live, t = run_phase("LOAD", tokens[:load_k], args.hold, probe_timeout)
    check(f"A04 LOAD all {load_k} streams are producing tokens", live == load_k, f"{live}/{load_k}")
    for path in PATHS:
        st, worst = t[path]
        check(f"A04 LOAD {path} answers fast (<= {limit[path]:.2f}s)",
              all(s == 200 for s in st) and worst <= limit[path], f"statuses={st} worst={worst:.2f}s")

    if not args.no_saturate:
        time.sleep(3)  # let the LOAD workers finish their abort and go idle
        print(f"\n== SATURATE: {sat_k} streams = every chat (www) worker busy")
        live, t = run_phase("SATURATE", tokens[:sat_k], args.hold, probe_timeout)
        check(f"A04 SATURATE {sat_k} streams hold the whole chat pool", live >= sat_k - 1, f"{live}/{sat_k}")
        st, worst = t["/admin/login"]
        check(f"A04 SATURATE /admin/login still answers fast (<= {limit['/admin/login']:.2f}s, reserved admin pool)",
              all(s == 200 for s in st) and worst <= limit["/admin/login"], f"statuses={st} worst={worst:.2f}s")
        for path in ("/up", "/api/auth/config"):
            st, worst = t[path]
            info(f"(informational) {path} with the chat pool full: statuses={st} worst={worst:.2f}s "
                 "-- shares the chat pool by design")

    time.sleep(2)
    pools1, cg1 = fpm_memory()
    print("\n== After")
    print_memory("after streams closed", pools1, cg1)

    print(f"\n{sum(results)}/{len(results)} passed")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
