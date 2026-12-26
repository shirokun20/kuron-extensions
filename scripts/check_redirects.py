#!/usr/bin/env python3
"""Read-only HTTP redirect and reachability checker for Kuron source configs.

Follows HTTP redirects manually step by step over direct stdlib ``http.client``
connections (no implicit proxies, no automatic redirect following) via the
shared ``pinned_http`` transport so every hop, status code, scheme change, and
host migration is recorded. Validates and pins each hop to a public resolved IP
before connecting.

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
import http.client
import json
import math
from pathlib import Path
import sys
import time
from typing import Any
import urllib.parse

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import pinned_http

ROOT = SCRIPT_DIR.parent
CONFIG_DIR = ROOT / "config"
SKIP_BUCKETS = frozenset({"new"})
REDIRECT_CODES = pinned_http.REDIRECT_CODES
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

CF_INTERSTITIAL_MARKERS = pinned_http.CF_INTERSTITIAL_MARKERS
CF_ERROR_MARKERS = pinned_http.CF_ERROR_MARKERS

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

Hop = pinned_http.Hop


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


_normalize_host = pinned_http.normalize_host
_to_ascii_host = pinned_http.to_ascii_host
_is_www_only_change = pinned_http.is_www_only_change
_effective_port = pinned_http.effective_port
_canonical_request_key = pinned_http.canonical_request_key
_is_public_ip = pinned_http.is_public_ip
_validate_url_syntax = pinned_http.validate_url_syntax
_resolve_public_ip = pinned_http.resolve_public_ip
_PinnedHTTPSConnection = pinned_http.PinnedHTTPSConnection


def _is_cf_header_challenge(headers: http.client.HTTPMessage | None) -> str | None:
    return pinned_http.cf_header_challenge(headers)


def _is_cf_body_challenge(status: int | None, body_snippet: str) -> str | None:
    result = pinned_http.classify_challenge(status, None, body_snippet)
    return result[1] if result is not None else None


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


def _collect_changed_hosts(
    orig_host: str,
    hops: list[Hop],
    final_url: str,
    *,
    terminal_status: str,
) -> list[str]:
    changed_hosts: list[str] = []

    def _record_url(url: str | None) -> None:
        if not url:
            return
        try:
            parsed = urllib.parse.urlsplit(url)
            host = _to_ascii_host(parsed.hostname)
        except (ValueError, UnicodeError):
            return
        if host and host != orig_host and host not in changed_hosts:
            changed_hosts.append(host)

    for hop in hops:
        _record_url(hop.url)
        if terminal_status not in ("invalid_url", "disallowed_host"):
            _record_url(hop.location)
    if terminal_status not in ("invalid_url", "disallowed_host"):
        _record_url(final_url)
    return changed_hosts


def check_target(
    target: ConfigTarget,
    timeout: float,
    max_redirects: int,
    user_agent: str,
    *,
    resolve: pinned_http.Resolver = pinned_http.default_resolve_ips,
    connect: pinned_http.Connector = pinned_http.default_connect,
    now: pinned_http.Clock = time.monotonic,
) -> CheckResult:
    """Check one config target by following redirects manually via pinned_http."""
    start = now()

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
            elapsed_ms=max(0, int((now() - start) * 1000)),
            detail=reason,
            hops=[Hop(url=target.primary_url, status=None, note=reason)],
        )

    orig_host = _to_ascii_host(orig_parsed.hostname)
    orig_scheme = orig_parsed.scheme.lower()
    orig_key = _canonical_request_key(target.primary_url)

    req = pinned_http.RequestSpec(
        method="GET",
        url=target.primary_url,
        headers={
            "User-Agent": user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "identity",
        },
    )
    policy = pinned_http.FetchPolicy(
        deadline_seconds=timeout,
        max_hops=max_redirects,
        max_wire_bytes=MAX_SNIPPET_BYTES,
        max_decoded_bytes=MAX_SNIPPET_BYTES,
        truncate_body=True,
        user_agent=user_agent,
    )

    fetched = pinned_http.fetch(
        req,
        policy,
        resolve=resolve,
        connect=connect,
        now=now,
    )

    current_url = fetched.effective_url or target.primary_url
    outcome = fetched.outcome
    detail = fetched.detail

    if outcome == "interstitial_challenge":
        terminal_status = "cf_challenge"
    elif outcome == "rate_limited":
        terminal_status = "http_error"
    elif outcome == "disallowed_host":
        terminal_status = "invalid_url"
    elif outcome in ("body_limit_exceeded", "decode_error"):
        terminal_status = "http_error"
    else:
        terminal_status = outcome

    # Preserve legacy last-visited valid URL when a redirect destination is blocked.
    if terminal_status in ("invalid_url", "disallowed_host") and fetched.hops:
        current_url = fetched.hops[-1].url or target.primary_url

    try:
        current_parsed = urllib.parse.urlsplit(current_url)
        cur_host_final = _to_ascii_host(current_parsed.hostname)
        cur_scheme_final = current_parsed.scheme.lower()
        cur_key_final = _canonical_request_key(current_url)
    except (ValueError, UnicodeError):
        cur_host_final = ""
        cur_scheme_final = orig_scheme
        cur_key_final = orig_key

    changed_hosts = _collect_changed_hosts(
        orig_host,
        fetched.hops,
        current_url,
        terminal_status=terminal_status,
    )

    if outcome == "ok":
        if changed_hosts:
            terminal_status = "ok"
            detail = f"{orig_host} -> {cur_host_final}"
        elif cur_key_final != orig_key or cur_scheme_final != orig_scheme:
            terminal_status = "redirect_path_only"
            detail = f"{target.primary_url} -> {current_url}"
        else:
            terminal_status = "ok"
            detail = f"HTTP {fetched.status}"

    host_changed = bool(changed_hosts)
    www_only = host_changed and all(_is_www_only_change(orig_host, h) for h in changed_hosts)
    top_status = terminal_status

    if host_changed and terminal_status not in ("redirect_loop", "too_many_redirects", "invalid_url"):
        hosts_summary = ", ".join(changed_hosts)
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

    return CheckResult(
        source_id=target.source_id,
        bucket=target.bucket,
        path=target.path,
        url_source=target.url_source,
        original_url=target.primary_url,
        final_url=current_url,
        status=top_status,
        terminal_status=terminal_status,
        http_status=fetched.status,
        host_changed=host_changed,
        www_only=www_only,
        changed_hosts=changed_hosts,
        elapsed_ms=fetched.elapsed_ms,
        detail=detail,
        hops=list(fetched.hops),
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
