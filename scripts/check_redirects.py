#!/usr/bin/env python3
"""Read-only HTTP redirect and reachability checker for Kuron source configs.

Follows HTTP redirects manually step by step over direct stdlib ``http.client``
connections (no implicit proxies, no automatic redirect following) so every hop,
status code, scheme change, and host migration is recorded. Validates and pins
each hop to a public resolved IP before connecting.

Does NOT bypass or solve Cloudflare Turnstile, CAPTCHA, or anti-bot gates;
those responses are classified honestly as ``cf_challenge``.

Usage::

    python3 scripts/check_redirects.py
    python3 scripts/check_redirects.py --lang id en
    python3 scripts/check_redirects.py --id schale-network komiku
    python3 scripts/check_redirects.py --only-changed
    python3 scripts/check_redirects.py --json > redirects.json
    python3 scripts/check_redirects.py --timeout 12 --concurrency 8 --max-redirects 10
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
import errno
import http.client
import ipaddress
import json
import math
from pathlib import Path
import socket
import ssl
import sys
import time
from typing import Any
import urllib.parse

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT / "config"
SKIP_BUCKETS = frozenset({"new"})
REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})
CHANGED_STATUSES = frozenset(
    {
        "redirect_host_changed",
        "redirect_path_only",
        "redirect_loop",
        "too_many_redirects",
    }
)
DEFAULT_USER_AGENT = (
    "kuron-redirect-checker/1.0 (+https://github.com/shirokun20/kuron-extensions)"
)
MAX_SNIPPET_BYTES = 8192
MAX_TIMEOUT_SECONDS = 300.0
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")

CF_INTERSTITIAL_MARKERS = (
    "<title>just a moment...</title>",
    "<title>attention required! | cloudflare</title>",
    "cf-browser-verification",
    "cf_chl_opt",
)

CF_ERROR_MARKERS = (
    "just a moment...",
    "cf-browser-verification",
    "cf_chl_opt",
    "checking your browser before accessing",
    "attention required! | cloudflare",
    "/cdn-cgi/challenge-platform",
    "challenges.cloudflare.com/turnstile",
    "ddos-guard",
    "enable javascript and cookies to continue",
    "verify you are human",
    "making sure you're not a bot",
)

STATUS_ORDER = (
    "redirect_host_changed",
    "redirect_loop",
    "too_many_redirects",
    "dns_or_conn_error",
    "timeout",
    "http_error",
    "cf_challenge",
    "redirect_path_only",
    "invalid_url",
    "ok",
)

STATUS_LABELS = {
    "redirect_host_changed": "HOST CHANGED (HIGH PRIORITY)",
    "redirect_loop": "REDIRECT LOOP",
    "too_many_redirects": "TOO MANY REDIRECTS",
    "dns_or_conn_error": "DNS / CONNECTION ERROR",
    "timeout": "TIMEOUT",
    "http_error": "HTTP ERROR (NON-CF)",
    "cf_challenge": "CLOUDFLARE / ANTI-BOT GATED",
    "redirect_path_only": "REDIRECT (SAME HOST: PATH/SCHEME)",
    "invalid_url": "INVALID / DISALLOWED URL",
    "ok": "OK (2XX, SAME HOST)",
}


@dataclass(frozen=True)
class Hop:
    url: str
    status: int | None
    location: str | None = None
    note: str | None = None


@dataclass(frozen=True)
class ConfigTarget:
    source_id: str
    bucket: str
    path: str
    primary_url: str
    url_source: str
    notes: str = ""


@dataclass
class CheckResult:
    source_id: str
    bucket: str
    path: str
    url_source: str
    original_url: str
    final_url: str
    status: str
    terminal_status: str
    http_status: int | None
    host_changed: bool
    www_only: bool
    changed_hosts: list[str]
    elapsed_ms: int
    detail: str
    hops: list[Hop] = field(default_factory=list)


def _normalize_host(hostname: str | None) -> str:
    if not hostname:
        return ""
    return hostname.strip().lower().rstrip(".")


def _to_ascii_host(hostname: str | None) -> str:
    norm = _normalize_host(hostname)
    if not norm:
        return ""
    try:
        ipaddress.ip_address(norm)
        return norm
    except ValueError:
        return norm.encode("idna").decode("ascii").lower().rstrip(".")


def _is_www_only_change(host_a: str, host_b: str) -> bool:
    if not host_a or not host_b or host_a == host_b:
        return False
    strip_a = host_a[4:] if host_a.startswith("www.") else host_a
    strip_b = host_b[4:] if host_b.startswith("www.") else host_b
    return strip_a == strip_b


def _effective_port(parsed: urllib.parse.SplitResult) -> int:
    if parsed.port is not None:
        return parsed.port
    return 443 if parsed.scheme.lower() == "https" else 80


def _canonical_request_key(raw_url: str) -> str:
    """Canonicalize scheme/host/default-port/empty-path and drop fragment for cycle detection."""
    parsed = urllib.parse.urlsplit(raw_url)
    scheme = parsed.scheme.lower()
    host = _to_ascii_host(parsed.hostname)
    port = _effective_port(parsed)
    default_port = 443 if scheme == "https" else 80
    netloc = f"[{host}]" if ":" in host else host
    if port != default_port:
        netloc = f"{netloc}:{port}"
    path = parsed.path or "/"
    return urllib.parse.urlunsplit((scheme, netloc, path, parsed.query, ""))


def _is_public_ip(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    # Handle IPv4-mapped IPv6 addresses (e.g. ::ffff:127.0.0.1).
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


def _validate_url_syntax(raw_url: str) -> tuple[bool, str, urllib.parse.SplitResult | None]:
    """Validate http/https scheme, hostname syntax, and literal non-public IPs."""
    try:
        parsed = urllib.parse.urlsplit(raw_url)
        _ = parsed.port
    except ValueError as exc:
        return False, f"malformed URL: {exc}", None

    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return False, f"disallowed scheme: {scheme or '<empty>'}", None

    if parsed.username is not None or parsed.password is not None:
        return False, "userinfo in URL is not allowed", None

    hostname = _normalize_host(parsed.hostname)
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

    if is_literal_ip and not _is_public_ip(hostname):
        return False, f"blocked non-public literal IP: {hostname}", None

    if not is_literal_ip:
        try:
            hostname.encode("idna").decode("ascii")
        except UnicodeError as exc:
            return False, f"invalid IDNA hostname {hostname!r}: {exc}", None

    return True, "", parsed


def _resolve_public_ip(hostname: str, port: int) -> tuple[str | None, str | None, str | None]:
    """Resolve hostname and require every returned IP to be public.

    Returns (pinned_ip, error_kind, error_message).
    """
    try:
        ipaddress.ip_address(hostname)
        if not _is_public_ip(hostname):
            return None, "invalid_url", f"blocked non-public literal IP: {hostname}"
        return hostname, None, None
    except ValueError:
        pass

    try:
        ascii_hostname = hostname.encode("idna").decode("ascii")
    except UnicodeError as exc:
        return None, "invalid_url", f"invalid IDNA hostname {hostname!r}: {exc}"

    try:
        infos = socket.getaddrinfo(ascii_hostname, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError, OSError) as exc:
        return None, "dns_or_conn_error", str(exc)

    seen_ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        ip_str = str(sockaddr[0])
        if ip_str not in seen_ips:
            seen_ips.append(ip_str)

    if not seen_ips:
        return None, "dns_or_conn_error", f"no DNS addresses for {hostname}"

    for ip_str in seen_ips:
        if not _is_public_ip(ip_str):
            return None, "invalid_url", f"blocked non-public resolved IP: {hostname} -> {ip_str}"

    return seen_ips[0], None, None


def _extract_primary_url(data: dict[str, Any]) -> tuple[str | None, str]:
    """Return (url, key_name) from baseUrl or fallback non-standard URL keys."""
    base = data.get("baseUrl")
    if isinstance(base, str) and base.strip():
        return base.strip(), "baseUrl"

    for key in ("url", "siteUrl", "homepage", "base_url", "domain"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip(), key

    scraper = data.get("scraper")
    if isinstance(scraper, dict):
        s_url = scraper.get("baseUrl")
        if isinstance(s_url, str) and s_url.strip():
            return s_url.strip(), "scraper.baseUrl"

    api = data.get("api")
    if isinstance(api, dict):
        api_url = api.get("url")
        if isinstance(api_url, str) and api_url.strip():
            return api_url.strip(), "api.url"

    ui = data.get("ui")
    if isinstance(ui, dict):
        browser_url = ui.get("openInBrowserUrl")
        if isinstance(browser_url, str) and browser_url.strip():
            return browser_url.strip(), "ui.openInBrowserUrl"

    return None, "missing"


def load_targets(
    config_dir: Path,
    langs: set[str] | None = None,
    ids: set[str] | None = None,
) -> tuple[list[ConfigTarget], list[str]]:
    """Discover active config JSON files and extract their primary URLs."""
    targets: list[ConfigTarget] = []
    skipped: list[str] = []

    for path in sorted(config_dir.glob("*/*.json")):
        bucket = path.parent.name
        if bucket in SKIP_BUCKETS:
            skipped.append(f"{path.relative_to(ROOT)} (staging bucket)")
            continue
        if langs and bucket not in langs:
            continue

        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            skipped.append(f"{path.relative_to(ROOT)} (read error: {exc})")
            continue

        if not isinstance(data, dict):
            skipped.append(f"{path.relative_to(ROOT)} (not a JSON object)")
            continue

        source_id = str(data.get("source") or path.stem.removesuffix("-config"))
        if ids and source_id not in ids:
            continue

        if data.get("enabled") is False or data.get("disabled") is True:
            skipped.append(f"{path.relative_to(ROOT)} (disabled)")
            continue

        primary_url, url_source = _extract_primary_url(data)
        rel_path = str(path.relative_to(ROOT))
        notes = data.get("notes")
        notes_str = notes if isinstance(notes, str) else ""

        targets.append(
            ConfigTarget(
                source_id=source_id,
                bucket=bucket,
                path=rel_path,
                primary_url=primary_url or "",
                url_source=url_source,
                notes=notes_str,
            )
        )

    return targets, skipped


def _is_cf_header_challenge(headers: http.client.HTTPMessage | None) -> str | None:
    if headers is None:
        return None
    raw_values = headers.get_all("cf-mitigated") or []
    for raw in raw_values:
        tokens = {tok.strip().lower() for tok in raw.split(",")}
        if "challenge" in tokens:
            return f"cf-mitigated: {raw.strip().lower()}"
    return None


def _is_cf_body_challenge(status: int | None, body_snippet: str) -> str | None:
    body_lower = body_snippet.lower()
    if status in (403, 429, 503):
        for marker in CF_ERROR_MARKERS:
            if marker in body_lower:
                return f"challenge marker ({marker})"
        return None
    if status is not None and 200 <= status < 300:
        for marker in CF_INTERSTITIAL_MARKERS:
            if marker in body_lower:
                return f"challenge marker ({marker})"
        if "making sure you're not a bot" in body_lower and "anubis" in body_lower:
            return "challenge marker (anubis)"
    return None


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection pinned to a resolved IP with SNI set to the real hostname."""

    def __init__(
        self,
        connect_ip: str,
        server_hostname: str,
        port: int,
        timeout: float,
        context: ssl.SSLContext,
    ) -> None:
        super().__init__(connect_ip, port=port, timeout=timeout, context=context)
        self._server_hostname = server_hostname

    def connect(self) -> None:
        raw_sock = socket.create_connection((self.host, self.port), self.timeout, self.source_address)
        try:
            if self._tunnel_host:
                self.sock = raw_sock
                self._tunnel()
            self.sock = self._context.wrap_socket(raw_sock, server_hostname=self._server_hostname)
        except BaseException:
            raw_sock.close()
            raise


