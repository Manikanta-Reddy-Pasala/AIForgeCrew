#!/usr/bin/env python3
"""Host side of `on-host`: runs shell commands on THIS machine for the box.

Started by `./run.sh --host-access` and stopped by `./run.sh --stop` or the
next start without the flag. Commands run as the user who started it. Listens
on 127.0.0.1 only and serves nobody without the token run.sh wrote (0600).

    host-bridge.py <token file> <log file> [port]

One connection = one command. In: a JSON line {token, cmd, cwd, approved}.
Out: frames of 1 byte kind + 4 bytes length + data; kind 1 = stdout,
2 = stderr, 0 = the exit code, last. When the box hangs up (Stop in the chat),
the command and its children are stopped.

Every command is appended to the log, one JSON object per line.
"""
from __future__ import annotations

import hmac
import json
import os
import selectors
import signal
import socket
import socketserver
import struct
import subprocess
import sys
import threading
import time

MAX_REQUEST = 1 << 20
MAX_LOG = 10 << 20
_ACTIVE: set = set()
_LOG_LOCK = threading.Lock()


def _log(path: str, row: dict) -> None:
    line = json.dumps({"time": time.strftime("%Y-%m-%d %H:%M:%S"), **row}) + "\n"
    with _LOG_LOCK:
        try:
            if os.path.exists(path) and os.path.getsize(path) > MAX_LOG:
                os.replace(path, path + ".1")
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(line)
        except OSError as exc:
            print("host-bridge: cannot write the log: %s" % exc, file=sys.stderr)


def _kill(proc) -> None:
    """Stop the command's whole group: TERM, then KILL what is left."""
    for sig, wait in ((signal.SIGTERM, 5), (signal.SIGKILL, 1)):
        try:
            os.killpg(proc.pid, sig)
        except OSError:
            return
        try:
            proc.wait(wait)
        except subprocess.TimeoutExpired:
            continue


def _frame(sock, kind: int, data: bytes) -> None:
    sock.sendall(struct.pack(">BI", kind, len(data)) + data)


def _pump(sock, proc) -> int:
    """Stream the output until the command is over; raises OSError when the
    box hangs up."""
    sel = selectors.DefaultSelector()
    sel.register(proc.stdout, selectors.EVENT_READ, 1)
    sel.register(proc.stderr, selectors.EVENT_READ, 2)
    sel.register(sock, selectors.EVENT_READ, 0)
    open_pipes = 2
    while open_pipes:
        events = sel.select(0.5)
        for key, _ in events:
            if key.data == 0:
                if not sock.recv(4096):
                    raise ConnectionResetError("the box hung up")
                continue
            data = os.read(key.fileobj.fileno(), 65536)
            if data:
                _frame(sock, key.data, data)
            else:
                sel.unregister(key.fileobj)
                open_pipes -= 1
        # A daemon the command left behind may hold its output open for good.
        if not events and proc.poll() is not None:
            break
    return proc.wait()


class Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        self.connection.settimeout(10)
        try:
            req = json.loads(self.rfile.readline(MAX_REQUEST))
            token, cmd = str(req.get("token") or ""), str(req.get("cmd") or "")
        except (OSError, ValueError, AttributeError):
            return
        if not hmac.compare_digest(token.encode(), self.server.token.encode()):
            _log(self.server.log, {"refused": "wrong token"})
            return
        self.connection.settimeout(None)
        self._run(cmd, str(req.get("cwd") or ""), bool(req.get("approved")))

    def _run(self, cmd: str, cwd: str, approved: bool) -> None:
        where = cwd if os.path.isdir(cwd) else os.path.expanduser("~")
        env = {k: v for k, v in os.environ.items() if not k.startswith("AIFORGE_")}
        start = time.monotonic()
        row = {"cmd": cmd, "cwd": where, "approved": approved}
        try:
            proc = subprocess.Popen(["bash", "-c", cmd], cwd=where, env=env,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, start_new_session=True)
        except (OSError, ValueError) as exc:
            _log(self.server.log, {**row, "error": str(exc)})
            _frame(self.connection, 2, ("on-host: %s\n" % exc).encode())
            _frame(self.connection, 0, b"125")
            return
        _ACTIVE.add(proc)
        try:
            code = _pump(self.connection, proc)
            code = 128 - code if code < 0 else code
            row["exit"] = code
            _frame(self.connection, 0, str(code).encode())
        except OSError:
            row.setdefault("exit", "stopped: the box hung up")
            _kill(proc)
        finally:
            _ACTIVE.discard(proc)
            proc.stdout.close()
            proc.stderr.close()
            _log(self.server.log, {**row, "seconds": round(time.monotonic() - start, 1)})


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    address_family = socket.AF_INET


def main() -> int:
    if len(sys.argv) < 3:
        print(__doc__, file=sys.stderr)
        return 2
    with open(sys.argv[1], encoding="utf-8") as fh:
        token = fh.read().strip()
    if len(token) < 32:
        print("host-bridge: no usable token in %s" % sys.argv[1], file=sys.stderr)
        return 2
    port = int(sys.argv[3]) if len(sys.argv) > 3 else 18797
    server = Server(("127.0.0.1", port), Handler)
    server.token, server.log = token, sys.argv[2]

    def stop(*_):
        for proc in list(_ACTIVE):
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except OSError:
                pass
        os._exit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    print("host-bridge: listening on 127.0.0.1:%d" % server.server_address[1], flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
