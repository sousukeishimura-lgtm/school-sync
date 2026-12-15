#!/usr/bin/env python3
"""HTTP CONNECT tunnel for ssh ProxyCommand, using HTTPS_PROXY from env.
Usage: proxy-connect.py <host> <port>  (relays stdin/stdout to the tunnel)"""
import base64
import os
import re
import select
import socket
import sys
from urllib.parse import unquote, urlparse


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short write returned 0")
        view = view[written:]


def main() -> None:
    if len(sys.argv) != 3:
        sys.exit("Usage: proxy-connect.py <host> <port>")
    host, port = sys.argv[1], int(sys.argv[2])
    if not host or re.search(r"[\r\n\s]", host) or not (1 <= port <= 65535):
        sys.exit("invalid target host/port")

    raw_proxy = (os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or "").strip()
    if not raw_proxy:
        sys.exit("HTTPS_PROXY not set")
    if "://" not in raw_proxy:
        raw_proxy = f"http://{raw_proxy}"
    proxy = urlparse(raw_proxy)
    if not proxy.hostname:
        sys.exit("HTTPS_PROXY invalid")

    sock = socket.create_connection((proxy.hostname, proxy.port or 3128), timeout=25)
    target = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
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
    if rest:
        _write_all(1, rest)

    sock.setblocking(False)
    stdin_fd = sys.stdin.buffer.fileno()
    to_sock = bytearray()
    stdin_eof = False
    try:
        while True:
            rlist = [sock]
            if not stdin_eof and len(to_sock) < 262144:
                rlist.append(stdin_fd)
            wlist = [sock] if to_sock else []
            r, w, _ = select.select(rlist, wlist, [], 60)
            if not r and not w:
                continue
            if stdin_fd in r:
                data = os.read(stdin_fd, 65536)
                if not data:
                    stdin_eof = True
                    if not to_sock:
                        try:
                            sock.shutdown(socket.SHUT_WR)
                        except OSError:
                            pass
                else:
                    to_sock.extend(data)
            if sock in w and to_sock:
                try:
                    sent = sock.send(to_sock)
                    del to_sock[:sent]
                    if stdin_eof and not to_sock:
                        try:
                            sock.shutdown(socket.SHUT_WR)
                        except OSError:
                            pass
                except BlockingIOError:
                    pass
            if sock in r:
                try:
                    data = sock.recv(65536)
                except BlockingIOError:
                    data = None
                if data == b"":
                    break
                if data:
                    _write_all(1, data)
    except (BrokenPipeError, ConnectionResetError):
        pass
    finally:
        try:
            sock.close()
        except OSError:
            pass


if __name__ == "__main__":
    main()
