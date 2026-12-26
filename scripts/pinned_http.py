#!/usr/bin/env python3
"""Shared pinned, redirect-safe HTTP transport for Kuron scripts (stdlib only).

Provides URL validation, IDNA normalization, public-IP DNS verification and
pinning, TLS SNI/hostname verification against the requested host, proxy/env
insulation (direct ``http.client`` sockets), manual redirect loop with hop cap
and cycle detection, cross-origin sensitive header stripping, host allowlist
checking, deadline-aware reads, bounded wire/decoded byte caps, and honest
challenge classification.

Does NOT bypass or solve CAPTCHA, Cloudflare Turnstile, or anti-bot gates.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import errno
import http.client
import ipaddress
import socket
import ssl
import threading
import time
import urllib.parse
import zlib

REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})
ALLOWED_SCHEMES = frozenset({"http", "https"})
DEFAULT_USER_AGENT = (
    "kuron-http-validator/1.0 (+https://github.com/shirokun20/kuron-extensions)"
)
DEFAULT_ACCEPT = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
DEFAULT_MAX_WIRE_BYTES = 5 * 1024 * 1024
DEFAULT_MAX_DECODED_BYTES = 5 * 1024 * 1024
READ_CHUNK_BYTES = 16 * 1024
CHALLENGE_SNIPPET_BYTES = 8192

_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")

SENSITIVE_HEADERS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "cookie2",
        "x-api-key",
        "x-auth-token",
        "x-csrf-token",
        "x-xsrf-token",
    }
)

SAFE_REQUEST_HEADERS = frozenset(
    {
        "user-agent",
        "accept",
        "accept-language",
        "accept-encoding",
        "referer",
        "content-type",
        "range",
    }
)

CF_INTERSTITIAL_MARKERS = (
    "<title>just a moment...</title>",
    "<title>attention required! | cloudflare</title>",
    "cf-browser-verification",
    "cf_chl_opt",
)

CF_SPECIFIC_ERROR_MARKERS = (
    "just a moment...",
    "cf-browser-verification",
    "cf_chl_opt",
    "checking your browser before accessing",
    "attention required! | cloudflare",
    "/cdn-cgi/challenge-platform",
    "challenges.cloudflare.com/turnstile",
)

GENERIC_INTERSTITIAL_MARKERS = (
    "ddos-guard",
    "enable javascript and cookies to continue",
    "verify you are human",
    "making sure you're not a bot",
)

CF_ERROR_MARKERS = CF_SPECIFIC_ERROR_MARKERS + GENERIC_INTERSTITIAL_MARKERS


Resolver = Callable[[str, int], Sequence[str]]
Connector = Callable[
    [str, int, float, bool, str, ssl.SSLContext | None],
    http.client.HTTPConnection,
]
Clock = Callable[[], float]


@dataclass(frozen=True)
class Hop:
    """Single HTTP hop recorded during a request."""

    url: str
    status: int | None
    location: str | None = None
    note: str | None = None


@dataclass(frozen=True)
class RequestSpec:
    """Outbound HTTP request specification."""

    method: str
    url: str
    headers: Mapping[str, str] = field(default_factory=dict)
    body: bytes | None = None
    expected_origin: str | None = None
    allowed_hosts: tuple[str, ...] = ()


@dataclass(frozen=True)
class FetchPolicy:
    """Safety and budget limits for a single logical fetch."""

    deadline_seconds: float = 10.0
    max_hops: int = 10
    max_wire_bytes: int = DEFAULT_MAX_WIRE_BYTES
    max_decoded_bytes: int = DEFAULT_MAX_DECODED_BYTES
    truncate_body: bool = False
    read_body_on_redirect: bool = False
    read_body_on_cf_header: bool = False
    user_agent: str = DEFAULT_USER_AGENT


@dataclass
class FetchResult:
    """Outcome of a pinned HTTP fetch (including any followed redirects)."""

    status: int | None
    headers: dict[str, str]
    effective_url: str
    hops: list[Hop]
    body: bytes
    outcome: str
    marker: str | None = None
    detail: str = ""
    elapsed_ms: int = 0
    truncated: bool = False

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")


def normalize_host(hostname: str | None) -> str:
    """Lowercase and strip trailing dots from a hostname."""
    if not hostname:
        return ""
    return hostname.strip().lower().rstrip(".")


def to_ascii_host(hostname: str | None) -> str:
    """Normalize a hostname to ASCII using IDNA (preserving IP literals)."""
    norm = normalize_host(hostname)
    if not norm:
        return ""
    try:
        ipaddress.ip_address(norm)
        return norm
    except ValueError:
        return norm.encode("idna").decode("ascii").lower().rstrip(".")


def is_www_only_change(host_a: str, host_b: str) -> bool:
    """Return True when two hosts differ only by a leading ``www.`` prefix."""
    if not host_a or not host_b or host_a == host_b:
        return False
    strip_a = host_a[4:] if host_a.startswith("www.") else host_a
    strip_b = host_b[4:] if host_b.startswith("www.") else host_b
    return strip_a == strip_b


def effective_port(parsed: urllib.parse.SplitResult) -> int:
    """Return explicit port or scheme default (80 for http, 443 for https)."""
    if parsed.port is not None:
        return parsed.port
    return 443 if parsed.scheme.lower() == "https" else 80


def origin_key(parsed: urllib.parse.SplitResult) -> tuple[str, str, int]:
    """Return canonical ``(scheme, ascii_host, effective_port)`` origin tuple."""
    return (
        parsed.scheme.lower(),
        to_ascii_host(parsed.hostname),
        effective_port(parsed),
    )


def canonical_request_key(raw_url: str) -> str:
    """Canonicalize scheme/host/default-port/empty-path and drop fragment."""
    parsed = urllib.parse.urlsplit(raw_url)
    scheme = parsed.scheme.lower()
    host = to_ascii_host(parsed.hostname)
    port = effective_port(parsed)
    default_port = 443 if scheme == "https" else 80
    netloc = f"[{host}]" if ":" in host else host
    if port != default_port:
        netloc = f"{netloc}:{port}"
    path = parsed.path or "/"
    return urllib.parse.urlunsplit((scheme, netloc, path, parsed.query, ""))


def request_target_path(parsed: urllib.parse.SplitResult) -> str:
    """Format percent-safe HTTP request-target path + query."""
    path = parsed.path or "/"
    if not path.startswith("/"):
        path = "/" + path
    path = urllib.parse.quote(path, safe="/%:@!$&'()*+,;=-._~")
    if parsed.query:
        query = urllib.parse.quote(parsed.query, safe="=&%+;:@$,/?-._~!*'()")
        return f"{path}?{query}"
    return path


def host_header_value(parsed: urllib.parse.SplitResult) -> str:
    """Build the HTTP Host header value for a validated URL."""
    hostname = to_ascii_host(parsed.hostname)
    port = effective_port(parsed)
    default_port = 443 if parsed.scheme.lower() == "https" else 80
    host_part = f"[{hostname}]" if ":" in hostname else hostname
    if port != default_port:
        return f"{host_part}:{port}"
    return host_part


def is_public_ip(addr: str) -> bool:
    """Return True only for globally routable public IPv4/IPv6 addresses."""
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NET:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.is_site_local:
        return False
    return ip.is_global and not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def is_allowed_host(hostname: str, allowed_hosts: Sequence[str]) -> bool:
    """Check hostname against allowlist using exact or dot-boundary suffix match."""
    if not allowed_hosts:
        return True
    try:
        target = to_ascii_host(hostname)
    except UnicodeError:
        return False
    if not target:
        return False
    for raw_allowed in allowed_hosts:
        entry = raw_allowed.strip()
        if not entry:
            continue
        if entry.startswith("."):
            entry = entry[1:]
        try:
            allowed = to_ascii_host(entry)
        except UnicodeError:
            continue
        if not allowed:
            continue
        if target == allowed or target.endswith("." + allowed):
            return True
    return False


def validate_url_syntax(
    raw_url: str,
) -> tuple[bool, str, urllib.parse.SplitResult | None]:
    """Validate http/https scheme, absence of userinfo/controls, IDNA, and IP literals."""
    if not isinstance(raw_url, str) or not raw_url.strip():
        return False, "empty URL", None

    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_url):
        return False, "control characters in URL are not allowed", None

    try:
        parsed = urllib.parse.urlsplit(raw_url)
        _ = parsed.port
    except ValueError as exc:
        return False, f"malformed URL: {exc}", None

    scheme = (parsed.scheme or "").lower()
    if scheme not in ALLOWED_SCHEMES:
        return False, f"disallowed scheme: {scheme or '<empty>'}", None

    if parsed.username is not None or parsed.password is not None:
        return False, "userinfo in URL is not allowed", None

    hostname = normalize_host(parsed.hostname)
    if not hostname:
        return False, "missing hostname", None

    if hostname == "localhost" or hostname.endswith(".localhost"):
        return False, f"blocked local hostname: {hostname}", None

    if any(ch.isspace() or ord(ch) < 32 for ch in hostname):
        return False, f"invalid characters in hostname: {hostname!r}", None

    try:
        ipaddress.ip_address(hostname)
        is_literal_ip = True
    except ValueError:
        is_literal_ip = False

    if is_literal_ip and not is_public_ip(hostname):
        return False, f"blocked non-public literal IP: {hostname}", None

    if not is_literal_ip:
        try:
            hostname.encode("idna").decode("ascii")
        except UnicodeError as exc:
            return False, f"invalid IDNA hostname {hostname!r}: {exc}", None

    return True, "", parsed


def default_resolve_ips(hostname: str, port: int) -> list[str]:
    """Resolve hostname via OS DNS and return unique IP strings in order."""
    infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    seen_ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        ip_str = str(sockaddr[0])
        if ip_str not in seen_ips:
            seen_ips.append(ip_str)
    return seen_ips


def resolve_public_ip(
    hostname: str,
    port: int,
    *,
    resolve: Resolver = default_resolve_ips,
    timeout: float | None = None,
) -> tuple[str | None, str | None, str | None]:
    """Resolve hostname and require every returned IP to be public.

    Returns ``(pinned_ip, error_kind, error_message)``.
    Enforces ``timeout`` when provided using a daemon thread so a blocking
    resolver cannot hang past the request deadline.
    """
    try:
        ipaddress.ip_address(hostname)
        if not is_public_ip(hostname):
            return None, "invalid_url", f"blocked non-public literal IP: {hostname}"
        return hostname, None, None
    except ValueError:
        pass

    try:
        ascii_hostname = to_ascii_host(hostname)
    except UnicodeError as exc:
        return None, "invalid_url", f"invalid IDNA hostname {hostname!r}: {exc}"

    resolved: list[str]
    if timeout is not None:
        if timeout <= 0:
            return None, "timeout", "deadline exceeded before DNS lookup"
        result_box: dict[str, object] = {}
        done = threading.Event()

        def _run_resolve() -> None:
            try:
                result_box["ips"] = list(resolve(ascii_hostname, port))
            except BaseException as exc:
                result_box["err"] = exc
            finally:
                done.set()

        worker = threading.Thread(target=_run_resolve, daemon=True)
        worker.start()
        if not done.wait(timeout=max(0.001, timeout)):
            return None, "timeout", f"DNS lookup timed out for {hostname}"
        if "err" in result_box:
            exc = result_box["err"]
            if isinstance(exc, (socket.gaierror, UnicodeError, OSError)):
                return None, "dns_or_conn_error", str(exc)
            raise exc
        raw_ips = result_box.get("ips")
        resolved = list(raw_ips) if isinstance(raw_ips, list) else []
    else:
        try:
            resolved = list(resolve(ascii_hostname, port))
        except (socket.gaierror, UnicodeError, OSError) as exc:
            return None, "dns_or_conn_error", str(exc)

    seen_ips: list[str] = []
    for ip_str in resolved:
        clean = str(ip_str).strip()
        if clean and clean not in seen_ips:
            seen_ips.append(clean)

    if not seen_ips:
        return None, "dns_or_conn_error", f"no DNS addresses for {hostname}"

    for ip_str in seen_ips:
        if not is_public_ip(ip_str):
            return (
                None,
                "invalid_url",
                f"blocked non-public resolved IP: {hostname} -> {ip_str}",
            )

    return seen_ips[0], None, None


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection pinned to a resolved IP with SNI set to the real hostname."""

    def __init__(
        self,
        connect_ip: str,
        server_hostname: str,
        port: int,
        timeout: float,
        context: ssl.SSLContext,
        *,
        deadline_at: float | None = None,
        now: Clock = time.monotonic,
    ) -> None:
        super().__init__(connect_ip, port=port, timeout=timeout, context=context)
        self._server_hostname = server_hostname
        self._deadline_at = deadline_at
        self._now = now

    def _remaining_timeout(self) -> float:
        if self._deadline_at is None:
            return float(self.timeout)
        remaining = self._deadline_at - self._now()
        if remaining <= 0:
            raise TimeoutError("deadline exceeded during connection setup")
        return max(0.001, remaining)

    def connect(self) -> None:
        tcp_timeout = self._remaining_timeout()
        raw_sock = socket.create_connection(
            (self.host, self.port),
            tcp_timeout,
            self.source_address,
        )
        try:
            if self._tunnel_host:
                raw_sock.settimeout(self._remaining_timeout())
                self.sock = raw_sock
                self._tunnel()
            raw_sock.settimeout(self._remaining_timeout())
            self.sock = self._context.wrap_socket(
                raw_sock,
                server_hostname=self._server_hostname,
            )
            if self._deadline_at is not None and (self._deadline_at - self._now()) <= 0:
                raise TimeoutError("deadline exceeded during TLS handshake")
        except BaseException:
            raw_sock.close()
            raise


