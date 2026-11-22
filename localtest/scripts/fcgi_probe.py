#!/usr/bin/env python3
"""
Minimal FastCGI client (stdlib only). Sends one request straight to PHP-FPM
(app:9000) for SCRIPT_FILENAME, prints the response body. Used by up.ps1 to prove
FPM workers see APP_ENV=localtest:

  docker run --rm --network potatoai_localtest_internal -v <localtest>/scripts:/p:ro \
      python:3.12-alpine python /p/fcgi_probe.py app 9000 /localtest/scripts/fpm-env.php
"""
import socket
import struct
import sys

host, port, script = sys.argv[1], int(sys.argv[2]), sys.argv[3]
REQ_ID = 1


def record(rtype, content):
    return struct.pack("!BBHHBx", 1, rtype, REQ_ID, len(content), 0) + content


def nv(name, value):
    n, v = name.encode(), value.encode()
    enc = lambda length: bytes([length]) if length < 128 else struct.pack("!I", length | 0x80000000)
    return enc(len(n)) + enc(len(v)) + n + v


params = {
    "SCRIPT_FILENAME": script, "SCRIPT_NAME": script, "REQUEST_METHOD": "GET",
    "SERVER_PROTOCOL": "HTTP/1.1", "QUERY_STRING": "", "REQUEST_URI": "/fpm-env",
    "SERVER_NAME": "localtest", "SERVER_PORT": "80", "REMOTE_ADDR": "127.0.0.1",
    "GATEWAY_INTERFACE": "CGI/1.1",
}
body = b"".join(nv(k, v) for k, v in params.items())
packet = (record(1, struct.pack("!HB5x", 1, 0))   # BEGIN_REQUEST, role RESPONDER
          + record(4, body) + record(4, b"")      # PARAMS
          + record(5, b""))                       # STDIN (empty)

s = socket.create_connection((host, port), timeout=20)
s.sendall(packet)
data = b""
while True:
    chunk = s.recv(65536)
    if not chunk:
        break
    data += chunk
s.close()

out, i = b"", 0
while i + 8 <= len(data):
    _, rtype, _, clen, plen = struct.unpack("!BBHHB", data[i:i + 7])
    content = data[i + 8:i + 8 + clen]
    if rtype == 6:  # STDOUT
        out += content
    elif rtype == 7:  # STDERR
        sys.stderr.write(content.decode(errors="replace"))
    i += 8 + clen + plen

text = out.decode(errors="replace")
print(text.split("\r\n\r\n", 1)[1] if "\r\n\r\n" in text else text)