def _request_target_path(parsed: urllib.parse.SplitResult) -> str:
    path = parsed.path or "/"
    if not path.startswith("/"):
        path = "/" + path
    if parsed.query:
        return f"{path}?{parsed.query}"
    return path


def _host_header_value(parsed: urllib.parse.SplitResult) -> str:
    hostname = _to_ascii_host(parsed.hostname)
    port = _effective_port(parsed)
    default_port = 443 if parsed.scheme.lower() == "https" else 80
    host_part = f"[{hostname}]" if ":" in hostname else hostname
    if port != default_port:
        return f"{host_part}:{port}"
    return host_part


def _fetch_one(
    parsed: urllib.parse.SplitResult,
    timeout: float,
    user_agent: str,
    ssl_context: ssl.SSLContext,
) -> tuple[int | None, http.client.HTTPMessage | None, str, str | None, str | None]:
    """Fetch a single validated URL directly by pinned IP without following redirects.

    Returns (status_code, headers, body_snippet, error_kind, error_message).
    """
    try:
        hostname = _to_ascii_host(parsed.hostname)
        host_header = _host_header_value(parsed)
    except UnicodeError as exc:
        return None, None, "", "invalid_url", f"invalid IDNA hostname: {exc}"
    port = _effective_port(parsed)
    pinned_ip, err_kind, err_msg = _resolve_public_ip(hostname, port)
    if err_kind is not None or pinned_ip is None:
        return None, None, "", err_kind, err_msg

    scheme = parsed.scheme.lower()
    conn: http.client.HTTPConnection
    if scheme == "https":
        conn = _PinnedHTTPSConnection(
            connect_ip=pinned_ip,
            server_hostname=hostname,
            port=port,
            timeout=timeout,
            context=ssl_context,
        )
    else:
        conn = http.client.HTTPConnection(pinned_ip, port=port, timeout=timeout)

    headers = {
        "Host": host_header,
        "User-Agent": user_agent,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Connection": "close",
    }

    resp: http.client.HTTPResponse | None = None
    try:
        conn.request("GET", _request_target_path(parsed), headers=headers)
        resp = conn.getresponse()
        code = resp.status
        resp_headers = resp.headers
        body = ""

        # Skip body reads on redirects and explicit CF challenge headers.
        if code not in REDIRECT_CODES and _is_cf_header_challenge(resp_headers) is None:
            try:
                raw = resp.read(MAX_SNIPPET_BYTES)
                body = raw.decode("utf-8", errors="replace") if raw else ""
            except (TimeoutError, socket.timeout) as exc:
                return code, resp_headers, "", "timeout", f"body read timed out: {exc}"
            except (http.client.HTTPException, OSError, OverflowError) as exc:
                if isinstance(exc, OSError) and exc.errno == errno.ETIMEDOUT:
                    return code, resp_headers, "", "timeout", f"body read timed out: {exc}"
                return code, resp_headers, "", "dns_or_conn_error", f"body read failed: {exc}"

        return code, resp_headers, body, None, None
    except (TimeoutError, socket.timeout) as exc:
        return None, None, "", "timeout", str(exc)
    except (http.client.HTTPException, OSError, ssl.SSLError, ValueError, OverflowError, UnicodeError) as exc:
        if isinstance(exc, OSError) and exc.errno == errno.ETIMEDOUT:
            return None, None, "", "timeout", str(exc)
        return None, None, "", "dns_or_conn_error", str(exc)
    finally:
        if resp is not None:
            try:
                resp.close()
            except OSError:
                pass
        try:
            conn.close()
        except OSError:
            pass