def default_connect(
    pinned_ip: str,
    port: int,
    timeout: float,
    use_tls: bool,
    server_hostname: str,
    ssl_context: ssl.SSLContext | None,
) -> http.client.HTTPConnection:
    """Create a direct, proxy-free HTTP or pinned-SNI HTTPS connection."""
    if use_tls:
        ctx = ssl_context or ssl.create_default_context()
        return PinnedHTTPSConnection(
            connect_ip=pinned_ip,
            server_hostname=server_hostname,
            port=port,
            timeout=timeout,
            context=ctx,
        )
    return http.client.HTTPConnection(pinned_ip, port=port, timeout=timeout)


def header_values_ci(headers: Mapping[str, str] | http.client.HTTPMessage | None, name: str) -> list[str]:
    """Return all header values matching ``name`` case-insensitively."""
    if headers is None:
        return []
    target = name.lower()
    if isinstance(headers, http.client.HTTPMessage):
        return list(headers.get_all(name) or [])
    out: list[str] = []
    for k, v in headers.items():
        if k.lower() == target and v is not None:
            out.append(str(v))
    return out


def first_header_ci(headers: Mapping[str, str] | http.client.HTTPMessage | None, name: str) -> str | None:
    """Return the first header value matching ``name`` case-insensitively."""
    values = header_values_ci(headers, name)
    return values[0] if values else None


