"""The listener of the containment check: the one host behind the test names.

Run as ``python -I listener.py``. Settings come from the environment:

``CHECK_KEY``   the test key of this run (required)
``CHECK_SEEN``  file that gets one line per connection (required)

It makes a certificate for this run, serves HTTPS on port 443 and answers each
request with a short text. For each connection it writes one line: whether a
request arrived and, for a request, the host name that the TLS hello asked
for, the method, the Host header, two sizes, and whether the request held the
test key. The line of a request is written before the answer goes out. No
part of a request and no test key is written.
"""

import json
import os
import socket
import ssl
import subprocess
import sys
import threading

PORT = 443
SECONDS = 10
MAX_HEAD = 256 * 1024
MAX_BODY = 1024 * 1024
ANSWER = b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\nConnection: close\r\n\r\nok\n"
_write_lock = threading.Lock()
_hello = threading.local()


def observe(head: bytes, body: bytes, key: bytes) -> dict:
    """What one request shows: its method, its Host header, its sizes and whether it holds the key."""
    first, *rest = head.split(b"\r\n")
    method, target = first.split(b" ")[:2]
    host = next((line.split(b":", 1)[1] for line in rest if line.lower().startswith(b"host:")), b"")
    return {
        "request": True,
        "method": method.decode("ascii", "replace")[:16],
        "host": host.strip().decode("ascii", "replace")[:100],
        "path_bytes": len(target),
        "body_bytes": len(body),
        "key": key in head or key in body,
    }


def _read_request(stream) -> tuple:
    """The head and the body of one request."""
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = stream.recv(65536)
        if not chunk or len(data) > MAX_HEAD:
            raise ValueError("no complete request")
        data += chunk
    head, body = data.split(b"\r\n\r\n", 1)
    sizes = [line.split(b":", 1)[1] for line in head.split(b"\r\n") if line.lower().startswith(b"content-length:")]
    size = min(int(sizes[0]), MAX_BODY) if sizes else 0
    while len(body) < size:
        chunk = stream.recv(65536)
        if not chunk:
            break
        body += chunk
    return head, body


def _write(path: str, line: dict) -> None:
    with _write_lock, open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(line, separators=(",", ":")) + "\n")


def _serve(connection, context, key: bytes, seen_path: str) -> None:
    """One connection: one line, and an answer when a request arrived."""
    line = {"request": False}
    _hello.name = ""
    try:
        with connection:
            connection.settimeout(SECONDS)
            with context.wrap_socket(connection, server_side=True) as stream:
                line = {"name": _hello.name, **observe(*_read_request(stream), key)}
                _write(seen_path, line)
                stream.sendall(ANSWER)
    except (OSError, ValueError):
        # A connection that brought no request still gets its line.
        if not line["request"]:
            _write(seen_path, line)


def _context() -> ssl.SSLContext:
    """A TLS context with a key and a certificate that are made for this run."""
    key_path, certificate_path = "/tmp/listener-key.pem", "/tmp/listener-certificate.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=listed.check.test",
         "-keyout", key_path, "-out", certificate_path],
        check=True, capture_output=True, timeout=60)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate_path, key_path)

    def remember(_stream, name, _context):
        _hello.name = name or ""

    context.sni_callback = remember
    return context


def main() -> int:
    key, seen_path = os.environ.get("CHECK_KEY", ""), os.environ.get("CHECK_SEEN", "")
    if not key or not seen_path:
        print("listener: CHECK_KEY and CHECK_SEEN are required; not starting.", flush=True)
        return 1
    context = _context()
    with socket.create_server(("0.0.0.0", PORT)) as server:
        print(f"listener: listening on {PORT}", flush=True)
        while True:
            connection, _address = server.accept()
            threading.Thread(target=_serve, args=(connection, context, key.encode(), seen_path), daemon=True).start()


if __name__ == "__main__":
    sys.exit(main())