def check_target(
    target: ConfigTarget,
    timeout: float,
    max_redirects: int,
    user_agent: str,
) -> CheckResult:
    """Check one config target by following redirects manually."""
    start = time.monotonic()

    if not target.primary_url:
        return CheckResult(
            source_id=target.source_id,
            bucket=target.bucket,
            path=target.path,
            url_source=target.url_source,
            original_url="",
            final_url="",
            status="invalid_url",
            terminal_status="invalid_url",
            http_status=None,
            host_changed=False,
            www_only=False,
            changed_hosts=[],
            elapsed_ms=0,
            detail="no URL found in config",
            hops=[],
        )

    valid, reason, orig_parsed = _validate_url_syntax(target.primary_url)
    if not valid or orig_parsed is None:
        return CheckResult(
            source_id=target.source_id,
            bucket=target.bucket,
            path=target.path,
            url_source=target.url_source,
            original_url=target.primary_url,
            final_url=target.primary_url,
            status="invalid_url",
            terminal_status="invalid_url",
            http_status=None,
            host_changed=False,
            www_only=False,
            changed_hosts=[],
            elapsed_ms=int((time.monotonic() - start) * 1000),
            detail=reason,
            hops=[Hop(url=target.primary_url, status=None, note=reason)],
        )

    ssl_context = ssl.create_default_context()
    orig_host = _to_ascii_host(orig_parsed.hostname)
    orig_scheme = orig_parsed.scheme.lower()
    orig_key = _canonical_request_key(target.primary_url)

    hops: list[Hop] = []
    seen_keys: set[str] = set()
    changed_hosts: list[str] = []
    current_url = target.primary_url
    current_parsed = orig_parsed
    final_http_status: int | None = None
    terminal_status = "ok"
    detail = ""

    def _record_host(host: str) -> None:
        if host and host != orig_host and host not in changed_hosts:
            changed_hosts.append(host)

    for hop_index in range(max_redirects + 1):
        cur_host = _to_ascii_host(current_parsed.hostname)
        _record_host(cur_host)
        seen_keys.add(_canonical_request_key(current_url))

        code, headers, body, err_kind, err_msg = _fetch_one(
            parsed=current_parsed,
            timeout=timeout,
            user_agent=user_agent,
            ssl_context=ssl_context,
        )

        if err_kind is not None:
            hops.append(Hop(url=current_url, status=code, note=err_msg))
            final_http_status = code
            terminal_status = err_kind
            detail = err_msg or err_kind
            break

        final_http_status = code

        # Explicit challenge header takes precedence over redirect handling.
        header_cf = _is_cf_header_challenge(headers)
        if header_cf is not None:
            hops.append(Hop(url=current_url, status=code, note=header_cf))
            terminal_status = "cf_challenge"
            detail = header_cf
            break

        if code in REDIRECT_CODES:
            location = headers.get("Location") if headers is not None else None
            if not location:
                hops.append(Hop(url=current_url, status=code, note="missing Location header"))
                terminal_status = "http_error"
                detail = f"HTTP {code} with no Location header"
                break

            try:
                next_url = urllib.parse.urljoin(current_url, location.strip())
            except ValueError as exc:
                hops.append(Hop(url=current_url, status=code, location=location.strip(), note=str(exc)))
                terminal_status = "invalid_url"
                detail = f"malformed Location header: {exc}"
                break

            next_valid, next_reason, next_parsed = _validate_url_syntax(next_url)
            hops.append(Hop(url=current_url, status=code, location=next_url))

            if not next_valid or next_parsed is None:
                terminal_status = "invalid_url"
                detail = f"redirect target blocked ({next_url}): {next_reason}"
                break

            next_host = _to_ascii_host(next_parsed.hostname)
            _record_host(next_host)
            next_key = _canonical_request_key(next_url)

            if next_key in seen_keys:
                terminal_status = "redirect_loop"
                detail = f"redirect cycle back to {next_url}"
                break

            if hop_index >= max_redirects:
                terminal_status = "too_many_redirects"
                detail = f"exceeded max redirects ({max_redirects}); next target: {next_url}"
                break

            current_url = next_url
            current_parsed = next_parsed
            continue

        body_cf = _is_cf_body_challenge(code, body)
        if body_cf is not None:
            hops.append(Hop(url=current_url, status=code, note=body_cf))
            terminal_status = "cf_challenge"
            detail = body_cf
            break

        if code is not None and 200 <= code < 300:
            hops.append(Hop(url=current_url, status=code))
            if changed_hosts:
                terminal_status = "ok"
                detail = f"{orig_host} -> {cur_host}"
            elif _canonical_request_key(current_url) != orig_key or current_parsed.scheme.lower() != orig_scheme:
                terminal_status = "redirect_path_only"
                detail = f"{target.primary_url} -> {current_url}"
            else:
                terminal_status = "ok"
                detail = f"HTTP {code}"
            break

        hops.append(Hop(url=current_url, status=code))
        terminal_status = "http_error"
        detail = f"HTTP {code}"
        break

    host_changed = bool(changed_hosts)
    www_only = host_changed and all(_is_www_only_change(orig_host, h) for h in changed_hosts)
    top_status = terminal_status

    # Promote host migration as the top-level status while keeping terminal_status intact.
    if host_changed and terminal_status not in ("redirect_loop", "too_many_redirects"):
        hosts_summary = ", ".join(changed_hosts)
        cur_host_final = _to_ascii_host(current_parsed.hostname)
        route_desc = (
            f"{orig_host} -> {cur_host_final}"
            if cur_host_final and cur_host_final != orig_host
            else f"{orig_host} -> {hosts_summary} -> {cur_host_final or orig_host}"
        )
        if terminal_status == "ok":
            detail = route_desc
        else:
            detail = f"{route_desc} (terminal: {terminal_status}: {detail})"
        top_status = "redirect_host_changed"

    elapsed_ms = int((time.monotonic() - start) * 1000)
    return CheckResult(
        source_id=target.source_id,
        bucket=target.bucket,
        path=target.path,
        url_source=target.url_source,
        original_url=target.primary_url,
        final_url=current_url,
        status=top_status,
        terminal_status=terminal_status,
        http_status=final_http_status,
        host_changed=host_changed,
        www_only=www_only,
        changed_hosts=changed_hosts,
        elapsed_ms=elapsed_ms,
        detail=detail,
        hops=hops,
    )