def headers_to_dict(headers: http.client.HTTPMessage | Mapping[str, str] | None) -> dict[str, str]:
    """Convert HTTP headers into a plain dict, joining duplicate keys."""
    if headers is None:
        return {}
    out: dict[str, str] = {}
    if isinstance(headers, http.client.HTTPMessage):
        for key, value in headers.items():
            if key in out:
                out[key] = f"{out[key]}, {value}"
            else:
                out[key] = value
        return out
    return {str(k): str(v) for k, v in headers.items()}


def cf_header_challenge(headers: Mapping[str, str] | http.client.HTTPMessage | None) -> str | None:
    """Return marker string when explicit ``cf-mitigated: challenge`` is present."""
    for raw in header_values_ci(headers, "cf-mitigated"):
        tokens = {tok.strip().lower() for tok in raw.split(",")}
        if "challenge" in tokens:
            return f"cf-mitigated: {raw.strip().lower()}"
    return None


def classify_challenge(
    status: int | None,
    headers: Mapping[str, str] | http.client.HTTPMessage | None,
    body_snippet: str,
) -> tuple[str, str] | None:
    """Classify challenge responses honestly without flagging bare server headers.

    Returns ``(outcome, marker)`` or ``None`` if no challenge is detected.
    Distinguishes Cloudflare challenges (``cf_challenge``) from non-CF
    interstitials such as Anubis (``interstitial_challenge``).
    """
    header_marker = cf_header_challenge(headers)
    if header_marker is not None:
        return "cf_challenge", header_marker

    body_lower = (body_snippet or "").lower()
    if status in (403, 429, 503):
        for marker in CF_SPECIFIC_ERROR_MARKERS:
            if marker in body_lower:
                return "cf_challenge", f"challenge marker ({marker})"
        if "making sure you're not a bot" in body_lower and "anubis" in body_lower:
            return "interstitial_challenge", "challenge marker (anubis)"
        for marker in GENERIC_INTERSTITIAL_MARKERS:
            if marker in body_lower:
                return "interstitial_challenge", f"challenge marker ({marker})"
        return None

    if status is not None and 200 <= status < 300:
        for marker in CF_INTERSTITIAL_MARKERS:
            if marker in body_lower:
                return "cf_challenge", f"challenge marker ({marker})"
        if "making sure you're not a bot" in body_lower and "anubis" in body_lower:
            return "interstitial_challenge", "challenge marker (anubis)"

    return None


