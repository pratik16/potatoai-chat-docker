#!/usr/bin/env python3
"""
fakeai — an OpenAI/OpenRouter-compatible fake for the PotatoAIHub local test stack.

Stdlib only (no pip). Runs inside python:3.12-alpine on the localtest internal
network as http://fakeai:8090. The backend reaches it through
OPENROUTER_BASE_URL=http://fakeai:8090/api/v1 and SERPER_BASE_URL=http://fakeai:8090/serper.

Endpoints
  POST /api/v1/chat/completions   chat (stream + non-stream), classifiers, JSON mode, images
  POST /serper/search             Serper-shaped organic results
  POST /api/v1/embeddings         deterministic 1536-dim bag-of-words vectors (RAG index/query)
  GET  /__calls                   JSON list of requests received (for tests)
  POST /__reset                   clear that list
  GET  /__health                  liveness

Markers (put them anywhere in the LAST user message):
  default             short reply echoing a few words of the prompt
  [fake:long]         ~2,000 tokens streamed over ~10 s
  [fake:slow]         1 token per second for 60 s
  [fake:think]        a few delta.reasoning chunks before the content
  [fake:error]        HTTP 500
  [fake:429]          HTTP 429 (rate limited)
  [fake:spend-limit]  HTTP 402 with an OpenRouter-style insufficient-credits body
  [fake:search]       freshness classifier answers needs_live=true (triggers Serper)
  [fake:code]         Auto-routing classifier answers "coding"
  [fake:math]         Auto-routing classifier answers "reasoning_math"
  [fake:type=<label>] Auto-routing classifier answers <label>
  [fake:image]        force an image (data: URL PNG) reply
  [fake:classifier-error]  both classifiers get HTTP 500 (main reply is unaffected)
  [fake:title-error]  the chat-title call (GenerateChatTitle) gets HTTP 500
  [fake:title-slow]   the chat-title call takes 20 s (past its timeout)
  [fake:summary-error] anywhere in a chat: the continue-summary call (Phase 4 §4) gets HTTP 500
  [fake:memory-error] the memory-extraction call (Phase 4 §5) gets HTTP 500

Continue-summary calls (system prompt starting SUMMARY_PREFIX) answer
"Fake summary of N messages. First: <5 words>. Last: <5 words>." (mode "summary").
Memory-extraction calls (MEMORY_PREFIX, JSON mode) answer {"facts": [...]}: every sentence
of the current user message starting "My", "I am", "I'm", "I prefer", "I like", "I love",
"I live", "I work", "I have", "I use" or "Call me", at most 3 (mode "memory").

The chat-title call (system prompt starting TITLE_PREFIX) answers
"Fake Title <first 3 words of the first user message>". Chat records carry `system`
(the first 4,000 characters of the system prompt).

Error/slow/long markers apply only to the MAIN completion, never to the
classifiers, so a [fake:429] test does not put the Auto classifier into its
cooldown and poison the next few turns.

Hooks: see CLASSIFIERS (list of (name, detector, responder)) and is_image_request()
below. Add a new detector there when backend-php introduces a new non-stream call.
"""

import hashlib
import json
import math
import os
import re
import struct
import sys
import threading
import time
import uuid
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("FAKEAI_PORT", "8090"))
LONG_TOKENS = int(os.environ.get("FAKEAI_LONG_TOKENS", "2000"))
LONG_SECONDS = float(os.environ.get("FAKEAI_LONG_SECONDS", "10"))
SLOW_TOKENS = int(os.environ.get("FAKEAI_SLOW_TOKENS", "60"))
SLOW_INTERVAL = float(os.environ.get("FAKEAI_SLOW_INTERVAL", "1"))
MAX_CALLS = 2000

MARKER_RE = re.compile(r"\[fake:([a-z0-9_=\-]+)\]", re.IGNORECASE)

FRESHNESS_PREFIX = "You decide if a chat message needs live/recent web information"
QTYPE_PREFIX = "Classify the user's message into exactly one of these 8 types:"
# GenerateChatTitle::SYSTEM_PROMPT (replica F030). Answered with a short, deterministic title.
TITLE_PREFIX = "You write short titles for chat conversations."
# ChatSummaryService::SYSTEM_PROMPT (replica G03, Phase 4 §4).
SUMMARY_PREFIX = "You summarise a chat conversation so it can be continued in a new chat."
# ExtractMemories::SYSTEM_PROMPT (replica F011, Phase 4 §5).
MEMORY_PREFIX = "You extract durable facts about the user"
QTYPE_LABELS = (
    "coding", "general", "reasoning_math", "creative_writing",
    "vision_image", "document_analysis", "translation", "summarization",
)

