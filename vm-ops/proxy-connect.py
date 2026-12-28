#!/usr/bin/env python3
"""HTTP CONNECT tunnel for ssh ProxyCommand, using HTTPS_PROXY from env.

Improvements:
  - Full bidirectional non-blocking I/O (stdin, stdout, socket) preventing deadlocks
  - Fixed in-flight buffer slice for TLS sock.send() retries (avoids OpenSSL bad write retry)
  - Total deadline enforcement for CONNECT handshake + SO_KEEPALIVE
  - DI-friendly main() for safe unit testing without mutating global sys/socket
"""

from __future__ import annotations

import base64
import os
import re
import select
import socket
import ssl
import sys
import time
from typing import Callable
from urllib.parse import unquote, urlparse

MAX_BUFFER_BYTES = 262144
CHUNK_SIZE = 65536


def _set_nonblocking(fd: int) -> None:
    try:
        os.set_blocking(fd, False)
    except OSError:
        pass


def _half_close_write(sock: socket.socket, to_stdout: bytearray) -> None:
    """Half-close write side: send TLS close_notify for SSLSocket (preserving trailing recv), else TCP FIN."""
    if isinstance(sock, ssl.SSLSocket):
        sslobj = getattr(sock, "_sslobj", None)
        if sslobj is not None:
            while True:
                if sock.pending() <= 0:
                    r, _, _ = select.select([sock], [], [], 0.05)
                    if not r:
                        break
                try:
                    chunk = sock.recv(CHUNK_SIZE)
                except (BlockingIOError, ssl.SSLWantReadError, ssl.SSLWantWriteError):
                    break
                except (OSError, ssl.SSLError):
                    return
                if not chunk:
                    return
                to_stdout.extend(chunk)
            for _ in range(8):
                try:
                    sslobj.shutdown()
                    return
                except ssl.SSLWantReadError:
                    try:
                        chunk = sock.recv(CHUNK_SIZE)
                        if chunk:
                            to_stdout.extend(chunk)
                    except (BlockingIOError, ssl.SSLWantReadError, ssl.SSLWantWriteError, OSError, ssl.SSLError):
                        pass
                    return
                except (ssl.SSLWantWriteError, BlockingIOError):
                    _, w, _ = select.select([], [sock], [], 5)
                    if not w:
                        return
                except (OSError, ssl.SSLError):
                    return
            return
    try:
        socket.socket.shutdown(sock, socket.SHUT_WR)
    except OSError:
        pass


def _relay(sock: socket.socket, stdin_fd: int, stdout_fd: int, initial_out: bytes = b"") -> None:
    is_ssl = isinstance(sock, ssl.SSLSocket)
    sock.setblocking(False)
    _set_nonblocking(stdin_fd)
    _set_nonblocking(stdout_fd)

    to_sock = bytearray()
    to_stdout = bytearray(initial_out)
    in_flight: bytes | None = None  # Fixed buffer for OpenSSL SSL_write retry safety
    stdin_eof = False
    sock_eof = False
    shutdown_sent = False
    want_read_for_write = False
    want_write_for_read = False

    try:
        while True:
            if sock_eof and not to_stdout:
                break

            if (
                is_ssl
                and not sock_eof
                and not want_write_for_read
                and not want_read_for_write
                and len(to_stdout) < MAX_BUFFER_BYTES
                and sock.pending() > 0
            ):
                try:
                    pending_data = sock.recv(CHUNK_SIZE)
                except ssl.SSLWantWriteError:
                    want_write_for_read = True
                    pending_data = None
                except (BlockingIOError, ssl.SSLWantReadError):
                    pending_data = None
                if pending_data == b"":
                    sock_eof = True
                elif pending_data:
                    to_stdout.extend(pending_data)
                    continue

            rlist: list[int | socket.socket] = []
            wlist: list[int | socket.socket] = []

            if not sock_eof and (len(to_stdout) < MAX_BUFFER_BYTES or want_read_for_write):
                rlist.append(sock)
            if not stdin_eof and len(to_sock) < MAX_BUFFER_BYTES:
                rlist.append(stdin_fd)

            has_sock_out = bool(in_flight or to_sock)
            if (has_sock_out and not want_read_for_write) or want_write_for_read:
                wlist.append(sock)
            if to_stdout:
                wlist.append(stdout_fd)

            if not rlist and not wlist:
                break

            r, w, _ = select.select(rlist, wlist, [], 60)
            if not r and not w:
                continue

            if stdout_fd in w and to_stdout:
                try:
                    written = os.write(stdout_fd, to_stdout[:CHUNK_SIZE])
                    if written <= 0:
                        break
                    del to_stdout[:written]
                except BlockingIOError:
                    pass

            if stdin_fd in r:
                try:
                    data = os.read(stdin_fd, CHUNK_SIZE)
                except BlockingIOError:
                    data = None
                if data == b"":
                    stdin_eof = True
                    if not in_flight and not to_sock and not shutdown_sent:
                        _half_close_write(sock, to_stdout)
                        shutdown_sent = True
                elif data:
                    to_sock.extend(data)

            if has_sock_out and not want_write_for_read and (sock in w or (want_read_for_write and sock in r)):
                want_read_for_write = False
                if in_flight is None:
                    in_flight = bytes(to_sock[:CHUNK_SIZE])
                    del to_sock[: len(in_flight)]
                try:
                    sent = sock.send(in_flight)
                    if sent >= len(in_flight):
                        in_flight = None
                    elif sent > 0:
                        in_flight = in_flight[sent:]
                    if stdin_eof and not in_flight and not to_sock and not shutdown_sent:
                        _half_close_write(sock, to_stdout)
                        shutdown_sent = True
                except ssl.SSLWantReadError:
                    want_read_for_write = True
                except (BlockingIOError, ssl.SSLWantWriteError):
                    pass

            if not sock_eof and not want_read_for_write and (sock in r or (want_write_for_read and sock in w)):
                want_write_for_read = False
                try:
                    data = sock.recv(CHUNK_SIZE)
                except ssl.SSLWantWriteError:
                    want_write_for_read = True
                    data = None
                except (BlockingIOError, ssl.SSLWantReadError):
                    data = None
                if data == b"":
                    sock_eof = True
                elif data:
                    to_stdout.extend(data)
    except (OSError, ssl.SSLError):
        pass
    finally:
        try:
            sock.close()
        except OSError:
            pass