def _strip_sensitive_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Return copy of headers keeping only safe non-credential headers."""
    return {
        k: v
        for k, v in headers.items()
        if k.lower() in SAFE_REQUEST_HEADERS and k.lower() != "referer"
    }


def _prepare_headers(
    base_headers: Mapping[str, str],
    host_header: str,
    user_agent: str,
) -> dict[str, str]:
    """Normalize outbound request headers using a positive safe-header allowlist."""
    out: dict[str, str] = {}
    has_ua = False
    has_accept = False
    has_encoding = False
    for k, v in base_headers.items():
        if not isinstance(k, str) or not isinstance(v, str):
            continue
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in k + v):
            continue
        low = k.lower()
        if low not in SAFE_REQUEST_HEADERS:
            continue
        if low == "user-agent":
            has_ua = True
        elif low == "accept":
            has_accept = True
        elif low == "accept-encoding":
            has_encoding = True
        out[k] = v
    if not has_ua:
        out["User-Agent"] = user_agent
    if not has_accept:
        out["Accept"] = DEFAULT_ACCEPT
    if not has_encoding:
        out["Accept-Encoding"] = "identity"
    out["Host"] = host_header
    out["Connection"] = "close"
    return out


def _set_socket_timeout(conn: http.client.HTTPConnection, timeout: float) -> None:
    sock = getattr(conn, "sock", None)
    if sock is not None and hasattr(sock, "settimeout"):
        try:
            sock.settimeout(max(0.001, timeout))
        except OSError:
            pass


def _extract_raw_socket(
    conn: http.client.HTTPConnection | None,
    resp: object | None,
) -> object | None:
    """Best-effort extraction of the underlying socket even after HTTPConnection detaches it."""
    if conn is not None:
        sock = getattr(conn, "sock", None)
        if sock is not None:
            return sock
    if resp is not None:
        fp = getattr(resp, "fp", None)
        raw = getattr(fp, "raw", None) if fp is not None else None
        inner = getattr(raw, "_sock", None) if raw is not None else None
        if inner is not None:
            return inner
        if raw is not None:
            return raw
    return None


def _abort_socket(sock: object | None) -> None:
    """Actively shutdown and close a socket to interrupt blocked reader threads."""
    if sock is None:
        return
    shutdown = getattr(sock, "shutdown", None)
    if callable(shutdown):
        try:
            shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
    close = getattr(sock, "close", None)
    if callable(close):
        try:
            close()
        except OSError:
            pass


def _read_bounded_body(
    resp: http.client.HTTPResponse,
    conn: http.client.HTTPConnection,
    *,
    max_wire_bytes: int,
    truncate: bool,
    deadline_at: float,
    now: Clock,
) -> tuple[bytes, bool, str | None, str | None]:
    """Read HTTP response body enforcing wire byte cap and monotonic deadline."""
    chunks: list[bytes] = []
    total = 0
    truncated = False
    limit = max(0, max_wire_bytes)

    while True:
        remaining = deadline_at - now()
        if remaining <= 0:
            return b"".join(chunks), truncated, "timeout", "deadline exceeded during body read"
        _set_socket_timeout(conn, remaining)
        active_sock = _extract_raw_socket(conn, resp)

        if truncate:
            to_read = min(READ_CHUNK_BYTES, limit - total)
            if to_read <= 0:
                break
        else:
            to_read = min(READ_CHUNK_BYTES, (limit + 1) - total)

        read_fn = getattr(resp, "read1", None)
        read_box: dict[str, object] = {}
        read_done = threading.Event()

        def _run_read() -> None:
            try:
                read_box["chunk"] = read_fn(to_read) if callable(read_fn) else resp.read(to_read)
            except BaseException as exc:
                read_box["err"] = exc
            finally:
                read_done.set()

        read_worker = threading.Thread(target=_run_read, daemon=True)
        read_worker.start()
        if not read_done.wait(timeout=max(0.001, remaining)):
            _abort_socket(active_sock)
            try:
                conn.close()
            except OSError:
                pass
            return b"".join(chunks), truncated, "timeout", "deadline exceeded during body read"

        if "err" in read_box:
            exc = read_box["err"]
            if isinstance(exc, (TimeoutError, socket.timeout)):
                return b"".join(chunks), truncated, "timeout", f"body read timed out: {exc}"
            if isinstance(exc, (http.client.HTTPException, OSError, OverflowError)):
                if isinstance(exc, OSError) and exc.errno == errno.ETIMEDOUT:
                    return b"".join(chunks), truncated, "timeout", f"body read timed out: {exc}"
                return b"".join(chunks), truncated, "dns_or_conn_error", f"body read failed: {exc}"
            if isinstance(exc, BaseException):
                raise exc
            raise OSError(str(exc))

        raw_chunk = read_box.get("chunk")
        chunk = raw_chunk if isinstance(raw_chunk, (bytes, bytearray)) else b""

        if not chunk:
            break

        total += len(chunk)
        if not truncate and total > limit:
            return b"", True, "body_limit_exceeded", f"wire body exceeded {limit} bytes"
        chunks.append(chunk)
        if truncate and total >= limit:
            truncated = True
            break

    return b"".join(chunks), truncated, None, None


def _decompress_bounded(
    raw: bytes,
    content_encoding: str,
    *,
    max_decoded_bytes: int,
    truncate: bool,
) -> tuple[bytes, bool, str | None, str | None]:
    """Decompress gzip/deflate payloads with a strict output cap."""
    enc = (content_encoding or "").lower()
    if "gzip" in enc:
        wbits_options = (16 + zlib.MAX_WBITS,)
    elif "deflate" in enc:
        wbits_options = (zlib.MAX_WBITS, -zlib.MAX_WBITS)
    else:
        if not truncate and len(raw) > max_decoded_bytes:
            return b"", True, "body_limit_exceeded", f"body exceeded {max_decoded_bytes} bytes"
        return raw[:max_decoded_bytes] if truncate else raw, len(raw) > max_decoded_bytes, None, None

    last_err: Exception | None = None
    for wbits in wbits_options:
        try:
            decomp = zlib.decompressobj(wbits)
            out = decomp.decompress(raw, max_decoded_bytes + (0 if truncate else 1))
            if not truncate:
                if len(out) > max_decoded_bytes or decomp.unconsumed_tail:
                    return (
                        b"",
                        True,
                        "body_limit_exceeded",
                        f"decoded body exceeded {max_decoded_bytes} bytes",
                    )
                if not decomp.eof:
                    extra = decomp.flush(max_decoded_bytes + 1 - len(out))
                    out += extra
                    if len(out) > max_decoded_bytes or decomp.unconsumed_tail:
                        return (
                            b"",
                            True,
                            "body_limit_exceeded",
                            f"decoded body exceeded {max_decoded_bytes} bytes",
                        )
            else:
                if len(out) > max_decoded_bytes:
                    return out[:max_decoded_bytes], True, None, None
                if decomp.unconsumed_tail:
                    return out, True, None, None
            return out, False, None, None
        except zlib.error as exc:
            last_err = exc

    return b"", False, "decode_error", f"failed to decompress {enc}: {last_err}"


def _elapsed_ms(start: float, now: Clock) -> int:
    return max(0, int((now() - start) * 1000))


def fetch(
    req: RequestSpec,
    policy: FetchPolicy | None = None,
    *,
    resolve: Resolver = default_resolve_ips,
    connect: Connector = default_connect,
    now: Clock = time.monotonic,
    ssl_context: ssl.SSLContext | None = None,
) -> FetchResult:
    """Execute a pinned, deadline-bounded HTTP request with manual redirects."""
    pol = policy or FetchPolicy()
    start = now()
    deadline_at = start + max(0.001, float(pol.deadline_seconds))

    method = (req.method or "GET").upper()
    if method not in ("GET", "HEAD", "POST"):
        return FetchResult(
            status=None,
            headers={},
            effective_url=req.url,
            hops=[],
            body=b"",
            outcome="invalid_url",
            detail=f"unsupported HTTP method: {method}",
            elapsed_ms=_elapsed_ms(start, now),
        )

    if not req.url:
        return FetchResult(
            status=None,
            headers={},
            effective_url="",
            hops=[],
            body=b"",
            outcome="invalid_url",
            detail="no URL provided",
            elapsed_ms=_elapsed_ms(start, now),
        )

    valid, reason, orig_parsed = validate_url_syntax(req.url)
    if not valid or orig_parsed is None:
        return FetchResult(
            status=None,
            headers={},
            effective_url=req.url,
            hops=[Hop(url=req.url, status=None, note=reason)],
            body=b"",
            outcome="invalid_url",
            detail=reason,
            elapsed_ms=_elapsed_ms(start, now),
        )

    if req.allowed_hosts and not is_allowed_host(orig_parsed.hostname or "", req.allowed_hosts):
        msg = f"host not in allowlist: {to_ascii_host(orig_parsed.hostname)}"
        return FetchResult(
            status=None,
            headers={},
            effective_url=req.url,
            hops=[Hop(url=req.url, status=None, note=msg)],
            body=b"",
            outcome="disallowed_host",
            detail=msg,
            elapsed_ms=_elapsed_ms(start, now),
        )

    if req.expected_origin:
        exp_valid, exp_reason, exp_parsed = validate_url_syntax(req.expected_origin)
        if not exp_valid or exp_parsed is None:
            return FetchResult(
                status=None,
                headers={},
                effective_url=req.url,
                hops=[Hop(url=req.url, status=None, note=f"invalid expected_origin: {exp_reason}")],
                body=b"",
                outcome="invalid_url",
                detail=f"invalid expected_origin: {exp_reason}",
                elapsed_ms=_elapsed_ms(start, now),
            )
        if origin_key(orig_parsed) != origin_key(exp_parsed):
            msg = "request origin does not match expected_origin"
            return FetchResult(
                status=None,
                headers={},
                effective_url=req.url,
                hops=[Hop(url=req.url, status=None, note=msg)],
                body=b"",
                outcome="disallowed_host",
                detail=msg,
                elapsed_ms=_elapsed_ms(start, now),
            )

    current_url = req.url
    current_parsed = orig_parsed
    current_method = method
    current_body = req.body
    current_headers: dict[str, str] = dict(req.headers)
    seen_keys: set[str] = set()
    hops: list[Hop] = []

    tls_ctx = ssl_context or ssl.create_default_context()
    max_hops = max(0, int(pol.max_hops))

    for hop_index in range(max_hops + 1):
        seen_keys.add(canonical_request_key(current_url))

        remaining = deadline_at - now()
        if remaining <= 0:
            hops.append(Hop(url=current_url, status=None, note="deadline exceeded"))
            return FetchResult(
                status=None,
                headers={},
                effective_url=current_url,
                hops=hops,
                body=b"",
                outcome="timeout",
                detail="deadline exceeded before connect",
                elapsed_ms=_elapsed_ms(start, now),
            )

        try:
            hostname = to_ascii_host(current_parsed.hostname)
            host_hdr = host_header_value(current_parsed)
        except UnicodeError as exc:
            msg = f"invalid IDNA hostname: {exc}"
            hops.append(Hop(url=current_url, status=None, note=msg))
            return FetchResult(
                status=None,
                headers={},
                effective_url=current_url,
                hops=hops,
                body=b"",
                outcome="invalid_url",
                detail=msg,
                elapsed_ms=_elapsed_ms(start, now),
            )

        port = effective_port(current_parsed)
        pinned_ip, err_kind, err_msg = resolve_public_ip(
            hostname,
            port,
            resolve=resolve,
            timeout=remaining,
        )
        if err_kind is not None or pinned_ip is None:
            hops.append(Hop(url=current_url, status=None, note=err_msg))
            return FetchResult(
                status=None,
                headers={},
                effective_url=current_url,
                hops=hops,
                body=b"",
                outcome=err_kind or "dns_or_conn_error",
                detail=err_msg or "DNS resolution failed",
                elapsed_ms=_elapsed_ms(start, now),
            )

        remaining = deadline_at - now()
        if remaining <= 0:
            hops.append(Hop(url=current_url, status=None, note="deadline exceeded"))
            return FetchResult(
                status=None,
                headers={},
                effective_url=current_url,
                hops=hops,
                body=b"",
                outcome="timeout",
                detail="deadline exceeded after DNS lookup",
                elapsed_ms=_elapsed_ms(start, now),
            )

        use_tls = current_parsed.scheme.lower() == "https"
        if connect is default_connect and use_tls:
            conn: http.client.HTTPConnection = PinnedHTTPSConnection(
                connect_ip=pinned_ip,
                server_hostname=hostname,
                port=port,
                timeout=remaining,
                context=tls_ctx,
                deadline_at=deadline_at,
                now=now,
            )
        else:
            conn = connect(
                pinned_ip,
                port,
                remaining,
                use_tls,
                hostname,
                tls_ctx if use_tls else None,
            )
        wire_headers = _prepare_headers(current_headers, host_hdr, pol.user_agent)

        resp: http.client.HTTPResponse | None = None
        active_sock: object | None = None
        timed_out = False
        code: int | None = None
        resp_headers_dict: dict[str, str] = {}
        raw_body = b""
        truncated = False
        try:
            connect_fn = getattr(conn, "connect", None)
            if callable(connect_fn) and getattr(conn, "sock", None) is None:
                connect_fn()
            active_sock = _extract_raw_socket(conn, None) or active_sock
            remaining = deadline_at - now()
            if remaining <= 0:
                timed_out = True
                _abort_socket(active_sock)
                hops.append(Hop(url=current_url, status=None, note="deadline exceeded"))
                return FetchResult(
                    status=None,
                    headers={},
                    effective_url=current_url,
                    hops=hops,
                    body=b"",
                    outcome="timeout",
                    detail="deadline exceeded after connect",
                    elapsed_ms=_elapsed_ms(start, now),
                )
            _set_socket_timeout(conn, remaining)
            conn.request(
                current_method,
                request_target_path(current_parsed),
                body=current_body,
                headers=wire_headers,
            )
            active_sock = _extract_raw_socket(conn, None) or active_sock
            remaining = deadline_at - now()
            if remaining <= 0:
                timed_out = True
                _abort_socket(active_sock)
                hops.append(Hop(url=current_url, status=None, note="deadline exceeded"))
                return FetchResult(
                    status=None,
                    headers={},
                    effective_url=current_url,
                    hops=hops,
                    body=b"",
                    outcome="timeout",
                    detail="deadline exceeded before response",
                    elapsed_ms=_elapsed_ms(start, now),
                )
            _set_socket_timeout(conn, remaining)
            resp_box: dict[str, object] = {}
            resp_done = threading.Event()

            def _run_getresponse() -> None:
                try:
                    resp_box["resp"] = conn.getresponse()
                except BaseException as exc:
                    resp_box["err"] = exc
                finally:
                    resp_done.set()

            resp_worker = threading.Thread(target=_run_getresponse, daemon=True)
            resp_worker.start()
            if not resp_done.wait(timeout=max(0.001, remaining)):
                timed_out = True
                _abort_socket(active_sock)
                try:
                    conn.close()
                except OSError:
                    pass
                hops.append(Hop(url=current_url, status=None, note="deadline exceeded"))
                return FetchResult(
                    status=None,
                    headers={},
                    effective_url=current_url,
                    hops=hops,
                    body=b"",
                    outcome="timeout",
                    detail="deadline exceeded during response headers",
                    elapsed_ms=_elapsed_ms(start, now),
                )
            if "err" in resp_box:
                err_obj = resp_box["err"]
                if isinstance(err_obj, BaseException):
                    raise err_obj
                raise OSError(str(err_obj))
            raw_resp = resp_box["resp"]
            if not hasattr(raw_resp, "status") or not callable(getattr(raw_resp, "read", None)):
                hops.append(Hop(url=current_url, status=None, note="invalid response object"))
                return FetchResult(
                    status=None,
                    headers={},
                    effective_url=current_url,
                    hops=hops,
                    body=b"",
                    outcome="dns_or_conn_error",
                    detail="invalid response object",
                    elapsed_ms=_elapsed_ms(start, now),
                )
            resp = raw_resp
            active_sock = _extract_raw_socket(conn, resp) or active_sock
            if (deadline_at - now()) <= 0:
                timed_out = True
                _abort_socket(active_sock)
                hops.append(Hop(url=current_url, status=resp.status, note="deadline exceeded"))
                return FetchResult(
                    status=resp.status,
                    headers={},
                    effective_url=current_url,
                    hops=hops,
                    body=b"",
                    outcome="timeout",
                    detail="deadline exceeded during response headers",
                    elapsed_ms=_elapsed_ms(start, now),
                )
            code = resp.status
            resp_headers_dict = headers_to_dict(resp.headers)

            header_cf = cf_header_challenge(resp.headers)
            if header_cf is not None and not pol.read_body_on_cf_header:
                hops.append(Hop(url=current_url, status=code, note=header_cf))
                return FetchResult(
                    status=code,
                    headers=resp_headers_dict,
                    effective_url=current_url,
                    hops=hops,
                    body=b"",
                    outcome="cf_challenge",
                    marker=header_cf,
                    detail=header_cf,
                    elapsed_ms=_elapsed_ms(start, now),
                )

            if code in REDIRECT_CODES:
                location = first_header_ci(resp.headers, "Location")
                if not location:
                    hops.append(Hop(url=current_url, status=code, note="missing Location header"))
                    return FetchResult(
                        status=code,
                        headers=resp_headers_dict,
                        effective_url=current_url,
                        hops=hops,
                        body=b"",
                        outcome="http_error",
                        detail=f"HTTP {code} with no Location header",
                        elapsed_ms=_elapsed_ms(start, now),
                    )
                try:
                    next_url = urllib.parse.urljoin(current_url, location.strip())
                except ValueError as exc:
                    hops.append(
                        Hop(url=current_url, status=code, location=location.strip(), note=str(exc))
                    )
                    return FetchResult(
                        status=code,
                        headers=resp_headers_dict,
                        effective_url=current_url,
                        hops=hops,
                        body=b"",
                        outcome="invalid_url",
                        detail=f"malformed Location header: {exc}",
                        elapsed_ms=_elapsed_ms(start, now),
                    )

                hops.append(Hop(url=current_url, status=code, location=next_url))
                next_valid, next_reason, next_parsed = validate_url_syntax(next_url)
                if not next_valid or next_parsed is None:
                    return FetchResult(
                        status=code,
                        headers=resp_headers_dict,
                        effective_url=next_url,
                        hops=hops,
                        body=b"",
                        outcome="invalid_url",
                        detail=f"redirect target blocked ({next_url}): {next_reason}",
                        elapsed_ms=_elapsed_ms(start, now),
                    )

                if req.allowed_hosts and not is_allowed_host(
                    next_parsed.hostname or "", req.allowed_hosts
                ):
                    msg = f"redirect host not in allowlist: {to_ascii_host(next_parsed.hostname)}"
                    return FetchResult(
                        status=code,
                        headers=resp_headers_dict,
                        effective_url=next_url,
                        hops=hops,
                        body=b"",
                        outcome="disallowed_host",
                        detail=msg,
                        elapsed_ms=_elapsed_ms(start, now),
                    )

                next_key = canonical_request_key(next_url)
                if next_key in seen_keys:
                    return FetchResult(
                        status=code,
                        headers=resp_headers_dict,
                        effective_url=next_url,
                        hops=hops,
                        body=b"",
                        outcome="redirect_loop",
                        detail=f"redirect cycle back to {next_url}",
                        elapsed_ms=_elapsed_ms(start, now),
                    )

                if hop_index >= max_hops:
                    return FetchResult(
                        status=code,
                        headers=resp_headers_dict,
                        effective_url=next_url,
                        hops=hops,
                        body=b"",
                        outcome="too_many_redirects",
                        detail=f"exceeded max redirects ({max_hops}); next target: {next_url}",
                        elapsed_ms=_elapsed_ms(start, now),
                    )

                if origin_key(next_parsed) != origin_key(current_parsed):
                    current_headers = _strip_sensitive_headers(current_headers)

                if code == 303 or (code in (301, 302) and current_method == "POST"):
                    current_method = "GET"
                    current_body = None
                    current_headers = {
                        k: v
                        for k, v in current_headers.items()
                        if k.lower() not in ("content-length", "content-type")
                    }

                current_url = next_url
                current_parsed = next_parsed
                continue

            if current_method != "HEAD":
                raw_body, truncated, read_err, read_msg = _read_bounded_body(
                    resp,
                    conn,
                    max_wire_bytes=pol.max_wire_bytes,
                    truncate=pol.truncate_body,
                    deadline_at=deadline_at,
                    now=now,
                )
                if read_err is not None:
                    if read_err == "timeout":
                        timed_out = True
                        _abort_socket(active_sock)
                    hops.append(Hop(url=current_url, status=code, note=read_msg))
                    return FetchResult(
                        status=code,
                        headers=resp_headers_dict,
                        effective_url=current_url,
                        hops=hops,
                        body=b"",
                        outcome=read_err,
                        detail=read_msg or read_err,
                        elapsed_ms=_elapsed_ms(start, now),
                        truncated=truncated,
                    )

        except (TimeoutError, socket.timeout) as exc:
            hops.append(Hop(url=current_url, status=code, note=str(exc)))
            return FetchResult(
                status=code,
                headers=resp_headers_dict,
                effective_url=current_url,
                hops=hops,
                body=b"",
                outcome="timeout",
                detail=str(exc),
                elapsed_ms=_elapsed_ms(start, now),
            )
        except (
            http.client.HTTPException,
            OSError,
            ssl.SSLError,
            ValueError,
            OverflowError,
            UnicodeError,
        ) as exc:
            if isinstance(exc, OSError) and exc.errno == errno.ETIMEDOUT:
                outcome = "timeout"
            else:
                outcome = "dns_or_conn_error"
            hops.append(Hop(url=current_url, status=code, note=str(exc)))
            return FetchResult(
                status=code,
                headers=resp_headers_dict,
                effective_url=current_url,
                hops=hops,
                body=b"",
                outcome=outcome,
                detail=str(exc),
                elapsed_ms=_elapsed_ms(start, now),
            )
        finally:
            if timed_out:
                _abort_socket(active_sock)
            elif resp is not None:
                try:
                    resp.close()
                except OSError:
                    pass
            try:
                conn.close()
            except OSError:
                pass

        content_encoding = first_header_ci(resp_headers_dict, "Content-Encoding") or ""
        if content_encoding.strip().lower() not in ("", "identity") and raw_body:
            decoded_body, dec_trunc, dec_err, dec_msg = _decompress_bounded(
                raw_body,
                content_encoding,
                max_decoded_bytes=pol.max_decoded_bytes,
                truncate=pol.truncate_body,
            )
            if dec_err is not None:
                hops.append(Hop(url=current_url, status=code, note=dec_msg))
                return FetchResult(
                    status=code,
                    headers=resp_headers_dict,
                    effective_url=current_url,
                    hops=hops,
                    body=b"",
                    outcome=dec_err,
                    detail=dec_msg or dec_err,
                    elapsed_ms=_elapsed_ms(start, now),
                    truncated=dec_trunc,
                )
            body_bytes = decoded_body
            truncated = truncated or dec_trunc
        else:
            if len(raw_body) > pol.max_decoded_bytes:
                if not pol.truncate_body:
                    msg = f"decoded body exceeded {pol.max_decoded_bytes} bytes"
                    hops.append(Hop(url=current_url, status=code, note=msg))
                    return FetchResult(
                        status=code,
                        headers=resp_headers_dict,
                        effective_url=current_url,
                        hops=hops,
                        body=b"",
                        outcome="body_limit_exceeded",
                        detail=msg,
                        elapsed_ms=_elapsed_ms(start, now),
                        truncated=True,
                    )
                body_bytes = raw_body[: pol.max_decoded_bytes]
                truncated = True
            else:
                body_bytes = raw_body

        snippet = body_bytes[:CHALLENGE_SNIPPET_BYTES].decode("utf-8", errors="replace")
        challenge = classify_challenge(code, resp_headers_dict, snippet)
        if challenge is not None:
            ch_outcome, ch_marker = challenge
            hops.append(Hop(url=current_url, status=code, note=ch_marker))
            return FetchResult(
                status=code,
                headers=resp_headers_dict,
                effective_url=current_url,
                hops=hops,
                body=body_bytes,
                outcome=ch_outcome,
                marker=ch_marker,
                detail=ch_marker,
                elapsed_ms=_elapsed_ms(start, now),
                truncated=truncated,
            )

        hops.append(Hop(url=current_url, status=code))
        if code is not None and 200 <= code < 300:
            return FetchResult(
                status=code,
                headers=resp_headers_dict,
                effective_url=current_url,
                hops=hops,
                body=body_bytes,
                outcome="ok",
                detail=f"HTTP {code}",
                elapsed_ms=_elapsed_ms(start, now),
                truncated=truncated,
            )

        if code == 429:
            return FetchResult(
                status=code,
                headers=resp_headers_dict,
                effective_url=current_url,
                hops=hops,
                body=body_bytes,
                outcome="rate_limited",
                detail="HTTP 429",
                elapsed_ms=_elapsed_ms(start, now),
                truncated=truncated,
            )

        return FetchResult(
            status=code,
            headers=resp_headers_dict,
            effective_url=current_url,
            hops=hops,
            body=body_bytes,
            outcome="http_error",
            detail=f"HTTP {code}",
            elapsed_ms=_elapsed_ms(start, now),
            truncated=truncated,
        )

    return FetchResult(
        status=None,
        headers={},
        effective_url=current_url,
        hops=hops,
        body=b"",
        outcome="too_many_redirects",
        detail=f"exceeded max redirects ({max_hops})",
        elapsed_ms=_elapsed_ms(start, now),
    )
