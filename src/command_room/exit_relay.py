"""The relay inside the private space of a command that has an approved exit.

The room runs it as ``python -I exit_relay.py SOCKET -- argv…``. That space has
no network. ``SOCKET`` is the gate that the room made for this one command.
The relay listens on the loopback address there, hands each connection to the
gate, and starts the command with the proxy settings that point to itself.
Its exit code is the command's. The relay decides nothing: the proxy accepts
or refuses each connection, and each answer that is not a tunnel is copied to
the error output of the command.
"""

import os
import socket
import subprocess
import sys
import threading

# An answer of the exit that is not a tunnel: a status number, then this text.
NO_TUNNEL = b" exit proxy: "
UNREACHABLE = b"HTTP/1.1 502 exit proxy: the proxy did not answer\r\nContent-Length: 0\r\n\r\n"


def _report(status: bytes) -> None:
    sys.stderr.write(status.split(b" ", 2)[2].decode("ascii", "replace") + "\n")
    sys.stderr.flush()


def _copy(source, target, first=None) -> None:
    """Copy until ``source`` ends, then end the write side of ``target``."""
    try:
        while True:
            data = source.recv(65536)
            if not data:
                break
            if first is not None:
                first(data)
                first = None
            target.sendall(data)
        target.shutdown(socket.SHUT_WR)
    except OSError:
        pass


def _refusal(data: bytes) -> None:
    status = data.split(b"\r\n", 1)[0]
    if status.startswith(b"HTTP/1.1 ") and status[12:].startswith(NO_TUNNEL):
        _report(status)


def _serve(client, socket_path: str) -> None:
    with client, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as proxy:
        try:
            proxy.connect(socket_path)
        except OSError:
            _report(UNREACHABLE.split(b"\r\n", 1)[0])
            try:
                client.sendall(UNREACHABLE)
            except OSError:
                pass
            return
        outward = threading.Thread(target=_copy, args=(client, proxy), daemon=True)
        outward.start()
        _copy(proxy, client, _refusal)
        outward.join()


def _accept(listener, socket_path: str) -> None:
    while True:
        client, _address = listener.accept()
        threading.Thread(target=_serve, args=(client, socket_path), daemon=True).start()


def main(argv) -> int:
    if len(argv) < 3 or argv[1] != "--":
        sys.stderr.write("exit relay: usage: exit_relay.py SOCKET -- command…\n")
        return 125
    socket_path, command = argv[0], argv[2:]
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(64)
    threading.Thread(target=_accept, args=(listener, socket_path), daemon=True).start()
    address = f"http://127.0.0.1:{listener.getsockname()[1]}"
    try:
        code = subprocess.run(command, env={**os.environ, "HTTPS_PROXY": address, "https_proxy": address},
                              check=False).returncode
    except OSError as error:
        sys.stderr.write(f"exit relay: the command did not start ({error})\n")
        return 127
    return code if code >= 0 else 128 - code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