def _build_ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    for env_key in ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "NODE_EXTRA_CA_CERTS"):
        cand = (os.environ.get(env_key) or "").strip()
        if cand and os.path.isfile(cand):
            try:
                ctx.load_verify_locations(cafile=cand)
            except (OSError, ssl.SSLError):
                pass
    return ctx


def main(
    argv: list[str] | None = None,
    *,
    connect_fn: Callable = socket.create_connection,
    stdin_fd: int | None = None,
    stdout_fd: int | None = None,
) -> None:
    args = sys.argv if argv is None else argv
    if len(args) != 3:
        sys.exit("Usage: proxy-connect.py <host> <port>")
    host = args[1]
    try:
        port = int(args[2])
    except ValueError:
        sys.exit("invalid target host/port")
    if not host or re.search(r"[\r\n\s]", host) or not (1 <= port <= 65535):
        sys.exit("invalid target host/port")
    try:
        host.encode("ascii")
    except UnicodeEncodeError:
        sys.exit("invalid target host/port")

    raw_proxy = (os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or "").strip()
    if not raw_proxy:
        sys.exit("HTTPS_PROXY not set")
    if "://" not in raw_proxy:
        raw_proxy = f"http://{raw_proxy}"
    proxy = urlparse(raw_proxy)
    scheme = (proxy.scheme or "").lower()
    if scheme not in ("http", "https") or not proxy.hostname:
        sys.exit("HTTPS_PROXY invalid")
    try:
        proxy_port = proxy.port or (443 if scheme == "https" else 3128)
    except ValueError:
        sys.exit("HTTPS_PROXY invalid")

    deadline = time.monotonic() + 25.0
    sock = connect_fn((proxy.hostname, proxy_port), timeout=25)
    try:
        if scheme == "https":
            ctx = _build_ssl_context()
            sock = ctx.wrap_socket(sock, server_hostname=proxy.hostname)
        target = (
            f"[{host}]:{port}"
            if (":" in host and not (host.startswith("[") and host.endswith("]")))
            else f"{host}:{port}"
        )
        req = f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n"
        if proxy.username is not None or proxy.password is not None:
            user = unquote(proxy.username or "")
            pw = unquote(proxy.password or "")
            cred = base64.b64encode(f"{user}:{pw}".encode("utf-8")).decode("ascii")
            req += f"Proxy-Authorization: Basic {cred}\r\n"
        req += "\r\n"
        sock.sendall(req.encode("ascii"))

        buf = b""
        while b"\r\n\r\n" not in buf:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                sys.exit("proxy CONNECT handshake timed out")
            sock.settimeout(remaining)
            if len(buf) > 16384:
                sys.exit("proxy CONNECT response header too large")
            chunk = sock.recv(4096)
            if not chunk:
                sys.exit("proxy closed during CONNECT")
            buf += chunk

        header, rest = buf.split(b"\r\n\r\n", 1)
        status = header.split(b"\r\n", 1)[0].decode("latin1", errors="replace")
        if not re.match(r"^HTTP/\d\.\d\s+200(?:\s|$)", status):
            sys.exit(f"CONNECT failed: {status}")

        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        except OSError:
            pass
    except BaseException:
        try:
            sock.close()
        except OSError:
            pass
        raise

    in_fd = sys.stdin.buffer.fileno() if stdin_fd is None else stdin_fd
    out_fd = sys.stdout.buffer.fileno() if stdout_fd is None else stdout_fd
    _relay(sock, in_fd, out_fd, initial_out=rest)


if __name__ == "__main__":
    main()