def _format_hop_chain(hops: list[Hop]) -> str:
    if not hops:
        return "-"
    parts: list[str] = []
    for hop in hops:
        code = str(hop.status) if hop.status is not None else "ERR"
        parts.append(f"[{code}] {hop.url}")
    return " -> ".join(parts)


def print_summary(
    results: list[CheckResult],
    total_checked: int,
    skipped: list[str],
    only_changed: bool,
) -> None:
    grouped: dict[str, list[CheckResult]] = {status: [] for status in STATUS_ORDER}
    for res in results:
        grouped.setdefault(res.status, []).append(res)

    if only_changed:
        print(
            f"Showing {len(results)} changed configs out of {total_checked} checked "
            f"(skipped {len(skipped)})."
        )
    else:
        print(f"Checked {total_checked} active configs (skipped {len(skipped)}).")
    print()
    print("Status summary:")
    for status in STATUS_ORDER:
        count = len(grouped.get(status, []))
        if count == 0 and only_changed and status not in CHANGED_STATUSES:
            continue
        print(f"  {status:<24} {count:>4}")
    print()

    for status in STATUS_ORDER:
        items = grouped.get(status, [])
        if not items:
            continue

        print(f"=== {STATUS_LABELS.get(status, status)} ({len(items)}) ===")
        items.sort(key=lambda r: (r.bucket, r.source_id))
        for r in items:
            tag = " [www]" if r.www_only else ""
            if status == "redirect_host_changed":
                print(f"  {r.bucket}/{r.source_id}{tag} ({r.path})")
                print(f"    {r.original_url} -> {r.final_url}")
                print(f"    chain: {_format_hop_chain(r.hops)}")
                print(f"    detail: {r.detail}")
            elif status in ("redirect_path_only", "redirect_loop", "too_many_redirects"):
                print(f"  {r.bucket}/{r.source_id}: {r.original_url} -> {r.final_url} ({r.detail})")
                if len(r.hops) > 1:
                    print(f"    chain: {_format_hop_chain(r.hops)}")
            elif status == "ok":
                print(f"  {r.bucket}/{r.source_id}: {r.original_url} ({r.http_status}, {r.elapsed_ms}ms)")
            else:
                print(f"  {r.bucket}/{r.source_id}: {r.original_url} | {r.detail}")
        print()

    if skipped:
        print(f"Skipped entries ({len(skipped)}):")
        for entry in skipped:
            print(f"  - {entry}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read-only HTTP redirect and reachability checker for Kuron source configs."
    )
    parser.add_argument(
        "--lang",
        nargs="+",
        help="Limit check to one or more language buckets (e.g. id en global).",
    )
    parser.add_argument(
        "--id",
        nargs="+",
        help="Limit check to one or more source ids (e.g. schale-network komiku).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=10.0,
        help="Per-request socket timeout in seconds (default: 10).",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=10,
        help="Maximum concurrent worker threads (default: 10).",
    )
    parser.add_argument(
        "--max-redirects",
        type=int,
        default=10,
        help="Maximum redirect hops before stopping (default: 10).",
    )
    parser.add_argument(
        "--user-agent",
        default=DEFAULT_USER_AGENT,
        help="User-Agent header sent with each GET request.",
    )
    parser.add_argument(
        "--only-changed",
        action="store_true",
        help="Output only redirect / host-changed / loop / max-redirect entries.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output machine-readable JSON instead of the summary table.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if not math.isfinite(args.timeout) or args.timeout <= 0 or args.timeout > MAX_TIMEOUT_SECONDS:
        print(
            f"error: --timeout must be a finite number in (0, {MAX_TIMEOUT_SECONDS:g}]",
            file=sys.stderr,
        )
        return 2
    if args.concurrency < 1:
        print("error: --concurrency must be >= 1", file=sys.stderr)
        return 2
    if args.max_redirects < 0:
        print("error: --max-redirects must be >= 0", file=sys.stderr)
        return 2

    langs = set(args.lang) if args.lang else None
    ids = set(args.id) if args.id else None
    targets, skipped = load_targets(CONFIG_DIR, langs=langs, ids=ids)

    if not targets:
        print("No matching active configs found.", file=sys.stderr)
        return 1

    results: list[CheckResult] = []
    with ThreadPoolExecutor(max_workers=min(args.concurrency, len(targets))) as pool:
        future_map = {
            pool.submit(
                check_target,
                target,
                timeout=args.timeout,
                max_redirects=args.max_redirects,
                user_agent=args.user_agent,
            ): target
            for target in targets
        }
        for future in as_completed(future_map):
            results.append(future.result())

    results.sort(key=lambda r: (r.bucket, r.source_id))
    display_results = (
        [r for r in results if r.status in CHANGED_STATUSES]
        if args.only_changed
        else results
    )

    if args.json:
        payload = {
            "checked": len(results),
            "returned": len(display_results),
            "only_changed": args.only_changed,
            "skipped": skipped,
            "counts": {
                status: sum(1 for r in display_results if r.status == status)
                for status in STATUS_ORDER
            },
            "results": [asdict(r) for r in display_results],
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print_summary(
            display_results,
            total_checked=len(results),
            skipped=skipped,
            only_changed=args.only_changed,
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
