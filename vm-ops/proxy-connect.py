#!/usr/bin/env python3
"""HTTP CONNECT tunnel for ssh ProxyCommand, using HTTPS_PROXY from env.
Usage: proxy-connect.py <host> <port>  (relays stdin/stdout to the tunnel)"""
import base64
import os
import re
import select
import socket
import ssl
import sys
from urllib.parse import unquote, urlparse


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        try:
            written = os.write(fd, view)
        except BlockingIOError:
            select.select([], [fd], [], 5)
            continue
        if written <= 0:
            raise OSError("short write returned 0")
        view = view[written:]


def _half_close_write(sock: socket.socket, stdout_fd: int | None = None) -> None:
    """Half-close write side: send TLS close_notify for SSLSocket (preserving trailing recv), else TCP FIN."""
    if isinstance(sock, ssl.SSLSocket):
        sslobj = getattr(sock, "_sslobj", None)
        if sslobj is not None:
            if stdout_fd is not None:
                while True:
                    if sock.pending() <= 0:
                        r, _, _ = select.select([sock], [], [], 0.05)
                        if not r:
                            break
                    try:
                        chunk = sock.recv(65536)
                    except (BlockingIOError, ssl.SSLWantReadError, ssl.SSLWantWriteError):
                        break
                    except (OSError, ssl.SSLError):
                        return
                    if not chunk:
                        return
                    _write_all(stdout_fd, chunk)
            for _ in range(8):
                try:
                    sslobj.shutdown()
                    return
                except ssl.SSLWantReadError:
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


def _relay(sock: socket.socket, stdin_fd: int, stdout_fd: int) -> None:
    is_ssl = isinstance(sock, ssl.SSLSocket)
    sock.setblocking(False)
    to_sock = bytearray()
    stdin_eof = False
    shutdown_sent = False
    want_read_for_write = False
    want_write_for_read = False
    try:
        while True:
            if is_ssl and not want_write_for_read and not want_read_for_write and sock.pending() > 0:
                try:
                    pending_data = sock.recv(65536)
                except ssl.SSLWantWriteError:
                    want_write_for_read = True
                    pending_data = None
                except (BlockingIOError, ssl.SSLWantReadError):
                    pending_data = None
                if pending_data == b"":
                    break
                if pending_data:
                    _write_all(stdout_fd, pending_data)
                    continue
            rlist = [sock]
            if not stdin_eof and len(to_sock) < 262144:
                rlist.append(stdin_fd)
            wlist = [sock] if ((to_sock and not want_read_for_write) or want_write_for_read) else []
            r, w, _ = select.select(rlist, wlist, [], 60)
            if not r and not w:
                continue
            if stdin_fd in r:
                try:
                    data = os.read(stdin_fd, 65536)
                except BlockingIOError:
                    data = None
                if data == b"":
                    stdin_eof = True
                    if not to_sock and not shutdown_sent:
                        _half_close_write(sock, stdout_fd)
                        shutdown_sent = True
                elif data:
                    to_sock.extend(data)
            if to_sock and not want_write_for_read and (sock in w or (want_read_for_write and sock in r)):
                want_read_for_write = False
                try:
                    sent = sock.send(to_sock)
                    if sent:
                        del to_sock[:sent]
                    if stdin_eof and not to_sock and not shutdown_sent:
                        _half_close_write(sock, stdout_fd)
                        shutdown_sent = True
                except ssl.SSLWantReadError:
                    want_read_for_write = True
                except (BlockingIOError, ssl.SSLWantWriteError):
                    pass
            if not want_read_for_write and (sock in r or (want_write_for_read and sock in w)):
                want_write_for_read = False
                try:
                    data = sock.recv(65536)
                except ssl.SSLWantWriteError:
                    want_write_for_read = True
                    data = None
                except (BlockingIOError, ssl.SSLWantReadError):
                    data = None
                if data == b"":
                    break
                if data:
                    _write_all(stdout_fd, data)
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


def main() -> None:
    if len(sys.argv) != 3:
        sys.exit("Usage: proxy-connect.py <host> <port>")
    host = sys.argv[1]
    try:
        port = int(sys.argv[2])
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

    sock = socket.create_connection((proxy.hostname, proxy_port), timeout=25)
    try:
        if scheme == "https":
            ctx = _build_ssl_context()
            sock = ctx.wrap_socket(sock, server_hostname=proxy.hostname)
        target = f"[{host}]:{port}" if (":" in host and not (host.startswith("[") and host.endswith("]"))) else f"{host}:{port}"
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
        stdout_fd = sys.stdout.buffer.fileno()
        if rest:
            _write_all(stdout_fd, rest)
    except BaseException:
        try:
            sock.close()
        except OSError:
            pass
        raise

    _relay(sock, sys.stdin.buffer.fileno(), stdout_fd)


if __name__ == "__main__":
    main()