_calls = []
_calls_lock = threading.Lock()
# The `provider` routing object of the chat request being handled on this thread, copied
# onto every record (Phase 3 §6: tests assert data_collection "deny" reached the provider).
_req = threading.local()


def record(entry):
    entry["ts"] = time.time()
    entry.setdefault("provider", getattr(_req, "provider", None))
    with _calls_lock:
        _calls.append(entry)
        if len(_calls) > MAX_CALLS:
            del _calls[: len(_calls) - MAX_CALLS]


# ─── message helpers ─────────────────────────────────────────────────────────

def content_text(content):
    """messages[].content is a string OR a list of blocks ({type:text,text} / {type:image_url})."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text", "")))
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(parts)
    return ""


def last_user_text(messages):
    for m in reversed(messages or []):
        if isinstance(m, dict) and m.get("role") == "user":
            return content_text(m.get("content"))
    return ""


def system_text(messages):
    for m in messages or []:
        if isinstance(m, dict) and m.get("role") == "system":
            return content_text(m.get("content"))
    return ""


def markers_in(text):
    return [m.lower() for m in MARKER_RE.findall(text or "")]


def strip_markers(text):
    return MARKER_RE.sub("", text or "").strip()


def estimate_tokens(text):
    return max(1, len(text or "") // 4)


def prompt_tokens(messages):
    return sum(estimate_tokens(content_text(m.get("content"))) for m in messages or [] if isinstance(m, dict))


# ─── fake payload builders ──────────────────────────────────────────────────

def tiny_png(width=64, height=64, rgb=(242, 140, 40)):
    """A valid solid-colour PNG built with zlib/struct (no Pillow)."""
    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    row = b"\x00" + bytes(rgb) * width
    raw = row * height
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


_PNG_DATA_URL = None


def png_data_url():
    global _PNG_DATA_URL
    if _PNG_DATA_URL is None:
        import base64
        _PNG_DATA_URL = "data:image/png;base64," + base64.b64encode(tiny_png()).decode("ascii")
    return _PNG_DATA_URL


def resolve_ref(schema, root):
    ref = schema.get("$ref") if isinstance(schema, dict) else None
    if not ref or not ref.startswith("#/"):
        return schema
    node = root
    for part in ref[2:].split("/"):
        node = node.get(part, {}) if isinstance(node, dict) else {}
    return node


def from_schema(schema, root=None, depth=0):
    """Minimal value satisfying a JSON schema: strings 'fake', numbers 0, bools false,
    arrays [] (or minItems items), objects with every listed property, enums first value."""
    root = root if root is not None else schema
    if depth > 12 or not isinstance(schema, dict):
        return None
    schema = resolve_ref(schema, root)
    if "const" in schema:
        return schema["const"]
    if schema.get("enum"):
        return schema["enum"][0]
    for key in ("anyOf", "oneOf", "allOf"):
        if schema.get(key):
            return from_schema(schema[key][0], root, depth + 1)
    t = schema.get("type")
    if isinstance(t, list):
        t = next((x for x in t if x != "null"), "null")
    if t is None:
        t = "object" if "properties" in schema else "string"
    if t == "object":
        props = schema.get("properties", {}) or {}
        # Strict json_schema mode requires every property anyway, so fill all of them.
        return {k: from_schema(v, root, depth + 1) for k, v in props.items()}
    if t == "array":
        n = int(schema.get("minItems", 0) or 0)
        return [from_schema(schema.get("items", {}), root, depth + 1) for _ in range(n)]
    if t == "string":
        s = "fake"
        min_len = int(schema.get("minLength", 0) or 0)
        return s if len(s) >= min_len else s + "x" * (min_len - len(s))
    if t == "integer":
        return int(schema.get("minimum", 0) or 0)
    if t == "number":
        return float(schema.get("minimum", 0) or 0)
    if t == "boolean":
        return False
    return None


# ─── classifier hooks (non-stream) ──────────────────────────────────────────

def current_prompt(text):
    """Classifier user messages embed earlier turns; only the CURRENT message's
    markers count, or a [fake:search] from turn 1 would leak into turn 2."""
    for sep in ("Current user message:\n", "CURRENT MESSAGE:\n"):
        if sep in text:
            return text.split(sep, 1)[1]
    return text


def detect_freshness(body, messages):
    return system_text(messages).startswith(FRESHNESS_PREFIX)


def respond_freshness(body, messages, marks):
    prompt = current_prompt(last_user_text(messages))
    if "search" in marks:
        query = strip_markers(prompt)[:40] or "fake search"
        return json.dumps({"needs_live": True, "reason": "fake", "search_queries": [query]})
    return json.dumps({"needs_live": False, "reason": "fake", "search_queries": []})


def detect_qtype(body, messages):
    return system_text(messages).startswith(QTYPE_PREFIX)


def respond_qtype(body, messages, marks):
    for m in marks:
        if m.startswith("type=") and m[5:] in QTYPE_LABELS:
            return m[5:]
    if "code" in marks:
        return "coding"
    if "math" in marks:
        return "reasoning_math"
    return "general"


def detect_json_mode(body, messages):
    rf = body.get("response_format")
    return isinstance(rf, dict) and rf.get("type") in ("json_schema", "json_object")


def respond_json_mode(body, messages, marks):
    rf = body.get("response_format") or {}
    schema = (rf.get("json_schema") or {}).get("schema") or {"type": "object", "properties": {}}
    return json.dumps(from_schema(schema))


def detect_title(body, messages):
    return system_text(messages).startswith(TITLE_PREFIX)


def respond_title(body, messages, marks):
    """'Fake Title <first 3 words of the first user turn>'. [fake:title-error] -> HTTP 500
    is handled in chat(); [fake:title-slow] sleeps 20 s (past the job's timeout)."""
    text = last_user_text(messages)
    first = text.split("User: ", 1)[1] if "User: " in text else text
    first = first.split("\n", 1)[0]
    words = [w for w in re.split(r"[^A-Za-z0-9]+", strip_markers(first)) if w][:3]
    return "Fake Title " + " ".join(words or ["Chat"])


def detect_summary(body, messages):
    return system_text(messages).startswith(SUMMARY_PREFIX)


def respond_summary(body, messages, marks):
    """'Fake summary of N messages. First: <5 words>. Last: <5 words>.' from the transcript."""
    text = last_user_text(messages)
    lines = [l for l in text.split("\n") if re.match(r"^(User|Assistant|Summary of an earlier part): ", l)]

    def words(line):
        return " ".join(strip_markers(line.split(": ", 1)[1]).split()[:5]) if line else ""
    first = next((l for l in lines if l.startswith("User: ")), lines[0] if lines else "")
    return f"Fake summary of {len(lines)} messages. First: {words(first)}. Last: {words(lines[-1] if lines else '')}."


def detect_memory(body, messages):
    return system_text(messages).startswith(MEMORY_PREFIX)


MEMORY_SENTENCE = re.compile(r"^(my|i am|i'm|i prefer|i like|i love|i live|i work|i have|i use|call me)\b", re.IGNORECASE)


def respond_memory(body, messages, marks):
    """{"facts": [...]}: each sentence of the CURRENT user message that starts like a personal
    fact ("My ...", "I am ...", "I prefer ..."), at most 3. Anything else: no facts."""
    text = last_user_text(messages)
    if "User message:\n" in text:
        text = text.split("User message:\n", 1)[1]
    text = strip_markers(text)
    facts = []
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", text):
        sentence = sentence.strip()
        if sentence and MEMORY_SENTENCE.match(sentence):
            facts.append(sentence.rstrip(".!"))
    return json.dumps({"facts": facts[:3]})


# (name, detector, responder). First match wins. Add new non-stream callers here.
CLASSIFIERS = [
    ("title", detect_title, respond_title),
    ("summary", detect_summary, respond_summary),
    ("memory", detect_memory, respond_memory),
    ("freshness_classifier", detect_freshness, respond_freshness),
    ("qtype_classifier", detect_qtype, respond_qtype),
    ("json_mode", detect_json_mode, respond_json_mode),
]


def is_image_request(body, messages, marks):
    """Hook for image generation (ImageGenerationService::generateImageViaOpenRouter)."""
    model = str(body.get("model", "")).lower()
    return "riverflow" in model or "image" in model or "image" in marks


def reply_text(model, prompt):
    words = strip_markers(prompt).split()
    echo = " ".join(words[:8]) if words else "(empty prompt)"
    return f"Fake reply from fakeai ({model}). You said: {echo}. This is a local test response."


def long_tokens(n):
    base = ("lorem ipsum dolor sit amet consectetur adipiscing elit sed do eiusmod "
            "tempor incididunt ut labore et dolore magna aliqua").split()
    out = []
    for i in range(n):
        w = base[i % len(base)]
        out.append(w + ("\n\n" if (i + 1) % 80 == 0 else " "))
    return out


# ─── HTTP handler ────────────────────────────────────────────────────────────

class Handler(BaseHTTPRequestHandler):
    server_version = "fakeai/1.0"
    protocol_version = "HTTP/1.0"  # stream ends when the connection closes

    def log_message(self, fmt, *args):
        sys.stdout.write("%s %s\n" % (self.address_string(), fmt % args))

    # utilities
    def _json(self, status, obj, headers=None):
        data = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            return json.loads(raw.decode("utf-8") or "{}")
        except ValueError:
            return {}

    # routes
    def do_GET(self):
        if self.path.startswith("/__calls"):
            with _calls_lock:
                return self._json(200, list(_calls))
        if self.path.startswith("/__health"):
            return self._json(200, {"ok": True})
        return self._json(404, {"error": {"message": "not found", "code": 404}})

    def do_POST(self):
        path = self.path.split("?", 1)[0].rstrip("/")
        if path == "/__reset":
            with _calls_lock:
                _calls.clear()
            return self._json(200, {"ok": True})
        if path in ("/api/v1/chat/completions", "/v1/chat/completions", "/chat/completions"):
            return self.chat(path)
        if path == "/serper/search":
            return self.serper(path)
        if path in ("/api/v1/embeddings", "/v1/embeddings", "/embeddings"):
            return self.embeddings(path)
        return self._json(404, {"error": {"message": "not found", "code": 404}})

    # Embeddings: hashed bag of words, L2-normalised, so cosine similarity follows word
    # overlap. Deterministic across restarts (md5, not Python's salted hash()).
    def embeddings(self, path):
        body = self._body()
        inputs = body.get("input", [])
        if isinstance(inputs, str):
            inputs = [inputs]
        dims = 1536
        data = []
        for i, text in enumerate(inputs):
            vec = [0.0] * dims
            for word in re.findall(r"[^\W_]{2,}", str(text).lower()):
                h = int(hashlib.md5(word.encode("utf-8")).hexdigest(), 16)
                vec[h % dims] += 1.0 if (h >> 20) & 1 else -1.0
            norm = math.sqrt(sum(v * v for v in vec)) or 1.0
            if norm == 1.0 and not any(vec):
                vec[0] = 1.0
            data.append({"object": "embedding", "index": i, "embedding": [round(v / norm, 6) for v in vec]})
        tokens = sum(estimate_tokens(str(t)) for t in inputs)
        record({"path": path, "model": body.get("model"), "stream": False, "mode": "embeddings", "marker": None, "inputs": len(inputs), "status": 200})
        return self._json(200, {"object": "list", "data": data, "model": body.get("model"),
                                "usage": {"prompt_tokens": tokens, "total_tokens": tokens}})

    # Serper
    def serper(self, path):
        body = self._body()
        q = str(body.get("q", ""))
        num = int(body.get("num", 3) or 3)
        n = max(1, min(num, 3))
        slug = re.sub(r"[^a-z0-9]+", "-", q.lower()).strip("-")[:40] or "q"
        organic = [{
            "title": f"Fake result {i} for {q[:60]}",
            "link": f"https://example.com/{slug}/{i}",
            "snippet": f"Fake snippet {i} from the localtest Serper stub.",
            "date": time.strftime("%Y-%m-%d", time.gmtime()),
            "position": i,
        } for i in range(1, n + 1)]
        record({"path": path, "model": None, "stream": False, "mode": "serper", "marker": None, "query": q, "status": 200})
        return self._json(200, {"searchParameters": {"q": q, "num": num}, "organic": organic})

    # Chat completions
    def chat(self, path):
        body = self._body()
        _req.provider = body.get("provider") if isinstance(body.get("provider"), dict) else None
        messages = body.get("messages") or []
        model = str(body.get("model") or "fake/model")
        stream = bool(body.get("stream"))
        prompt = last_user_text(messages)
        marks = markers_in(current_prompt(prompt))
        marker = marks[0] if marks else None

        # Classifiers / JSON mode / image: non-stream helpers, never error-injected
        # (except [fake:classifier-error] for the two classifiers).
        if not stream:
            for name, detect, respond in CLASSIFIERS:
                if detect(body, messages):
                    if name == "title":
                        tmarks = markers_in(prompt)
                        if "title-error" in tmarks:
                            record({"path": path, "model": model, "stream": False, "mode": name, "marker": "title-error", "status": 500})
                            return self._json(500, {"error": {"message": "fake title error", "code": 500}})
                        if "title-slow" in tmarks:
                            time.sleep(20)
                    if name in ("summary", "memory") and f"{name}-error" in markers_in(last_user_text(messages)):
                        record({"path": path, "model": model, "stream": False, "mode": name, "marker": f"{name}-error", "status": 500})
                        return self._json(500, {"error": {"message": f"fake {name} error", "code": 500}})
                    if name.endswith("_classifier") and "classifier-error" in marks:
                        record({"path": path, "model": model, "stream": False, "mode": name, "marker": marker, "status": 500})
                        return self._json(500, {"error": {"message": "fake classifier error", "code": 500}})
                    content = respond(body, messages, marks)
                    record({"path": path, "model": model, "stream": False, "mode": name, "marker": marker, "status": 200, "reply": content[:200]})
                    return self._json(200, self._completion(model, content, prompt_tokens(messages), estimate_tokens(content)))
            if is_image_request(body, messages, marks):
                record({"path": path, "model": model, "stream": False, "mode": "image", "marker": marker, "status": 200})
                return self._json(200, self._completion(model, png_data_url(), prompt_tokens(messages), 1))

        # Error injection for the main completion.
        err = self._error_for(marks)
        if err:
            status, payload, headers = err
            record({"path": path, "model": model, "stream": stream, "mode": "chat", "marker": marker, "status": status})
            return self._json(status, payload, headers)

        if "long" in marks:
            tokens, delay = long_tokens(LONG_TOKENS), LONG_SECONDS / max(1, LONG_TOKENS)
        elif "slow" in marks:
            tokens, delay = [f"tick{i + 1} " for i in range(SLOW_TOKENS)], SLOW_INTERVAL
        else:
            tokens, delay = [w + " " for w in reply_text(model, prompt).split(" ")], 0.02
        tokens[-1] = tokens[-1].rstrip(" ")

        # `system` lets tests check what reached the provider (e.g. custom instructions, F035).
        record({"path": path, "model": model, "stream": stream, "mode": "chat", "marker": marker, "status": 200,
                "system": system_text(messages)[:4000]})

        if not stream:
            content = "".join(tokens)
            return self._json(200, self._completion(model, content, prompt_tokens(messages), len(tokens)))

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        cid = "gen-fake-" + uuid.uuid4().hex[:16]
        created = int(time.time())

        def send(obj):
            self.wfile.write(("data: " + json.dumps(obj) + "\n\n").encode("utf-8"))
            self.wfile.flush()

        def delta_chunk(delta):
            return {"id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
                    "choices": [{"index": 0, "delta": delta, "finish_reason": None}]}

        try:
            # OpenRouter sends keep-alive comments; the backend must ignore them.
            self.wfile.write(b": OPENROUTER PROCESSING\n\n")
            send(delta_chunk({"role": "assistant", "content": ""}))
            reasoning_count = 0
            if "think" in marks:
                for piece in ["Thinking about ", "the request ", "step by step. "]:
                    send(delta_chunk({"reasoning": piece}))
                    reasoning_count += 1
                    time.sleep(0.05)
            for tok in tokens:
                send(delta_chunk({"content": tok}))
                if delay:
                    time.sleep(delay)
            send({"id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
                  "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
            send({"id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
                  "choices": [],
                  "usage": {"prompt_tokens": prompt_tokens(messages),
                            "completion_tokens": len(tokens) + reasoning_count,
                            "total_tokens": prompt_tokens(messages) + len(tokens) + reasoning_count,
                            "completion_tokens_details": {"reasoning_tokens": reasoning_count},
                            "prompt_tokens_details": {"cached_tokens": 0}}})
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            record({"path": path, "model": model, "stream": True, "mode": "chat", "marker": marker, "status": "client_disconnected"})

    @staticmethod
    def _completion(model, content, p_tokens, c_tokens):
        return {
            "id": "gen-fake-" + uuid.uuid4().hex[:16],
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": p_tokens, "completion_tokens": c_tokens, "total_tokens": p_tokens + c_tokens},
        }

    @staticmethod
    def _error_for(marks):
        if "error" in marks:
            return 500, {"error": {"message": "Fake upstream error (fakeai [fake:error])", "code": 500}}, None
        if "429" in marks:
            return 429, {"error": {"message": "Rate limit exceeded: fake (fakeai [fake:429])", "code": 429,
                                   "metadata": {"headers": {"X-RateLimit-Limit": "20", "X-RateLimit-Remaining": "0"}}}}, {"Retry-After": "30"}
        if "spend-limit" in marks:
            return 402, {"error": {
                "message": "This request requires more credits, or fewer max_tokens. You requested up to 4096 tokens, "
                           "but can only afford 0. To increase, visit https://openrouter.ai/settings/credits and add more credits",
                "code": 402,
                "metadata": {"provider_name": None}}}, None
        return None


def main():
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    print(f"fakeai listening on :{PORT}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
