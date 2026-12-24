"""Local HTTP proxy that resolves hostnames via DNS-over-HTTPS.

This host's ISP transparently hijacks DNS for several blocked book sites
(oceanofpdf.com, downmagaz.net, ...) and returns a court block page IP.
Plain DNS to 1.1.1.1 / 9.9.9.9 is hijacked too, but DoH (HTTPS to
dns.google) works.

The proxy listens on 127.0.0.1 and speaks the tiny subset of HTTP needed
by requests and by FlareSolverr's Chrome: CONNECT tunnels and absolute-URI
requests. Hostnames are resolved through DoH (with an OS resolver fallback),
never through the hijacked system DNS.
"""

import ipaddress
import json
import logging
import select
import socket
import threading
import time
import urllib.parse
import urllib.request

import config

logger = logging.getLogger(__name__)

CACHE_TTL = 1800
_DOH_TIMEOUT = 5

_cache = {}
_cache_lock = threading.Lock()
_server = None
_server_lock = threading.Lock()


def _is_ip(host):
    try:
        ipaddress.ip_address(str(host or "").strip("[]"))
        return True
    except ValueError:
        return False


def _doh_lookup(host, resolver_url=None, timeout=_DOH_TIMEOUT):
    resolver = str(resolver_url or getattr(config, "DOH_RESOLVER_URL", "") or "").strip()
    if not resolver:
        return None
    separator = "&" if "?" in resolver else "?"
    url = f"{resolver}{separator}name={urllib.parse.quote(host)}&type=A"
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/dns-json",
            "User-Agent": getattr(config, "USER_AGENT", "ArchiviaBot/2.0"),
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8", "replace"))
    except Exception as exc:
        logger.debug(f"[doh] lookup failed for {host}: {exc}")
        return None
    if not isinstance(payload, dict):
        return None
    for answer in payload.get("Answer") or []:
        if not isinstance(answer, dict):
            continue
        if answer.get("type") == 1 and answer.get("data"):
            candidate = str(answer["data"]).strip()
            if _is_ip(candidate):
                return candidate
    return None


def _system_lookup(host):
    try:
        infos = socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM)
    except Exception:
        return None
    for info in infos:
        try:
            return info[4][0]
        except Exception:
            continue
    return None


def resolve_host(host, use_cache=True, resolver_url=None):
    """Resolve `host` to an IPv4 address, preferring DoH over system DNS."""
    clean = str(host or "").strip().strip("[]").lower().rstrip(".")
    if not clean:
        return None
    if clean == "localhost":
        return "127.0.0.1"
    if _is_ip(clean):
        return clean
    now = time.time()
    if use_cache:
        with _cache_lock:
            entry = _cache.get(clean)
            if entry and entry[1] > now:
                return entry[0]
    resolved = _doh_lookup(clean, resolver_url=resolver_url)
    if not resolved:
        resolved = _system_lookup(clean)
    if resolved:
        with _cache_lock:
            _cache[clean] = (resolved, now + CACHE_TTL)
    return resolved


def clear_cache():
    with _cache_lock:
        _cache.clear()


def _relay(left, right, initial=b""):
    if initial:
        right.sendall(initial)
    sockets = [left, right]
    while True:
        readable, _, errored = select.select(sockets, [], sockets, 30)
        if errored or not readable:
            return
        for sock in readable:
            try:
                data = sock.recv(65536)
            except Exception:
                return
            if not data:
                return
            other = right if sock is left else left
            try:
                other.sendall(data)
            except Exception:
                return


class _ProxyServer:
    def __init__(self):
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(64)
        self.port = self._sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(
            target=self._accept_loop, name="doh-proxy", daemon=True
        )
        self._thread.start()

    def _accept_loop(self):
        while True:
            try:
                conn, _addr = self._sock.accept()
            except OSError:
                return
            threading.Thread(
                target=self._handle_connection, args=(conn,), daemon=True
            ).start()

    def _handle_connection(self, conn):
        upstream = None
        try:
            conn.settimeout(30)
            raw = b""
            while b"\r\n\r\n" not in raw and len(raw) < 65536:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                raw += chunk
            head, _, rest = raw.partition(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            if not lines or not lines[0]:
                return
            parts = lines[0].split()
            if len(parts) < 2:
                return
            method = parts[0].upper()
            target = parts[1]
            headers = lines[1:]
            if method == "CONNECT":
                host, _, port_text = target.rpartition(":")
                if not host:
                    host, port_text = target, "443"
                try:
                    port = int(port_text)
                except ValueError:
                    port = 443
                ip = resolve_host(host)
                if not ip:
                    raise RuntimeError(f"Could not resolve {host}")
                upstream = socket.create_connection((ip, port), timeout=30)
                conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                _relay(conn, upstream, rest)
                return
            parsed = urllib.parse.urlsplit(target)
            host = parsed.hostname
            if not host:
                raise RuntimeError("Proxy request has no host")
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
            ip = resolve_host(host)
            if not ip:
                raise RuntimeError(f"Could not resolve {host}")
            upstream = socket.create_connection((ip, port), timeout=30)
            path = parsed.path or "/"
            if parsed.query:
                path += "?" + parsed.query
            kept = [
                line for line in headers
                if not line.lower().startswith(("proxy-connection", "proxy-authorization"))
            ]
            request = f"{method} {path} HTTP/1.1\r\n" + "\r\n".join(kept) + "\r\n\r\n"
            upstream.sendall(request.encode("latin-1") + rest)
            _relay(conn, upstream)
        except Exception as exc:
            logger.debug(f"[doh-proxy] connection failed: {exc}")
            try:
                conn.sendall(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
            except Exception:
                pass
        finally:
            try:
                conn.close()
            except Exception:
                pass
            if upstream is not None:
                try:
                    upstream.close()
                except Exception:
                    pass

    def close(self):
        try:
            self._sock.close()
        except Exception:
            pass


def ensure_proxy():
    """Return the local proxy URL, starting the server on first use."""
    global _server
    if not getattr(config, "DOH_ENABLED", True):
        return None
    with _server_lock:
        if _server is None:
            try:
                _server = _ProxyServer()
                logger.info(f"[doh-proxy] listening on {_server.url}")
            except Exception as exc:
                logger.warning(f"[doh-proxy] could not start: {exc}")
                return None
        return _server.url


def proxy_url():
    try:
        return ensure_proxy()
    except Exception:
        return None


def proxies():
    url = proxy_url()
    if not url:
        return {}
    return {"http": url, "https": url}


def close():
    global _server
    with _server_lock:
        if _server is not None:
            _server.close()
            _server = None
