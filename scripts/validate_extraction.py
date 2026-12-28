#!/usr/bin/env python3
"""Read-only extraction quality validator for Kuron source configs (stdlib only).

Phase 1 + Phase 2 implementation:
- Shared pinned HTTP transport via ``pinned_http`` (public-IP DNS pinning, SNI,
  redirect loop/hop cap, cross-origin sensitive header stripping, honest
  challenge classification, wire/decoded byte caps, deadline enforcement).
- Versioned allowlisted JSON report (``schemaVersion: 1``) with zero raw HTML,
  JSON bodies, cookies, tokens, queries, titles, or exact item IDs persisted.
- Home/list extraction quality checks (raw vs mapped vs discarded counts,
  per-field missing/placeholder/invalid counts, effective URL + origin,
  exact duplicate ratio in memory, synthetic/default title detection).
- Pagination checks (mode, hasNextPage, next URL validity, self-link detection,
  page 1 vs page 2 ID/URL overlap).
- Search checks (query encoding, unresolved placeholder check, field quality,
  Home overlap, literal token relevance signal).
- Honest partial coverage reporting for unsupported CSS/JSONPath syntax or
  browser-backed/special adapters.
- Aggregate baseline load, compare (``--diff``), and atomic safe promotion
  (``--update-baseline``) keyed by source + stage + profile + cohort +
  configVersion + contractFingerprint.

Does NOT bypass or solve CAPTCHA, Cloudflare Turnstile, or anti-bot gates.
Does NOT edit config JSONs, manifest.json, SUPPORT-CONFIG.md, or GitHub issues.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
from typing import Any, Protocol, TextIO
import urllib.parse

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import canary_lib
import pinned_http

ROOT = SCRIPT_DIR.parent
MANIFEST_PATH = ROOT / "manifest.json"
CONFIG_DIR = ROOT / "config"

REPORT_SCHEMA_VERSION = 1
BASELINE_SCHEMA_VERSION = 1
ENGINE_VERSION = "1.1.0"

ALL_STAGES = ("home", "search", "pagination")
DEFAULT_SAMPLE_LIMIT = 12
MAX_SAMPLE_LIMIT = 50
DEFAULT_CONCURRENCY = 2
MAX_CONCURRENCY = 4
DEFAULT_HOST_INTERVAL = 2.0
DEFAULT_REQUEST_DEADLINE = 10.0
DEFAULT_SOURCE_BUDGET = 45.0
DEFAULT_MAX_REQUESTS = 12
DEFAULT_MAX_WIRE_BYTES = 5 * 1024 * 1024
DEFAULT_MAX_DECODED_BYTES = 5 * 1024 * 1024
DEFAULT_PROFILE = "default"
DEFAULT_COHORT = "local"

SYNTHETIC_TITLES = frozenset(
    {
        "unknown",
        "untitled",
        "n/a",
        "na",
        "none",
        "null",
        "loading",
        "loading...",
        "no title",
        "placeholder",
        "tbd",
        "-",
        "...",
    }
)

PLACEHOLDER_COVER_MARKERS = (
    "data:image/",
    "1x1",
    "spacer",
    "blank.gif",
    "blank.png",
    "placeholder",
    "no-image",
    "no_image",
    "noimage",
    "default-cover",
    "default_cover",
    "loading.gif",
    "loading.png",
)

UNSUPPORTED_CSS_PATTERNS = (
    re.compile(r":has\("),
    re.compile(r":is\("),
    re.compile(r":where\("),
    re.compile(r":nth-of-type\("),
    re.compile(r":nth-last-child\("),
    re.compile(r":first-of-type\b"),
    re.compile(r":last-of-type\b"),
    re.compile(r":empty\b"),
    re.compile(r"::(?:before|after)\b"),
)

UNSUPPORTED_JSONPATH_PATTERNS = (
    re.compile(r"\[\?\("),
    re.compile(r"\.\."),
    re.compile(r"\[\d*:\d*\]"),
    re.compile(r"\[[^\]]+,[^\]]+\]"),
)

TOKEN_RE = re.compile(r"[A-Za-z0-9]{3,}")
PLACEHOLDER_RE = re.compile(r"\{(\w+)\}")

HARD_FAIL_TRANSPORT_OUTCOMES = frozenset(
    {
        "invalid_url",
        "disallowed_host",
        "redirect_loop",
        "too_many_redirects",
    }
)
BLOCKED_TRANSPORT_OUTCOMES = frozenset(
    {
        "cf_challenge",
        "interstitial_challenge",
    }
)
INCONCLUSIVE_TRANSPORT_OUTCOMES = frozenset(
    {
        "timeout",
        "dns_or_conn_error",
        "rate_limited",
        "body_limit_exceeded",
        "decode_error",
    }
)


@dataclass(frozen=True)
class Limits:
    """Bounded safety and sampling limits for a validation run."""

    sample_limit: int = DEFAULT_SAMPLE_LIMIT
    max_concurrency: int = DEFAULT_CONCURRENCY
    host_interval_seconds: float = DEFAULT_HOST_INTERVAL
    request_deadline_seconds: float = DEFAULT_REQUEST_DEADLINE
    source_budget_seconds: float = DEFAULT_SOURCE_BUDGET
    max_requests: int = DEFAULT_MAX_REQUESTS
    max_wire_bytes: int = DEFAULT_MAX_WIRE_BYTES
    max_decoded_bytes: int = DEFAULT_MAX_DECODED_BYTES
    max_hops: int = 10
    profile: str = DEFAULT_PROFILE
    cohort: str = DEFAULT_COHORT

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "sampleLimit": self.sample_limit,
            "maxConcurrency": self.max_concurrency,
            "hostIntervalSeconds": self.host_interval_seconds,
            "requestDeadlineSeconds": self.request_deadline_seconds,
            "sourceBudgetSeconds": self.source_budget_seconds,
            "maxRequests": self.max_requests,
            "maxWireBytes": self.max_wire_bytes,
            "maxDecodedBytes": self.max_decoded_bytes,
            "profile": self.profile,
            "cohort": self.cohort,
        }


@dataclass(frozen=True)
class SourceSpec:
    """Loaded source config metadata and effective config body."""

    source_id: str
    bucket: str
    config_path: str
    config_version: str
    contract_fingerprint: str
    enabled: bool
    config: Mapping[str, Any]


@dataclass(frozen=True)
class ProbeStep:
    """Single planned stage probe for a source."""

    stage: str
    sample_key: str
    kind: str  # "html" | "api" | "none"
    url: str
    engine: str
    strategy: str
    allowed_hosts: tuple[str, ...]
    list_block: Mapping[str, Any] | None = None
    pagination_block: Mapping[str, Any] | None = None
    pagination_mode: str = ""
    skip_reason: str = ""
    explicit: bool = True
    headers: dict[str, str] = field(default_factory=dict)
    query_label: str = ""
    form: tuple[tuple[str, str], ...] | None = None


@dataclass(frozen=True)
class ProbePlan:
    """Planned probes for a single source."""

    source: SourceSpec
    steps: tuple[ProbeStep, ...]
    limits: Limits


@dataclass(frozen=True)
class TransportInfo:
    """Public, redacted transport summary for one stage."""

    code: int | None
    outcome: str
    effective_host: str | None
    hop_count: int
    latency_ms: int | None

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "outcome": self.outcome,
            "effectiveHost": self.effective_host,
            "hopCount": self.hop_count,
            "latencyMs": self.latency_ms,
        }


@dataclass(frozen=True)
class Finding:
    """Allowlisted, redacted finding emitted by stage evaluation."""

    code: str
    severity: str  # "error" | "warn" | "info"
    facts: dict[str, Any] = field(default_factory=dict)
    field: str | None = None

    def to_public_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "code": self.code,
            "severity": self.severity,
        }
        if self.field:
            out["field"] = self.field
        out["facts"] = _sanitize_facts(self.facts)
        return out


@dataclass
class ExtractionFacts:
    """Ephemeral in-memory extraction results (never serialized directly)."""

    stage: str
    sample_key: str
    engine: str
    strategy: str
    coverage: str
    transport: TransportInfo
    metrics: dict[str, Any] = field(default_factory=dict)
    findings: list[Finding] = field(default_factory=list)
    ephemeral_ids: list[str] = field(default_factory=list)
    ephemeral_urls: list[str] = field(default_factory=list)
    ephemeral_titles: list[str] = field(default_factory=list)
    ephemeral_next_url: str = ""
    ephemeral_page_url: str = ""
    ephemeral_query_token: str = ""
    raw_count: int = 0
    mapped_count: int = 0


@dataclass(frozen=True)
class StageReport:
    """Public allowlisted stage report."""

    name: str
    sample_key: str
    engine: str
    strategy: str
    coverage: str  # "complete" | "partial" | "none"
    verdict: str  # "pass" | "warn" | "fail" | "blocked" | "inconclusive" | "skipped"
    transport: TransportInfo
    metrics: dict[str, Any]
    findings: tuple[Finding, ...]

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "sampleKey": self.sample_key,
            "engine": self.engine,
            "strategy": self.strategy,
            "coverage": self.coverage,
            "verdict": self.verdict,
            "transport": self.transport.to_public_dict(),
            "metrics": _sanitize_facts(self.metrics),
            "findings": [f.to_public_dict() for f in self.findings],
        }


@dataclass(frozen=True)
class SourceReport:
    """Public allowlisted source report."""

    id: str
    bucket: str
    config_path: str
    config_version: str
    contract_fingerprint: str
    stages: tuple[StageReport, ...]

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "bucket": self.bucket,
            "configPath": self.config_path,
            "configVersion": self.config_version,
            "contractFingerprint": self.contract_fingerprint,
            "stages": [s.to_public_dict() for s in self.stages],
        }


@dataclass(frozen=True)
class DriftEntry:
    """Public drift entry comparing current report against a baseline."""

    source_id: str
    stage: str
    sample_key: str
    metric: str
    before: Any
    after: Any
    severity: str  # "error" | "warn" | "info"
    code: str

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "sourceId": self.source_id,
            "stage": self.stage,
            "sampleKey": self.sample_key,
            "metric": self.metric,
            "before": _sanitize_scalar(self.before),
            "after": _sanitize_scalar(self.after),
            "severity": self.severity,
            "code": self.code,
        }


@dataclass(frozen=True)
class Report:
    """Versioned validation report (``schemaVersion: 1``)."""

    schema_version: int
    generated_at: str
    mode: str  # "live" | "offline"
    limits: Limits
    sources: tuple[SourceReport, ...]
    drift: tuple[DriftEntry, ...] = ()
    sources_skipped: int = 0

    def to_public_dict(self) -> dict[str, Any]:
        verdicts: dict[str, int] = {
            "pass": 0,
            "warn": 0,
            "fail": 0,
            "blocked": 0,
            "inconclusive": 0,
            "skipped": 0,
        }
        coverages: dict[str, int] = {
            "complete": 0,
            "partial": 0,
            "none": 0,
        }
        stages_total = 0
        for src in self.sources:
            for st in src.stages:
                stages_total += 1
                verdicts[st.verdict] = verdicts.get(st.verdict, 0) + 1
                coverages[st.coverage] = coverages.get(st.coverage, 0) + 1
        return {
            "schemaVersion": self.schema_version,
            "generatedAt": self.generated_at,
            "mode": self.mode,
            "limits": self.limits.to_public_dict(),
            "summary": {
                "sourcesTotal": len(self.sources) + self.sources_skipped,
                "sourcesChecked": len(self.sources),
                "sourcesSkipped": self.sources_skipped,
                "stagesTotal": stages_total,
                "verdicts": verdicts,
                "coverages": coverages,
                "driftCount": len(self.drift),
            },
            "sources": [s.to_public_dict() for s in self.sources],
            "drift": [d.to_public_dict() for d in self.drift],
        }


@dataclass(frozen=True)
class Baseline:
    """Versioned aggregate baseline (no raw bodies/IDs/URLs/titles/queries)."""

    schema_version: int
    updated_at: str
    entries: dict[str, dict[str, Any]]

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "schemaVersion": self.schema_version,
            "updatedAt": self.updated_at,
            "entries": self.entries,
        }


class Fetcher(Protocol):
    """Protocol for executing a pinned HTTP request."""

    def __call__(
        self,
        req: pinned_http.RequestSpec,
        policy: pinned_http.FetchPolicy,
    ) -> pinned_http.FetchResult: ...


class StageExtractor(Protocol):
    """Protocol for extracting ephemeral facts from a stage response."""

    def extract(
        self,
        step: ProbeStep,
        response: pinned_http.FetchResult,
        source: SourceSpec,
        limits: Limits,
    ) -> ExtractionFacts: ...


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sanitize_scalar(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return round(value, 4) if math.isfinite(value) else None
    if isinstance(value, str):
        # Keep only short safe label-like strings without URLs/tokens.
        if len(value) > 80 or "://" in value or "?" in value or "&" in value:
            return "<redacted>"
        return value
    return "<redacted>"


def _sanitize_facts(mapping: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in mapping.items():
        if not isinstance(k, str):
            continue
        if isinstance(v, (bool, int, float, str)) or v is None:
            out[k] = _sanitize_scalar(v)
    return out


def compute_contract_fingerprint(cfg: Mapping[str, Any]) -> str:
    """Compute stable SHA-256 prefix over extraction-affecting config settings."""
    net = cfg.get("network")
    header_keys = []
    if isinstance(net, Mapping):
        hdrs = net.get("headers")
        if isinstance(hdrs, Mapping):
            header_keys = sorted(str(k).lower() for k in hdrs.keys())
    payload = {
        "engineVersion": ENGINE_VERSION,
        "version": str(cfg.get("version") or "0.0.0"),
        "baseUrl": str(cfg.get("baseUrl") or ""),
        "idType": str(cfg.get("idType") or ""),
        "features": cfg.get("features") if isinstance(cfg.get("features"), Mapping) else {},
        "scraper": cfg.get("scraper") if isinstance(cfg.get("scraper"), Mapping) else {},
        "api": cfg.get("api") if isinstance(cfg.get("api"), Mapping) else {},
        "headerKeys": header_keys,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


def _allowed_hosts_for_config(cfg: Mapping[str, Any]) -> tuple[str, ...]:
    hosts: list[str] = []
    for raw_url in (
        cfg.get("baseUrl"),
        (cfg.get("api") or {}).get("url") if isinstance(cfg.get("api"), Mapping) else None,
        (cfg.get("scraper") or {}).get("baseUrl") if isinstance(cfg.get("scraper"), Mapping) else None,
    ):
        if not isinstance(raw_url, str) or not raw_url.strip():
            continue
        try:
            parsed = urllib.parse.urlsplit(raw_url.strip())
            host = pinned_http.to_ascii_host(parsed.hostname)
        except (ValueError, UnicodeError):
            continue
        if host and host not in hosts:
            hosts.append(host)
    return tuple(hosts)


SAFE_CONFIG_HEADERS = frozenset(
    {
        "user-agent",
        "accept",
        "accept-language",
        "referer",
    }
)


# REST steps keep the historical JSON-inclusive Accept; HTML steps use the
# browser-like pinned_http.DEFAULT_ACCEPT because listing application/json
# makes some sites content-negotiate an escaped (\/, \uXXXX) HTML variant
# that no browser/app fetch would receive.
_API_ACCEPT = "text/html,application/json,application/xhtml+xml,*/*"


def _safe_config_headers(cfg: Mapping[str, Any], accept: str) -> dict[str, str]:
    """Build outbound safe headers using a positive allowlist only."""
    headers = {
        "User-Agent": pinned_http.DEFAULT_USER_AGENT,
        "Accept": accept,
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "identity",
    }
    net = cfg.get("network")
    if isinstance(net, Mapping):
        extra = net.get("headers")
        if isinstance(extra, Mapping):
            for key, value in extra.items():
                if not isinstance(key, str) or not isinstance(value, str):
                    continue
                low = key.lower()
                if low not in SAFE_CONFIG_HEADERS:
                    continue
                if low == "referer":
                    ok, _reason, _parsed = pinned_http.validate_url_syntax(value)
                    if not ok:
                        continue
                headers[key] = value
    return headers


def select_sources(
    root: Path,
    ids: tuple[str, ...] = (),
    langs: tuple[str, ...] = (),
) -> tuple[list[SourceSpec], int]:
    """Discover sources from manifest installableSources filtered conjunctively by id/lang."""
    id_set = {x.strip() for x in ids if x.strip()}
    lang_set = {x.strip() for x in langs if x.strip()}

    config_root = root / "config"
    candidates: list[tuple[str, Path]] = []
    manifest_file = root / "manifest.json"
    if manifest_file.is_file():
        try:
            manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            manifest = {}
        sources_list = manifest.get("installableSources") if isinstance(manifest, dict) else None
        if isinstance(sources_list, list):
            for entry in sources_list:
                if not isinstance(entry, dict):
                    continue
                rel = entry.get("url") or entry.get("configPath") or entry.get("path")
                if isinstance(rel, str) and rel.strip():
                    cfg_path = root / rel.strip().lstrip("/")
                    bucket = cfg_path.parent.name
                    if bucket == "new":
                        continue
                    candidates.append((bucket, cfg_path))
    elif config_root.is_dir():
        for cfg_path in sorted(config_root.glob("*/*-config.json")):
            bucket = cfg_path.parent.name
            if bucket == "new":
                continue
            candidates.append((bucket, cfg_path))

    selected: list[SourceSpec] = []
    skipped = 0
    seen_paths: set[Path] = set()

    for bucket, cfg_path in sorted(candidates, key=lambda item: (item[0], str(item[1]))):
        if cfg_path in seen_paths:
            continue
        seen_paths.add(cfg_path)
        if lang_set and bucket not in lang_set:
            continue
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            skipped += 1
            continue
        if not isinstance(cfg, dict):
            skipped += 1
            continue
        source_id = str(cfg.get("source") or cfg_path.stem.removesuffix("-config"))
        if id_set and source_id not in id_set:
            continue
        enabled = not (cfg.get("enabled") is False or cfg.get("disabled") is True)
        try:
            rel_path = str(cfg_path.relative_to(root)).replace(os.sep, "/")
        except ValueError:
            rel_path = str(cfg_path)
        selected.append(
            SourceSpec(
                source_id=source_id,
                bucket=bucket,
                config_path=rel_path,
                config_version=str(cfg.get("version") or "0.0.0"),
                contract_fingerprint=compute_contract_fingerprint(cfg),
                enabled=enabled,
                config=cfg,
            )
        )

    return selected, skipped


SUPPORTED_CSS_PSEUDOS = frozenset(
    {
        "not",
        "contains",
    }
)
CSS_PSEUDO_RE = re.compile(r"::?([a-zA-Z][\w-]*)")

ALLOWED_PAGINATION_MODES = frozenset(
    {
        "none",
        "next_link",
        "paged_route",
        "offset_pagination",
        "cursor_pagination",
    }
)

ALLOWED_METRIC_KEYS = frozenset(
    {
        "rawCount",
        "mappedCount",
        "discardedCount",
        "sampleCount",
        "validIdCount",
        "uniqueIdCount",
        "duplicateIdCount",
        "duplicateIdRatio",
        "uniqueUrlCount",
        "duplicateUrlCount",
        "missingIdCount",
        "invalidIdCount",
        "missingTitleCount",
        "syntheticTitleCount",
        "missingCoverCount",
        "placeholderCoverCount",
        "invalidCoverCount",
        "missingUrlCount",
        "invalidUrlCount",
        "extractedUrlCount",
        "derivedUrlCount",
        "sampleOnly",
        "totalCount",
        "offset",
        "limit",
        "hasNextPage",
        "page1RawCount",
        "page1UniqueIdCount",
        "page2RawCount",
        "page2MappedCount",
        "page2UniqueIdCount",
        "nextUrlValid",
        "nextIsSelfLink",
        "idOverlapCount",
        "idOverlapRatio",
        "urlOverlapCount",
        "urlOverlapRatio",
        "homeOverlapCount",
        "homeOverlapRatio",
        "tokenMatchCount",
        "tokenMatchRatio",
        "unresolvedPlaceholderCount",
        "plannedRequests",
        "paginationMode",
    }
)

def _has_unsupported_css(selector: str | None) -> bool:
    if not selector or not isinstance(selector, str):
        return False
    if any(pat.search(selector) for pat in UNSUPPORTED_CSS_PATTERNS):
        return True
    # Strip quoted attribute strings before checking pseudo-classes and brackets.
    stripped = re.sub(r'"[^"]*"|\'[^\']*\'', "", selector)
    if stripped.count("[") != stripped.count("]") or stripped.count("(") != stripped.count(")"):
        return True
    for m in CSS_PSEUDO_RE.finditer(stripped):
        full = m.group(0)
        name = m.group(1).lower()
        if full.startswith("::") or name not in SUPPORTED_CSS_PSEUDOS:
            # Skip colons inside attribute selectors like [data-x:y]
            start = m.start()
            prefix = stripped[:start]
            if prefix.count("[") > prefix.count("]"):
                continue
            return True
    return False


def _has_unsupported_jsonpath(path: str | None) -> bool:
    if not path or not isinstance(path, str):
        return False
    if any(pat.search(path) for pat in UNSUPPORTED_JSONPATH_PATTERNS):
        return True
    cleaned = path.strip()
    if cleaned.startswith("$"):
        cleaned = cleaned[1:]
    cleaned = cleaned.lstrip(".")
    parts = [p for p in cleaned.split(".") if p]
    for idx, part in enumerate(parts):
        if part == "*":
            return True
        if "[" in part or "]" in part:
            if not part.endswith("[*]") or part.count("[") != 1 or part.count("]") != 1:
                return True
            if idx != len(parts) - 1:
                return True
    return False


def _inspect_list_syntax_support(
    kind: str,
    list_block: Mapping[str, Any] | None,
) -> list[str]:
    """Return list of unsupported selector/strategy reasons for a list block."""
    reasons: list[str] = []
    if not isinstance(list_block, Mapping):
        return ["missing_list_block"]

    fields = list_block.get("fields")
    if not isinstance(fields, Mapping):
        reasons.append("missing_fields_block")
    else:
        for req_name in ("id", "title"):
            if not isinstance(fields.get(req_name), Mapping):
                reasons.append(f"missing_field_spec:{req_name}")

    if kind == "html":
        if list_block.get("scriptJson"):
            reasons.append("script_json_list_unsupported")
        container = list_block.get("container")
        if not isinstance(container, str) or not container.strip():
            reasons.append("missing_container_css")
        elif _has_unsupported_css(container):
            reasons.append("unsupported_container_css")
        if isinstance(fields, Mapping):
            for fname in ("id", "title", "coverUrl", "url"):
                spec = fields.get(fname)
                if isinstance(spec, Mapping):
                    sel = spec.get("selector")
                    if _has_unsupported_css(sel if isinstance(sel, str) else None):
                        reasons.append(f"unsupported_field_css:{fname}")
        pagination = list_block.get("pagination")
        if isinstance(pagination, Mapping):
            nxt = pagination.get("next")
            if _has_unsupported_css(nxt if isinstance(nxt, str) else None):
                reasons.append("unsupported_pagination_css")
    elif kind == "api":
        items_path = list_block.get("items")
        if not isinstance(items_path, str) or not items_path.strip():
            reasons.append("missing_items_jsonpath")
        elif _has_unsupported_jsonpath(items_path):
            reasons.append("unsupported_items_jsonpath")
        if isinstance(fields, Mapping):
            for fname in ("id", "title", "coverUrl", "url"):
                spec = fields.get(fname)
                if isinstance(spec, Mapping):
                    ftype = spec.get("type")
                    if ftype == "coverBuilder":
                        reasons.append("unsupported_field_type:coverBuilder")
                    if spec.get("composeWith"):
                        reasons.append(f"unsupported_compose_with:{fname}")
                    sel = spec.get("selector")
                    if _has_unsupported_jsonpath(sel if isinstance(sel, str) else None):
                        reasons.append(f"unsupported_field_jsonpath:{fname}")
    return reasons


def _detect_pagination_mode(
    kind: str,
    cfg: Mapping[str, Any],
    list_block: Mapping[str, Any] | None,
) -> tuple[str, Mapping[str, Any] | None]:
    pag = list_block.get("pagination") if isinstance(list_block, Mapping) else None
    pag_map = pag if isinstance(pag, Mapping) else None
    if kind == "api":
        if pag_map and pag_map.get("offsetMode"):
            return "offset_pagination", pag_map
        if pag_map and (pag_map.get("cursor") or pag_map.get("nextCursor")):
            return "cursor_pagination", pag_map
        ep = canary_lib.api_endpoint(dict(cfg), "latest", "allGalleries", "browse")
        if "{offset}" in ep:
            return "offset_pagination", pag_map
        if "{page}" in ep:
            return "paged_route", pag_map
        return "none", pag_map
    if pag_map and pag_map.get("next"):
        return "next_link", pag_map
    if canary_lib.pattern_url(dict(cfg), "homePage"):
        return "paged_route", pag_map
    home_url = canary_lib.pattern_url(dict(cfg), "home")
    if "{page}" in home_url:
        return "paged_route", pag_map
    return "none", pag_map


def _is_post_route(cfg: Mapping[str, Any], name: str) -> bool:
    entry = canary_lib.url_patterns(dict(cfg)).get(name)
    return isinstance(entry, Mapping) and str(entry.get("method") or "").lower() == "post"


def _route_form_pairs(
    cfg: Mapping[str, Any], name: str
) -> tuple[tuple[str, str], ...] | None:
    """Return urlencoded POST form pairs for a route, or None if not a POST form route."""
    if not _is_post_route(cfg, name):
        return None
    entry = canary_lib.url_patterns(dict(cfg)).get(name)
    if not isinstance(entry, Mapping):
        return None
    form = entry.get("form")
    if not isinstance(form, Mapping) or not form:
        return None
    pairs: list[tuple[str, str]] = []
    for key, value in form.items():
        if not isinstance(key, str) or isinstance(value, bool) or not isinstance(value, (str, int)):
            return None
        pairs.append((key, str(value)))
    return tuple(pairs)


def _encode_form(
    form: tuple[tuple[str, str], ...], values: Mapping[str, Any]
) -> bytes | None:
    """Substitute placeholders into form values; None if any placeholder remains."""
    encoded: list[tuple[str, str]] = []
    for key, value in form:
        substituted = canary_lib.substitute(value, dict(values))
        if canary_lib.unresolved_placeholders(substituted):
            return None
        encoded.append((key, substituted))
    return urllib.parse.urlencode(encoded).encode("utf-8")


def _step_request(
    step: ProbeStep,
    url: str | None = None,
    page: int = 1,
) -> pinned_http.RequestSpec:
    """Build the transport request for a step, honoring a POST form when present."""
    headers = dict(step.headers)
    body: bytes | None = None
    method = "GET"
    if step.form is not None:
        body = _encode_form(step.form, {"page": page})
        if body is None:
            raise ValueError(f"unbuildable POST form on step {step.stage!r}")
        method = "POST"
        headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
    return pinned_http.RequestSpec(
        method=method,
        url=url or step.url,
        headers=headers,
        body=body,
        allowed_hosts=step.allowed_hosts,
    )


def _skip_reason(step: ProbeStep, fallback: str) -> str:
    return step.skip_reason if step.skip_reason == "unsupported_post_form" else fallback


def _post_page2_route(
    cfg: Mapping[str, Any], name: str
) -> tuple[str | None, tuple[tuple[str, str], ...] | None, bool]:
    """Resolve page 2 (URL + form) from one selected POST route.

    Returns (url, pairs, unsupported): (None, None, False) when the route is
    not a POST route; (None, None, True) when it is POST but cannot serve
    page 2 (invalid form, templated URL with unresolved placeholders, or
    unencodable form); otherwise the substituted absolute URL and pairs.
    A static form (no {page} placeholder) is buildable and resolves here;
    identical-body detection downstream reports it as a self-link.
    """
    if not _is_post_route(cfg, name):
        return (None, None, False)
    cfg_dict = dict(cfg)
    pairs = _route_form_pairs(cfg, name)
    url_pat = canary_lib.pattern_url(cfg_dict, name)
    url = (
        canary_lib.absolute_url(cfg_dict, canary_lib.substitute(url_pat, {"page": 2}))
        if url_pat
        else ""
    )
    if (
        pairs is None
        or not url
        or canary_lib.unresolved_placeholders(url)
        or _encode_form(pairs, {"page": 2}) is None
    ):
        return (None, None, True)
    if name == "home" and "{page}" not in url_pat and not any(
        "{page}" in value for _, value in pairs
    ):
        # Home doubles as its own page-2 route only when it can advance;
        # a static home form with no paging token invented no candidate.
        return (None, None, False)
    return (url, pairs, False)


def _skipped_none_step(
    stage: str,
    sample_key: str,
    allowed_hosts: tuple[str, ...],
    skip_reason: str,
    query_label: str = "",
) -> ProbeStep:
    return ProbeStep(
        stage=stage,
        sample_key=sample_key,
        kind="none",
        url="",
        engine="none",
        strategy="unsupported",
        allowed_hosts=allowed_hosts,
        skip_reason=skip_reason,
        query_label=query_label,
    )


def _build_home_step(cfg: Mapping[str, Any], allowed_hosts: tuple[str, ...]) -> ProbeStep:
    cfg_dict = dict(cfg)
    kind, target = canary_lib.home_target(cfg_dict)
    headers = _safe_config_headers(
        cfg, pinned_http.DEFAULT_ACCEPT if kind == "html" else _API_ACCEPT)
    if kind == "html":
        form_pairs = _route_form_pairs(cfg, "home")
        if _is_post_route(cfg, "home") and (
            form_pairs is None or _encode_form(form_pairs, {"page": 1}) is None
        ):
            return _skipped_none_step("home", "default", allowed_hosts, "unsupported_post_form")
        list_block = canary_lib.resolve_list_block(cfg_dict, "home")
        pag_mode, pag_block = _detect_pagination_mode("html", cfg, list_block)
        strategy = "script_json" if isinstance(list_block, Mapping) and list_block.get("scriptJson") else "dom_list"
        return ProbeStep(
            stage="home",
            sample_key="default",
            kind="html",
            url=target,
            engine="python_css",
            strategy=strategy,
            allowed_hosts=allowed_hosts,
            list_block=list_block if isinstance(list_block, Mapping) else None,
            pagination_block=pag_block,
            pagination_mode=pag_mode,
            headers=headers,
            form=form_pairs,
        )
    if kind == "api":
        api_list = (cfg.get("api") or {}).get("list") if isinstance(cfg.get("api"), Mapping) else None
        pag_mode, pag_block = _detect_pagination_mode("api", cfg, api_list if isinstance(api_list, Mapping) else None)
        return ProbeStep(
            stage="home",
            sample_key="default",
            kind="api",
            url=target,
            engine="python_json",
            strategy="rest_list",
            allowed_hosts=allowed_hosts,
            list_block=api_list if isinstance(api_list, Mapping) else None,
            pagination_block=pag_block,
            pagination_mode=pag_mode,
            headers=headers,
        )
    return ProbeStep(
        stage="home",
        sample_key="default",
        kind="none",
        url="",
        engine="none",
        strategy="unsupported",
        allowed_hosts=allowed_hosts,
        skip_reason=target or "no home route",
    )


def _build_search_step(
    cfg: Mapping[str, Any],
    query: str,
    query_label: str,
    allowed_hosts: tuple[str, ...],
) -> ProbeStep:
    cfg_dict = dict(cfg)
    encoded = urllib.parse.quote_plus(query)
    raw_pattern = canary_lib.pattern_url(cfg_dict, "search")
    headers = _safe_config_headers(
        cfg, pinned_http.DEFAULT_ACCEPT if raw_pattern else _API_ACCEPT)
    if raw_pattern:
        url = canary_lib.absolute_url(
            cfg_dict,
            canary_lib.substitute(raw_pattern, {"query": encoded, "q": encoded, "page": 1}),
        )
        form_pairs = _route_form_pairs(cfg, "search")
        if _is_post_route(cfg, "search"):
            baked = (
                tuple(
                    (key, canary_lib.substitute(value, {"query": query, "q": query}))
                    for key, value in form_pairs
                )
                if form_pairs is not None
                else None
            )
            if baked is None or _encode_form(baked, {"page": 1}) is None:
                return _skipped_none_step(
                    "search", query_label, allowed_hosts, "unsupported_post_form", query_label
                )
            form_pairs = baked
        list_block = canary_lib.resolve_list_block(cfg_dict, "search")
        return ProbeStep(
            stage="search",
            sample_key=query_label,
            kind="html",
            url=url,
            engine="python_css",
            strategy="dom_list",
            allowed_hosts=allowed_hosts,
            list_block=list_block if isinstance(list_block, Mapping) else None,
            headers=headers,
            query_label=query_label,
            form=form_pairs,
        )
    raw_ep = canary_lib.api_endpoint(cfg_dict, "search")
    if raw_ep:
        base = ((cfg.get("api") or {}).get("url") if isinstance(cfg.get("api"), Mapping) else None) or str(
            cfg.get("baseUrl") or ""
        )
        url = base.rstrip("/") + "/" + canary_lib.substitute(
            raw_ep,
            {"query": encoded, "q": encoded, "page": 1, "offset": 0},
        ).lstrip("/")
        api_list = (cfg.get("api") or {}).get("list") if isinstance(cfg.get("api"), Mapping) else None
        return ProbeStep(
            stage="search",
            sample_key=query_label,
            kind="api",
            url=url,
            engine="python_json",
            strategy="rest_list",
            allowed_hosts=allowed_hosts,
            list_block=api_list if isinstance(api_list, Mapping) else None,
            headers=headers,
            query_label=query_label,
        )
    return ProbeStep(
        stage="search",
        sample_key=query_label,
        kind="none",
        url="",
        engine="none",
        strategy="unsupported",
        allowed_hosts=allowed_hosts,
        skip_reason="no_search_route",
        query_label=query_label,
    )


def plan_probes(
    source: SourceSpec,
    stages: tuple[str, ...],
    limits: Limits,
) -> ProbePlan:
    """Build probe plan for a single source."""
    allowed_hosts = _allowed_hosts_for_config(source.config)
    steps: list[ProbeStep] = []
    stage_set = set(stages)

    # Home is always needed if home, pagination, or search is requested.
    home_explicit = "home" in stage_set
    if home_explicit or "pagination" in stage_set or "search" in stage_set:
        base_home = _build_home_step(source.config, allowed_hosts)
        steps.append(
            ProbeStep(
                stage=base_home.stage,
                sample_key=base_home.sample_key,
                kind=base_home.kind,
                url=base_home.url,
                engine=base_home.engine,
                strategy=base_home.strategy,
                allowed_hosts=base_home.allowed_hosts,
                list_block=base_home.list_block,
                pagination_block=base_home.pagination_block,
                pagination_mode=base_home.pagination_mode,
                skip_reason=base_home.skip_reason,
                explicit=home_explicit,
                headers=base_home.headers,
                form=base_home.form,
            )
        )

    if "pagination" in stage_set:
        home_step = steps[0]
        pag_mode = home_step.pagination_mode or "none"
        steps.append(
            ProbeStep(
                stage="pagination",
                sample_key="page-2",
                kind=home_step.kind,
                url="",  # resolved dynamically from page 1 facts
                engine=home_step.engine,
                strategy=pag_mode if pag_mode != "none" else "unsupported",
                allowed_hosts=allowed_hosts,
                list_block=home_step.list_block,
                pagination_block=home_step.pagination_block,
                pagination_mode=pag_mode,
                headers=home_step.headers,
                explicit=True,
            )
        )

    if "search" in stage_set:
        default_query = canary_lib.SEARCH_QUERIES[0]
        steps.append(
            _build_search_step(source.config, default_query, "query-curated", allowed_hosts)
        )

    return ProbePlan(source=source, steps=tuple(steps), limits=limits)


def _is_placeholder_cover(url: str) -> bool:
    low = (url or "").strip().lower()
    if not low:
        return False
    return any(marker in low for marker in PLACEHOLDER_COVER_MARKERS)


def _is_synthetic_title(title: str) -> bool:
    low = " ".join((title or "").strip().lower().split())
    return bool(low) and low in SYNTHETIC_TITLES


def _is_valid_http_url(url: str) -> bool:
    if not url or not isinstance(url, str):
        return False
    if PLACEHOLDER_RE.search(url):
        return False
    ok, _reason, _parsed = pinned_http.validate_url_syntax(url)
    return ok


def _derive_detail_url(cfg: Mapping[str, Any], item_id: str) -> str:
    if not item_id:
        return ""
    kind, target = canary_lib.detail_target(dict(cfg), item_id)
    if kind in ("html", "api") and target:
        return target
    return ""


def _resolve_field_url(raw_url: str, base_url: str) -> str:
    clean = (raw_url or "").strip()
    if not clean:
        return ""
    if clean.startswith(("http://", "https://")):
        return clean
    if base_url:
        try:
            return urllib.parse.urljoin(base_url, clean)
        except ValueError:
            return clean
    return clean


def _extract_title_from_json(raw_title: Any) -> str:
    if isinstance(raw_title, str):
        return " ".join(raw_title.split())
    if isinstance(raw_title, Mapping):
        for lang_key in ("en", "ja-ro", "ja", "id"):
            val = raw_title.get(lang_key)
            if isinstance(val, str) and val.strip():
                return " ".join(val.split())
        for val in raw_title.values():
            if isinstance(val, str) and val.strip():
                return " ".join(val.split())
    return ""


def _transport_from_result(res: pinned_http.FetchResult) -> TransportInfo:
    eff_host: str | None = None
    if res.effective_url:
        try:
            parsed = urllib.parse.urlsplit(res.effective_url)
            eff_host = pinned_http.to_ascii_host(parsed.hostname) or None
        except (ValueError, UnicodeError):
            eff_host = None
    return TransportInfo(
        code=res.status,
        outcome=res.outcome,
        effective_host=eff_host,
        hop_count=max(0, len(res.hops) - 1) if res.hops else 0,
        latency_ms=res.elapsed_ms,
    )


def _derive_query_token(titles: Sequence[str]) -> str | None:
    for title in titles:
        if _is_synthetic_title(title):
            continue
        for match in TOKEN_RE.findall(title):
            if len(match) >= 4:
                return match.lower()
    return None


def _build_page2_url(
    cfg: Mapping[str, Any],
    kind: str,
    page1_url: str,
    pag_mode: str,
    pag_block: Mapping[str, Any] | None,
    extracted_next_url: str,
) -> str:
    if extracted_next_url:
        return _resolve_field_url(extracted_next_url, page1_url)
    cfg_dict = dict(cfg)
    if kind == "api":
        ep = canary_lib.api_endpoint(cfg_dict, "latest", "allGalleries", "browse")
        if ep:
            base = ((cfg.get("api") or {}).get("url") if isinstance(cfg.get("api"), Mapping) else None) or str(
                cfg.get("baseUrl") or ""
            )
            page_size = 20
            if isinstance(pag_block, Mapping) and isinstance(pag_block.get("pageSize"), int):
                page_size = max(1, int(pag_block["pageSize"]))
            if pag_mode == "offset_pagination" and "{offset}" in ep:
                return base.rstrip("/") + "/" + canary_lib.substitute(
                    ep, {"page": 2, "offset": page_size, "query": ""}
                ).lstrip("/")
            if "{page}" in ep:
                return base.rstrip("/") + "/" + canary_lib.substitute(
                    ep, {"page": 2, "offset": page_size, "query": ""}
                ).lstrip("/")
    else:
        patterns = canary_lib.url_patterns(cfg_dict)
        sel = patterns.get("homePage") if "homePage" in patterns else patterns.get("home")
        sel_url = sel.get("url") if isinstance(sel, Mapping) else sel if isinstance(sel, str) else ""
        if sel_url and "{page}" in sel_url:
            return canary_lib.absolute_url(cfg_dict, canary_lib.substitute(sel_url, {"page": 2}))
    return ""


class DefaultStageExtractor:
    """Stdlib CSS/JSONPath extractor reusing ``canary_lib`` helpers."""

    def extract(
        self,
        step: ProbeStep,
        response: pinned_http.FetchResult,
        source: SourceSpec,
        limits: Limits,
    ) -> ExtractionFacts:
        transport = _transport_from_result(response)
        findings: list[Finding] = []
        metrics: dict[str, Any] = {}

        if response.outcome != "ok":
            return ExtractionFacts(
                stage=step.stage,
                sample_key=step.sample_key,
                engine=step.engine,
                strategy=step.strategy,
                coverage="none",
                transport=transport,
                metrics=metrics,
                findings=[
                    Finding(
                        code=f"transport_{response.outcome}",
                        severity="error" if response.outcome in HARD_FAIL_TRANSPORT_OUTCOMES else "warn",
                        facts={"outcome": response.outcome},
                    )
                ],
                ephemeral_page_url=response.effective_url,
            )

        cov_notes = canary_lib.coverage_notes(dict(source.config))
        syntax_gaps = _inspect_list_syntax_support(step.kind, step.list_block)
        coverage = "complete"
        if cov_notes or syntax_gaps:
            coverage = "partial"
            for gap in syntax_gaps:
                findings.append(
                    Finding(
                        code="unsupported_selector_syntax",
                        severity="info",
                        facts={"reason": gap},
                    )
                )
            if cov_notes:
                findings.append(
                    Finding(
                        code="adapter_coverage_gap",
                        severity="info",
                        facts={"gapCount": len(cov_notes)},
                    )
                )

        if step.kind == "html":
            return self._extract_html(step, response, source, limits, transport, coverage, findings)
        if step.kind == "api":
            return self._extract_api(step, response, source, limits, transport, coverage, findings)

        return ExtractionFacts(
            stage=step.stage,
            sample_key=step.sample_key,
            engine="none",
            strategy="unsupported",
            coverage="none",
            transport=transport,
            findings=[Finding(code="unsupported_stage_kind", severity="info")],
        )

    def _extract_html(
        self,
        step: ProbeStep,
        response: pinned_http.FetchResult,
        source: SourceSpec,
        limits: Limits,
        transport: TransportInfo,
        coverage: str,
        findings: list[Finding],
    ) -> ExtractionFacts:
        list_block = step.list_block or {}
        container = list_block.get("container")
        fields = list_block.get("fields") if isinstance(list_block.get("fields"), Mapping) else {}
        root = canary_lib.parse_html(response.text)
        nodes = canary_lib.select(root, container) if isinstance(container, str) and container else []

        raw_count = len(nodes)
        mapped_count = 0
        sample_nodes = nodes[: limits.sample_limit]
        sample_count = len(sample_nodes)

        all_ids: list[str] = []
        all_urls: list[str] = []
        sample_titles: list[str] = []

        missing_id = 0
        invalid_id = 0
        missing_title = 0
        synthetic_title = 0
        missing_cover = 0
        placeholder_cover = 0
        invalid_cover = 0
        missing_url = 0
        invalid_url = 0
        extracted_url_origin = 0
        derived_url_origin = 0

        id_spec = fields.get("id") if isinstance(fields.get("id"), Mapping) else {}
        title_spec = fields.get("title") if isinstance(fields.get("title"), Mapping) else {}
        cover_spec = fields.get("coverUrl") if isinstance(fields.get("coverUrl"), Mapping) else {}
        url_spec = fields.get("url") if isinstance(fields.get("url"), Mapping) else {}

        for idx, node in enumerate(nodes):
            item_id = canary_lib.field_value(node, dict(id_spec)) if id_spec else ""
            raw_title = canary_lib.field_value(node, dict(title_spec)) if title_spec else ""
            raw_cover = canary_lib.field_value(node, dict(cover_spec)) if cover_spec else ""
            raw_url = canary_lib.field_value(node, dict(url_spec)) if url_spec else ""

            if item_id or raw_title or raw_cover or raw_url:
                mapped_count += 1

            eff_url = ""
            url_origin = "missing"
            if raw_url:
                eff_url = _resolve_field_url(raw_url, response.effective_url)
                url_origin = "extracted"
            elif item_id:
                derived = _derive_detail_url(source.config, item_id)
                if derived:
                    eff_url = derived
                    url_origin = "derived"

            if item_id and not PLACEHOLDER_RE.search(item_id):
                all_ids.append(item_id)
            if eff_url and _is_valid_http_url(eff_url):
                all_urls.append(pinned_http.canonical_request_key(eff_url))

            if idx < sample_count:
                if not item_id:
                    missing_id += 1
                elif PLACEHOLDER_RE.search(item_id):
                    invalid_id += 1

                if not raw_title:
                    missing_title += 1
                elif _is_synthetic_title(raw_title):
                    synthetic_title += 1
                else:
                    sample_titles.append(raw_title)

                if not raw_cover:
                    missing_cover += 1
                elif _is_placeholder_cover(raw_cover):
                    placeholder_cover += 1
                else:
                    resolved_cover = _resolve_field_url(raw_cover, response.effective_url)
                    if not _is_valid_http_url(resolved_cover):
                        invalid_cover += 1

                if url_origin == "missing":
                    missing_url += 1
                else:
                    if url_origin == "extracted":
                        extracted_url_origin += 1
                    else:
                        derived_url_origin += 1
                    if not _is_valid_http_url(eff_url):
                        invalid_url += 1

        valid_id_count = len(all_ids)
        unique_id_count = len(set(all_ids))
        dup_id_count = valid_id_count - unique_id_count
        dup_id_ratio = round(dup_id_count / valid_id_count, 4) if valid_id_count else 0.0

        valid_url_count = len(all_urls)
        unique_url_count = len(set(all_urls))
        dup_url_count = valid_url_count - unique_url_count

        next_url = ""
        pag_block = step.pagination_block or {}
        next_sel = pag_block.get("next") if isinstance(pag_block, Mapping) else None
        if isinstance(next_sel, str) and next_sel.strip():
            next_nodes = canary_lib.select(root, next_sel)
            if next_nodes:
                href = (next_nodes[0].attrs.get("href") or "").strip()
                if href:
                    next_url = _resolve_field_url(href, response.effective_url)

        metrics = {
            "rawCount": raw_count,
            "mappedCount": mapped_count,
            "discardedCount": max(0, raw_count - mapped_count),
            "sampleCount": sample_count,
            "validIdCount": valid_id_count,
            "uniqueIdCount": unique_id_count,
            "duplicateIdCount": dup_id_count,
            "duplicateIdRatio": dup_id_ratio,
            "uniqueUrlCount": unique_url_count,
            "duplicateUrlCount": dup_url_count,
            "missingIdCount": missing_id,
            "invalidIdCount": invalid_id,
            "missingTitleCount": missing_title,
            "syntheticTitleCount": synthetic_title,
            "missingCoverCount": missing_cover,
            "placeholderCoverCount": placeholder_cover,
            "invalidCoverCount": invalid_cover,
            "missingUrlCount": missing_url,
            "invalidUrlCount": invalid_url,
            "extractedUrlCount": extracted_url_origin,
            "derivedUrlCount": derived_url_origin,
            "sampleOnly": raw_count > sample_count,
        }
        if step.pagination_mode and step.pagination_mode != "none":
            metrics["paginationMode"] = step.pagination_mode
            metrics["hasNextPage"] = bool(next_url or step.pagination_mode == "paged_route")

        return ExtractionFacts(
            stage=step.stage,
            sample_key=step.sample_key,
            engine=step.engine,
            strategy=step.strategy,
            coverage=coverage,
            transport=transport,
            metrics=metrics,
            findings=findings,
            ephemeral_ids=all_ids,
            ephemeral_urls=all_urls,
            ephemeral_titles=sample_titles,
            ephemeral_next_url=next_url,
            ephemeral_page_url=response.effective_url,
            raw_count=raw_count,
            mapped_count=mapped_count,
        )

    def _extract_api(
        self,
        step: ProbeStep,
        response: pinned_http.FetchResult,
        source: SourceSpec,
        limits: Limits,
        transport: TransportInfo,
        coverage: str,
        findings: list[Finding],
    ) -> ExtractionFacts:
        try:
            payload = json.loads(response.text)
        except json.JSONDecodeError:
            # 200 OK HTML on an API endpoint is a real contract failure.
            return ExtractionFacts(
                stage=step.stage,
                sample_key=step.sample_key,
                engine=step.engine,
                strategy=step.strategy,
                coverage=coverage,
                transport=transport,
                metrics={"rawCount": 0, "mappedCount": 0},
                findings=findings
                + [
                    Finding(
                        code="invalid_json_payload",
                        severity="error",
                        facts={"httpStatus": response.status},
                    )
                ],
                ephemeral_page_url=response.effective_url,
            )

        list_block = step.list_block or {}
        items_path = list_block.get("items")
        fields = list_block.get("fields") if isinstance(list_block.get("fields"), Mapping) else {}
        items = canary_lib.jlist(payload, items_path) if isinstance(items_path, str) else []
        if not isinstance(items, list):
            items = []

        raw_count = len(items)
        mapped_count = 0
        sample_count = min(raw_count, limits.sample_limit)

        all_ids: list[str] = []
        all_urls: list[str] = []
        sample_titles: list[str] = []

        missing_id = 0
        invalid_id = 0
        missing_title = 0
        synthetic_title = 0
        missing_cover = 0
        placeholder_cover = 0
        invalid_cover = 0
        missing_url = 0
        invalid_url = 0
        extracted_url_origin = 0
        derived_url_origin = 0

        id_spec = fields.get("id") if isinstance(fields.get("id"), Mapping) else {}
        title_spec = fields.get("title") if isinstance(fields.get("title"), Mapping) else {}
        cover_spec = fields.get("coverUrl") if isinstance(fields.get("coverUrl"), Mapping) else {}
        url_spec = fields.get("url") if isinstance(fields.get("url"), Mapping) else {}

        cover_unsupported = cover_spec.get("type") == "coverBuilder"

        for idx, item in enumerate(items):
            if not isinstance(item, Mapping):
                continue
            item_d = dict(item)
            raw_id = canary_lib.jget(item_d, id_spec.get("selector")) if id_spec.get("selector") else None
            item_id = str(raw_id).strip() if raw_id is not None else ""
            raw_title_val = (
                canary_lib.jget(item_d, title_spec.get("selector")) if title_spec.get("selector") else None
            )
            raw_title = _extract_title_from_json(raw_title_val)
            raw_cover_val = (
                canary_lib.jget(item_d, cover_spec.get("selector"))
                if (not cover_unsupported and cover_spec.get("selector"))
                else None
            )
            raw_cover = str(raw_cover_val).strip() if isinstance(raw_cover_val, str) else ""
            raw_url_val = canary_lib.jget(item_d, url_spec.get("selector")) if url_spec.get("selector") else None
            raw_url = str(raw_url_val).strip() if isinstance(raw_url_val, str) else ""

            if item_id or raw_title or raw_cover or raw_url:
                mapped_count += 1

            eff_url = ""
            url_origin = "missing"
            if raw_url:
                eff_url = _resolve_field_url(raw_url, response.effective_url)
                url_origin = "extracted"
            elif item_id:
                derived = _derive_detail_url(source.config, item_id)
                if derived:
                    eff_url = derived
                    url_origin = "derived"

            if item_id and not PLACEHOLDER_RE.search(item_id):
                all_ids.append(item_id)
            if eff_url and _is_valid_http_url(eff_url):
                all_urls.append(pinned_http.canonical_request_key(eff_url))

            if idx < sample_count:
                if not item_id:
                    missing_id += 1
                elif PLACEHOLDER_RE.search(item_id):
                    invalid_id += 1

                if not raw_title:
                    missing_title += 1
                elif _is_synthetic_title(raw_title):
                    synthetic_title += 1
                else:
                    sample_titles.append(raw_title)

                if not cover_unsupported:
                    if not raw_cover:
                        missing_cover += 1
                    elif _is_placeholder_cover(raw_cover):
                        placeholder_cover += 1
                    else:
                        resolved_cover = _resolve_field_url(raw_cover, response.effective_url)
                        if not _is_valid_http_url(resolved_cover):
                            invalid_cover += 1

                if url_origin == "missing":
                    missing_url += 1
                else:
                    if url_origin == "extracted":
                        extracted_url_origin += 1
                    else:
                        derived_url_origin += 1
                    if not _is_valid_http_url(eff_url):
                        invalid_url += 1

        valid_id_count = len(all_ids)
        unique_id_count = len(set(all_ids))
        dup_id_count = valid_id_count - unique_id_count
        dup_id_ratio = round(dup_id_count / valid_id_count, 4) if valid_id_count else 0.0

        valid_url_count = len(all_urls)
        unique_url_count = len(set(all_urls))
        dup_url_count = valid_url_count - unique_url_count

        metrics: dict[str, Any] = {
            "rawCount": raw_count,
            "mappedCount": mapped_count,
            "discardedCount": max(0, raw_count - mapped_count),
            "sampleCount": sample_count,
            "validIdCount": valid_id_count,
            "uniqueIdCount": unique_id_count,
            "duplicateIdCount": dup_id_count,
            "duplicateIdRatio": dup_id_ratio,
            "uniqueUrlCount": unique_url_count,
            "duplicateUrlCount": dup_url_count,
            "missingIdCount": missing_id,
            "invalidIdCount": invalid_id,
            "missingTitleCount": missing_title,
            "syntheticTitleCount": synthetic_title,
            "missingUrlCount": missing_url,
            "invalidUrlCount": invalid_url,
            "extractedUrlCount": extracted_url_origin,
            "derivedUrlCount": derived_url_origin,
            "sampleOnly": raw_count > sample_count,
        }
        if not cover_unsupported:
            metrics["missingCoverCount"] = missing_cover
            metrics["placeholderCoverCount"] = placeholder_cover
            metrics["invalidCoverCount"] = invalid_cover

        pag_block = step.pagination_block or {}
        if isinstance(pag_block, Mapping) and isinstance(payload, Mapping):
            total_spec = pag_block.get("total")
            total_path = total_spec.get("path") if isinstance(total_spec, Mapping) else None
            total_val = canary_lib.jget(dict(payload), total_path) if isinstance(total_path, str) else None
            if isinstance(total_val, int):
                metrics["totalCount"] = total_val
            offset_spec = pag_block.get("offset")
            offset_path = offset_spec.get("path") if isinstance(offset_spec, Mapping) else None
            offset_val = canary_lib.jget(dict(payload), offset_path) if isinstance(offset_path, str) else None
            if isinstance(offset_val, int):
                metrics["offset"] = offset_val
            limit_spec = pag_block.get("limit")
            limit_path = limit_spec.get("path") if isinstance(limit_spec, Mapping) else None
            limit_val = canary_lib.jget(dict(payload), limit_path) if isinstance(limit_path, str) else None
            if isinstance(limit_val, int):
                metrics["limit"] = limit_val
            if step.pagination_mode == "offset_pagination":
                metrics["paginationMode"] = "offset_pagination"
                if isinstance(total_val, int) and isinstance(offset_val, int) and isinstance(limit_val, int):
                    metrics["hasNextPage"] = (offset_val + limit_val) < total_val
                else:
                    metrics["hasNextPage"] = raw_count > 0
            elif step.pagination_mode == "paged_route":
                metrics["paginationMode"] = "paged_route"
                metrics["hasNextPage"] = raw_count > 0

        return ExtractionFacts(
            stage=step.stage,
            sample_key=step.sample_key,
            engine=step.engine,
            strategy=step.strategy,
            coverage=coverage,
            transport=transport,
            metrics=metrics,
            findings=findings,
            ephemeral_ids=all_ids,
            ephemeral_urls=all_urls,
            ephemeral_titles=sample_titles,
            ephemeral_page_url=response.effective_url,
            raw_count=raw_count,
            mapped_count=mapped_count,
        )


def evaluate(
    stage: str,
    facts: ExtractionFacts,
    *,
    home_facts: ExtractionFacts | None = None,
) -> StageReport:
    """Evaluate extracted facts into a redacted StageReport with verdict."""
    findings = list(facts.findings)
    metrics = dict(facts.metrics)
    outcome = facts.transport.outcome

    if outcome == "skipped":
        return StageReport(
            name=stage,
            sample_key=facts.sample_key,
            engine=facts.engine,
            strategy=facts.strategy,
            coverage=facts.coverage,
            verdict="skipped",
            transport=facts.transport,
            metrics=metrics,
            findings=tuple(findings),
        )

    if outcome in BLOCKED_TRANSPORT_OUTCOMES:
        return StageReport(
            name=stage,
            sample_key=facts.sample_key,
            engine=facts.engine,
            strategy=facts.strategy,
            coverage="none",
            verdict="blocked",
            transport=facts.transport,
            metrics=metrics,
            findings=tuple(findings),
        )

    if outcome in HARD_FAIL_TRANSPORT_OUTCOMES:
        return StageReport(
            name=stage,
            sample_key=facts.sample_key,
            engine=facts.engine,
            strategy=facts.strategy,
            coverage="none",
            verdict="fail",
            transport=facts.transport,
            metrics=metrics,
            findings=tuple(findings),
        )

    if outcome in INCONCLUSIVE_TRANSPORT_OUTCOMES:
        return StageReport(
            name=stage,
            sample_key=facts.sample_key,
            engine=facts.engine,
            strategy=facts.strategy,
            coverage="none",
            verdict="inconclusive",
            transport=facts.transport,
            metrics=metrics,
            findings=tuple(findings),
        )

    if outcome != "ok":
        return StageReport(
            name=stage,
            sample_key=facts.sample_key,
            engine=facts.engine,
            strategy=facts.strategy,
            coverage="none",
            verdict="fail",
            transport=facts.transport,
            metrics=metrics,
            findings=tuple(findings),
        )

    if any(f.code == "invalid_json_payload" for f in findings):
        return StageReport(
            name=stage,
            sample_key=facts.sample_key,
            engine=facts.engine,
            strategy=facts.strategy,
            coverage=facts.coverage,
            verdict="fail",
            transport=facts.transport,
            metrics=metrics,
            findings=tuple(findings),
        )

    verdict = "pass"
    raw_count = int(metrics.get("rawCount", 0) or 0)
    sample_count = int(metrics.get("sampleCount", 0) or 0)

    if stage == "home":
        mapped_count = int(metrics.get("mappedCount", 0) or 0)
        if raw_count == 0:
            if facts.coverage == "partial":
                verdict = "inconclusive"
                findings.append(Finding(code="empty_list_partial_coverage", severity="warn"))
            else:
                verdict = "fail"
                findings.append(Finding(code="empty_list", severity="error"))
        elif mapped_count == 0:
            verdict = "fail" if facts.coverage == "complete" else "inconclusive"
            findings.append(
                Finding(
                    code="unmapped_rows",
                    severity="error" if facts.coverage == "complete" else "warn",
                    facts={"rawCount": raw_count, "mappedCount": 0},
                )
            )
        else:
            valid_ids = int(metrics.get("validIdCount", 0) or 0)
            dup_ratio = float(metrics.get("duplicateIdRatio", 0.0) or 0.0)
            missing_title = int(metrics.get("missingTitleCount", 0) or 0)
            synth_title = int(metrics.get("syntheticTitleCount", 0) or 0)
            missing_cover = int(metrics.get("missingCoverCount", 0) or 0)
            placeholder_cover = int(metrics.get("placeholderCoverCount", 0) or 0)
            invalid_cover = int(metrics.get("invalidCoverCount", 0) or 0)
            missing_url = int(metrics.get("missingUrlCount", 0) or 0)
            invalid_url = int(metrics.get("invalidUrlCount", 0) or 0)

            if valid_ids == 0:
                if facts.coverage == "partial":
                    verdict = "inconclusive"
                    findings.append(Finding(code="missing_ids_partial_coverage", severity="warn", field="id"))
                else:
                    verdict = "fail"
                    findings.append(Finding(code="missing_ids", severity="error", field="id"))

            if sample_count > 0 and (missing_title + synth_title) == sample_count:
                verdict = "fail"
                findings.append(
                    Finding(
                        code="synthetic_or_missing_titles",
                        severity="error",
                        field="title",
                        facts={"missingTitleCount": missing_title, "syntheticTitleCount": synth_title},
                    )
                )
            elif synth_title > 0:
                if verdict == "pass":
                    verdict = "warn"
                findings.append(
                    Finding(
                        code="synthetic_default_title",
                        severity="warn",
                        field="title",
                        facts={"syntheticTitleCount": synth_title},
                    )
                )

            if placeholder_cover > 0:
                if verdict == "pass":
                    verdict = "warn"
                findings.append(
                    Finding(
                        code="placeholder_cover",
                        severity="warn",
                        field="coverUrl",
                        facts={"placeholderCoverCount": placeholder_cover},
                    )
                )
            if missing_cover > 0:
                if verdict == "pass":
                    verdict = "warn"
                findings.append(
                    Finding(
                        code="missing_cover",
                        severity="warn",
                        field="coverUrl",
                        facts={"missingCoverCount": missing_cover},
                    )
                )
            if invalid_cover > 0:
                if verdict == "pass":
                    verdict = "warn"
                findings.append(
                    Finding(
                        code="invalid_cover_url",
                        severity="warn",
                        field="coverUrl",
                        facts={"invalidCoverCount": invalid_cover},
                    )
                )
            if missing_url > 0 or invalid_url > 0:
                if verdict == "pass":
                    verdict = "warn"
                findings.append(
                    Finding(
                        code="effective_url_issues",
                        severity="warn",
                        field="url",
                        facts={"missingUrlCount": missing_url, "invalidUrlCount": invalid_url},
                    )
                )
            if dup_ratio >= 0.8 and valid_ids >= 2:
                verdict = "fail"
                findings.append(
                    Finding(
                        code="high_duplicate_ids",
                        severity="error",
                        field="id",
                        facts={"duplicateIdRatio": dup_ratio},
                    )
                )
            elif dup_ratio >= 0.25 and valid_ids >= 2:
                if verdict == "pass":
                    verdict = "warn"
                findings.append(
                    Finding(
                        code="duplicate_ids_detected",
                        severity="warn",
                        field="id",
                        facts={"duplicateIdRatio": dup_ratio},
                    )
                )

    elif stage == "search":
        if raw_count == 0:
            verdict = "inconclusive"
            findings.append(Finding(code="search_empty_inconclusive", severity="info"))
        else:
            home_ids = set(home_facts.ephemeral_ids) if home_facts is not None else set()
            search_ids = set(facts.ephemeral_ids)
            if home_ids and search_ids:
                overlap_ids = len(home_ids & search_ids)
                overlap_ratio = round(overlap_ids / len(search_ids), 4)
                metrics["homeOverlapCount"] = overlap_ids
                metrics["homeOverlapRatio"] = overlap_ratio
                if len(home_ids) >= 3 and overlap_ratio == 1.0:
                    verdict = "warn"
                    findings.append(
                        Finding(
                            code="search_identical_to_home",
                            severity="warn",
                            facts={"homeOverlapCount": overlap_ids, "homeOverlapRatio": overlap_ratio},
                        )
                    )
            token = (facts.ephemeral_query_token or "").lower()
            if token and facts.ephemeral_titles:
                token_hits = sum(1 for t in facts.ephemeral_titles if token in t.lower())
                token_ratio = round(token_hits / len(facts.ephemeral_titles), 4)
                metrics["tokenMatchCount"] = token_hits
                metrics["tokenMatchRatio"] = token_ratio
                if token_hits == 0:
                    if verdict == "pass":
                        verdict = "warn"
                    findings.append(
                        Finding(
                            code="no_literal_query_token_match",
                            severity="info",
                            field="title",
                            facts={"sampleCount": len(facts.ephemeral_titles)},
                        )
                    )
            if int(metrics.get("validIdCount", 0) or 0) == 0:
                if facts.coverage == "partial":
                    verdict = "inconclusive"
                else:
                    verdict = "fail"
                findings.append(Finding(code="missing_ids", severity="error", field="id"))

    elif stage == "pagination":
        if metrics.get("nextIsSelfLink") is True:
            verdict = "fail"
            findings.append(Finding(code="pagination_self_link", severity="error"))
        elif metrics.get("nextUrlValid") is False:
            verdict = "fail"
            findings.append(Finding(code="invalid_next_url", severity="error"))
        else:
            p2_raw = metrics.get("page2RawCount")
            p2_mapped = metrics.get("page2MappedCount")
            if isinstance(p2_raw, int) and p2_raw == 0 and metrics.get("hasNextPage") is True:
                verdict = "warn"
                findings.append(Finding(code="pagination_empty_page2", severity="warn"))
            elif isinstance(p2_raw, int) and p2_raw > 0 and isinstance(p2_mapped, int) and p2_mapped == 0:
                verdict = "fail"
                findings.append(
                    Finding(
                        code="pagination_unmapped_page2",
                        severity="error",
                        facts={"page2RawCount": p2_raw, "page2MappedCount": 0},
                    )
                )
            id_overlap_ratio = metrics.get("idOverlapRatio")
            if isinstance(id_overlap_ratio, (int, float)):
                p2_unique = int(metrics.get("page2UniqueIdCount", 0) or 0)
                if p2_unique >= 1 and id_overlap_ratio == 1.0:
                    verdict = "fail"
                    findings.append(
                        Finding(
                            code="pagination_duplicate_page",
                            severity="error",
                            facts={"idOverlapRatio": id_overlap_ratio},
                        )
                    )
                elif p2_unique >= 4 and id_overlap_ratio >= 0.5:
                    verdict = "warn"
                    findings.append(
                        Finding(
                            code="pagination_high_overlap",
                            severity="warn",
                            facts={"idOverlapRatio": id_overlap_ratio},
                        )
                    )
                elif id_overlap_ratio > 0:
                    verdict = "warn"
                    findings.append(
                        Finding(
                            code="pagination_overlap",
                            severity="warn",
                            facts={"idOverlapRatio": id_overlap_ratio},
                        )
                    )
            if "totalCount" not in metrics and metrics.get("hasNextPage") is not None:
                findings.append(Finding(code="missing_total_count", severity="info"))
            if "page2RawCount" not in metrics and metrics.get("hasNextPage") is True:
                findings.append(Finding(code="page2_not_observed", severity="info"))
            if metrics.get("paginationMode") == "none" and not metrics.get("hasNextPage"):
                findings.append(Finding(code="pagination_mode_none", severity="info"))

    return StageReport(
        name=stage,
        sample_key=facts.sample_key,
        engine=facts.engine,
        strategy=facts.strategy,
        coverage=facts.coverage,
        verdict=verdict,
        transport=facts.transport,
        metrics=metrics,
        findings=tuple(findings),
    )


class _HostPacer:
    """Thread-safe per-host request spacing and concurrency limiter."""

    def __init__(self, interval_seconds: float) -> None:
        self._interval = max(0.0, float(interval_seconds))
        self._lock = threading.Lock()
        self._last_time: dict[str, float] = {}

    def wait_turn(self, url: str, sleep_fn: Callable[[float], None] = time.sleep) -> None:
        if self._interval <= 0:
            return
        try:
            host = pinned_http.to_ascii_host(urllib.parse.urlsplit(url).hostname)
        except (ValueError, UnicodeError):
            return
        if not host:
            return
        with self._lock:
            now = time.monotonic()
            prev = self._last_time.get(host)
            if prev is not None:
                delay = self._interval - (now - prev)
                if delay > 0:
                    sleep_fn(delay)
                    now = time.monotonic()
            self._last_time[host] = now


def _skipped_stage(step: ProbeStep, reason: str, outcome: str = "skipped") -> StageReport:
    return StageReport(
        name=step.stage,
        sample_key=step.sample_key,
        engine=step.engine,
        strategy=step.strategy,
        coverage="none",
        verdict="skipped",
        transport=TransportInfo(
            code=None,
            outcome=outcome,
            effective_host=None,
            hop_count=0,
            latency_ms=None,
        ),
        metrics={},
        findings=(Finding(code=reason, severity="info"),),
    )


def run_source(
    plan: ProbePlan,
    fetcher: Fetcher,
    extractor: StageExtractor,
    *,
    dry_run: bool = False,
    now: Callable[[], float] = time.monotonic,
) -> SourceReport:
    """Execute a source's probe plan within request/budget limits."""
    src = plan.source
    limits = plan.limits
    stage_reports: list[StageReport] = []
    source_start = now()
    requests_used = 0
    blocked_stop = False
    home_facts: ExtractionFacts | None = None
    home_step: ProbeStep | None = None

    for step in plan.steps:
        if not src.enabled:
            if step.explicit:
                stage_reports.append(_skipped_stage(step, "source_disabled"))
            continue

        if dry_run:
            if step.explicit:
                if step.kind == "none":
                    stage_reports.append(_skipped_stage(step, _skip_reason(step, "no_route_configured")))
                else:
                    stage_reports.append(
                        StageReport(
                            name=step.stage,
                            sample_key=step.sample_key,
                            engine="dry_run",
                            strategy=step.strategy,
                            coverage="none",
                            verdict="skipped",
                            transport=TransportInfo(
                                code=None,
                                outcome="dry_run",
                                effective_host=(step.allowed_hosts[0] if step.allowed_hosts else None),
                                hop_count=0,
                                latency_ms=0,
                            ),
                            metrics={"plannedRequests": 1 if step.stage != "pagination" else 1},
                            findings=(),
                        )
                    )
            continue

        if blocked_stop:
            if step.explicit:
                stage_reports.append(
                    StageReport(
                        name=step.stage,
                        sample_key=step.sample_key,
                        engine=step.engine,
                        strategy=step.strategy,
                        coverage="none",
                        verdict="blocked",
                        transport=TransportInfo(
                            code=None,
                            outcome="source_stopped_after_challenge",
                            effective_host=None,
                            hop_count=0,
                            latency_ms=None,
                        ),
                        metrics={},
                        findings=(Finding(code="stopped_after_challenge", severity="warn"),),
                    )
                )
            continue

        if step.stage == "home":
            home_step = step
            if step.kind == "none" or not step.url:
                if step.explicit:
                    stage_reports.append(_skipped_stage(step, _skip_reason(step, "no_home_route")))
                continue
            if requests_used >= limits.max_requests or (now() - source_start) >= limits.source_budget_seconds:
                if step.explicit:
                    stage_reports.append(
                        StageReport(
                            name=step.stage,
                            sample_key=step.sample_key,
                            engine=step.engine,
                            strategy=step.strategy,
                            coverage="none",
                            verdict="inconclusive",
                            transport=TransportInfo(None, "budget_exceeded", None, 0, None),
                            metrics={},
                            findings=(Finding(code="source_budget_exceeded", severity="warn"),),
                        )
                    )
                continue

            req = _step_request(step)
            pol = pinned_http.FetchPolicy(
                deadline_seconds=min(limits.request_deadline_seconds, max(0.001, limits.source_budget_seconds - (now() - source_start))),
                max_hops=min(limits.max_hops, max(0, limits.max_requests - requests_used - 1)),
                max_wire_bytes=limits.max_wire_bytes,
                max_decoded_bytes=limits.max_decoded_bytes,
            )
            res = fetcher(req, pol)
            requests_used += max(1, len(res.hops))
            home_facts = extractor.extract(step, res, src, limits)
            if home_facts.transport.outcome in BLOCKED_TRANSPORT_OUTCOMES:
                blocked_stop = True
            if step.explicit:
                stage_reports.append(evaluate("home", home_facts))

        elif step.stage == "pagination":
            if home_facts is None or home_step is None:
                stage_reports.append(_skipped_stage(step, "home_prerequisite_missing"))
                continue
            if home_facts.transport.outcome != "ok":
                stage_reports.append(
                    StageReport(
                        name="pagination",
                        sample_key=step.sample_key,
                        engine=step.engine,
                        strategy=step.strategy,
                        coverage="none",
                        verdict="inconclusive",
                        transport=home_facts.transport,
                        metrics={},
                        findings=(Finding(code="home_prerequisite_failed", severity="warn"),),
                    )
                )
                continue

            pag_mode = home_step.pagination_mode or "none"
            p1_url = home_facts.ephemeral_page_url or home_step.url
            if home_facts.metrics.get("hasNextPage") is False:
                next_url = ""
            else:
                next_url = _build_page2_url(
                    src.config,
                    home_step.kind,
                    p1_url,
                    pag_mode,
                    home_step.pagination_block,
                    home_facts.ephemeral_next_url,
                )
            p2_form: tuple[tuple[str, str], ...] | None = None
            if home_step.kind == "html":
                sel_name = (
                    "homePage"
                    if "homePage" in canary_lib.url_patterns(dict(src.config))
                    else "home"
                )
                sel_url, sel_pairs, sel_unsupported = _post_page2_route(src.config, sel_name)
                if sel_unsupported:
                    stage_reports.append(_skipped_stage(step, "unsupported_post_form"))
                    continue
                if sel_pairs is not None and (
                    not next_url
                    or pinned_http.canonical_request_key(sel_url or "")
                    == pinned_http.canonical_request_key(next_url)
                ):
                    next_url, p2_form = sel_url or next_url, sel_pairs

            base_metrics: dict[str, Any] = {
                "paginationMode": pag_mode,
                "page1RawCount": home_facts.raw_count,
                "page1UniqueIdCount": len(set(home_facts.ephemeral_ids)),
                "hasNextPage": bool(next_url),
            }
            if "totalCount" in home_facts.metrics:
                base_metrics["totalCount"] = home_facts.metrics["totalCount"]

            if not next_url:
                cov = (
                    "partial"
                    if (
                        home_facts.coverage != "complete"
                        or "totalCount" not in base_metrics
                        or pag_mode == "none"
                    )
                    else "complete"
                )
                pag_facts = ExtractionFacts(
                    stage="pagination",
                    sample_key=step.sample_key,
                    engine=home_step.engine,
                    strategy=pag_mode if pag_mode != "none" else "unsupported",
                    coverage=cov,
                    transport=home_facts.transport,
                    metrics=base_metrics,
                    findings=[Finding(code="no_next_page_advertised", severity="info")],
                )
                stage_reports.append(evaluate("pagination", pag_facts, home_facts=home_facts))
                continue

            if not _is_valid_http_url(next_url):
                base_metrics["nextUrlValid"] = False
                pag_facts = ExtractionFacts(
                    stage="pagination",
                    sample_key=step.sample_key,
                    engine=home_step.engine,
                    strategy=pag_mode,
                    coverage="complete",
                    transport=home_facts.transport,
                    metrics=base_metrics,
                )
                stage_reports.append(evaluate("pagination", pag_facts, home_facts=home_facts))
                continue

            base_metrics["nextUrlValid"] = True
            p1_body = (
                _encode_form(home_step.form, {"page": 1}) if home_step.form is not None else None
            )
            p2_body = _encode_form(p2_form, {"page": 2}) if p2_form is not None else None
            is_self_link = (
                pinned_http.canonical_request_key(next_url)
                == pinned_http.canonical_request_key(p1_url)
                and p1_body == p2_body
            )
            if is_self_link:
                base_metrics["nextIsSelfLink"] = True
                pag_facts = ExtractionFacts(
                    stage="pagination",
                    sample_key=step.sample_key,
                    engine=home_step.engine,
                    strategy=pag_mode,
                    coverage="complete",
                    transport=home_facts.transport,
                    metrics=base_metrics,
                )
                stage_reports.append(evaluate("pagination", pag_facts, home_facts=home_facts))
                continue

            base_metrics["nextIsSelfLink"] = False
            if requests_used >= limits.max_requests or (now() - source_start) >= limits.source_budget_seconds:
                stage_reports.append(
                    StageReport(
                        name="pagination",
                        sample_key=step.sample_key,
                        engine=home_step.engine,
                        strategy=pag_mode,
                        coverage="partial",
                        verdict="inconclusive",
                        transport=TransportInfo(None, "budget_exceeded", None, 0, None),
                        metrics=base_metrics,
                        findings=(Finding(code="source_budget_exceeded", severity="warn"),),
                    )
                )
                continue

            p2_step = ProbeStep(
                stage="pagination",
                sample_key=step.sample_key,
                kind=home_step.kind,
                url=next_url,
                engine=home_step.engine,
                strategy=pag_mode,
                allowed_hosts=home_step.allowed_hosts,
                list_block=home_step.list_block,
                pagination_block=home_step.pagination_block,
                pagination_mode=pag_mode,
                headers=home_step.headers,
                form=p2_form,
            )
            req = _step_request(p2_step, page=2)
            pol = pinned_http.FetchPolicy(
                deadline_seconds=min(limits.request_deadline_seconds, max(0.001, limits.source_budget_seconds - (now() - source_start))),
                max_hops=min(limits.max_hops, max(0, limits.max_requests - requests_used - 1)),
                max_wire_bytes=limits.max_wire_bytes,
                max_decoded_bytes=limits.max_decoded_bytes,
            )
            p2_res = fetcher(req, pol)
            requests_used += max(1, len(p2_res.hops))
            p2_facts = extractor.extract(p2_step, p2_res, src, limits)
            if p2_facts.transport.outcome in BLOCKED_TRANSPORT_OUTCOMES:
                blocked_stop = True

            p1_ids = set(home_facts.ephemeral_ids)
            p2_ids = set(p2_facts.ephemeral_ids)
            p1_urls = set(home_facts.ephemeral_urls)
            p2_urls = set(p2_facts.ephemeral_urls)
            id_overlap = len(p1_ids & p2_ids)
            url_overlap = len(p1_urls & p2_urls)

            base_metrics["page2RawCount"] = p2_facts.raw_count
            base_metrics["page2MappedCount"] = p2_facts.mapped_count
            base_metrics["page2UniqueIdCount"] = len(p2_ids)
            base_metrics["idOverlapCount"] = id_overlap
            base_metrics["idOverlapRatio"] = round(id_overlap / len(p2_ids), 4) if p2_ids else 0.0
            base_metrics["urlOverlapCount"] = url_overlap
            base_metrics["urlOverlapRatio"] = round(url_overlap / len(p2_urls), 4) if p2_urls else 0.0

            cov = p2_facts.coverage
            if home_facts.coverage != "complete" or (cov == "complete" and "totalCount" not in base_metrics):
                cov = "partial"

            combined = ExtractionFacts(
                stage="pagination",
                sample_key=step.sample_key,
                engine=p2_facts.engine,
                strategy=pag_mode,
                coverage=cov,
                transport=p2_facts.transport,
                metrics=base_metrics,
                findings=list(p2_facts.findings),
            )
            stage_reports.append(evaluate("pagination", combined, home_facts=home_facts))

        elif step.stage == "search":
            query = canary_lib.SEARCH_QUERIES[0]
            query_label = step.query_label or "query-curated"
            if home_facts is not None and home_facts.ephemeral_titles:
                derived = _derive_query_token(home_facts.ephemeral_titles)
                if derived:
                    query = derived
                    query_label = "query-derived-token"
            search_step = _build_search_step(src.config, query, query_label, step.allowed_hosts)
            if search_step.kind == "none" or not search_step.url:
                stage_reports.append(
                    _skipped_stage(
                        search_step,
                        search_step.skip_reason or "no_search_route",
                    )
                )
                continue
            unresolved = canary_lib.unresolved_placeholders(search_step.url)
            if unresolved:
                stage_reports.append(
                    StageReport(
                        name="search",
                        sample_key=query_label,
                        engine=search_step.engine,
                        strategy=search_step.strategy,
                        coverage="none",
                        verdict="fail",
                        transport=TransportInfo(None, "unresolved_placeholder", None, 0, None),
                        metrics={"unresolvedPlaceholderCount": len(unresolved)},
                        findings=(Finding(code="unresolved_search_placeholder", severity="error"),),
                    )
                )
                continue
            if requests_used >= limits.max_requests or (now() - source_start) >= limits.source_budget_seconds:
                stage_reports.append(
                    StageReport(
                        name="search",
                        sample_key=query_label,
                        engine=search_step.engine,
                        strategy=search_step.strategy,
                        coverage="none",
                        verdict="inconclusive",
                        transport=TransportInfo(None, "budget_exceeded", None, 0, None),
                        metrics={},
                        findings=(Finding(code="source_budget_exceeded", severity="warn"),),
                    )
                )
                continue

            req = _step_request(search_step)
            pol = pinned_http.FetchPolicy(
                deadline_seconds=min(limits.request_deadline_seconds, max(0.001, limits.source_budget_seconds - (now() - source_start))),
                max_hops=min(limits.max_hops, max(0, limits.max_requests - requests_used - 1)),
                max_wire_bytes=limits.max_wire_bytes,
                max_decoded_bytes=limits.max_decoded_bytes,
            )
            s_res = fetcher(req, pol)
            requests_used += max(1, len(s_res.hops))
            s_facts = extractor.extract(search_step, s_res, src, limits)
            s_facts.ephemeral_query_token = query
            if s_facts.transport.outcome in BLOCKED_TRANSPORT_OUTCOMES:
                blocked_stop = True
            stage_reports.append(evaluate("search", s_facts, home_facts=home_facts))

    return SourceReport(
        id=src.source_id,
        bucket=src.bucket,
        config_path=src.config_path,
        config_version=src.config_version,
        contract_fingerprint=src.contract_fingerprint,
        stages=tuple(stage_reports),
    )


def _baseline_key(
    source_id: str,
    stage: str,
    sample_key: str,
    profile: str,
    cohort: str,
) -> str:
    return f"{source_id}|{stage}|{sample_key}|{profile}|{cohort}"


BASELINE_ENTRY_ALLOWED_KEYS = frozenset(
    {
        "sourceId",
        "stage",
        "sampleKey",
        "profile",
        "cohort",
        "configVersion",
        "contractFingerprint",
        "engine",
        "strategy",
        "coverage",
        "verdict",
        "metrics",
        "updatedAt",
    }
)


def _sanitize_metrics_strict(mapping: Mapping[str, Any]) -> dict[str, Any]:
    """Keep only allowlisted metric keys with numeric/bool/enum values."""
    out: dict[str, Any] = {}
    for k, v in mapping.items():
        if k not in ALLOWED_METRIC_KEYS:
            continue
        if k == "paginationMode":
            if isinstance(v, str) and v in ALLOWED_PAGINATION_MODES:
                out[k] = v
            continue
        if isinstance(v, bool) or isinstance(v, int):
            out[k] = v
        elif isinstance(v, float) and math.isfinite(v):
            out[k] = round(v, 4)
    return out


_ISO_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
_HEX_FP_RE = re.compile(r"^[0-9a-f]{8,64}$")
_SAFE_LABEL_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
ALLOWED_ENGINES = frozenset({"python_css", "python_json", "dry_run", "none"})
ALLOWED_COVERAGES = frozenset({"complete", "partial", "none"})
ALLOWED_VERDICTS = frozenset({"pass", "warn", "fail", "blocked", "inconclusive", "skipped"})
ALLOWED_STRATEGIES = frozenset(
    {
        "dom_list",
        "rest_list",
        "paged_route",
        "next_link",
        "offset_pagination",
        "cursor_pagination",
        "script_json",
        "unsupported",
        "skipped",
    }
)


def _sanitize_baseline_entry(raw_entry: Any) -> dict[str, Any] | None:
    if not isinstance(raw_entry, dict):
        return None
    out: dict[str, Any] = {}
    for key in BASELINE_ENTRY_ALLOWED_KEYS:
        if key not in raw_entry:
            continue
        val = raw_entry[key]
        if key == "metrics":
            out[key] = _sanitize_metrics_strict(val) if isinstance(val, Mapping) else {}
        elif not isinstance(val, str):
            continue
        elif key in ("sourceId", "sampleKey", "profile", "cohort"):
            if _SAFE_LABEL_RE.match(val):
                out[key] = val
        elif key == "stage":
            if val in ALL_STAGES:
                out[key] = val
        elif key == "configVersion":
            if _SEMVER_RE.match(val):
                out[key] = val
        elif key == "contractFingerprint":
            if _HEX_FP_RE.match(val):
                out[key] = val
        elif key == "engine":
            if val in ALLOWED_ENGINES:
                out[key] = val
        elif key == "strategy":
            if val in ALLOWED_STRATEGIES:
                out[key] = val
        elif key == "coverage":
            if val in ALLOWED_COVERAGES:
                out[key] = val
        elif key == "verdict":
            if val in ALLOWED_VERDICTS:
                out[key] = val
        elif key == "updatedAt":
            if _ISO_UTC_RE.match(val):
                out[key] = val
    for req_key in ("sourceId", "stage", "sampleKey", "profile", "cohort"):
        if not isinstance(out.get(req_key), str) or not out[req_key]:
            return None
    return out


def load_baseline(path: Path) -> Baseline:
    """Load, validate, and allowlist-sanitize an aggregate baseline JSON file."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("baseline must be a JSON object")
    version = data.get("schemaVersion")
    if version != BASELINE_SCHEMA_VERSION:
        raise ValueError(f"unsupported baseline schemaVersion: {version!r}")
    raw_entries = data.get("entries")
    if not isinstance(raw_entries, dict):
        raise ValueError("baseline entries must be an object")
    clean_entries: dict[str, dict[str, Any]] = {}
    for raw_key, raw_entry in raw_entries.items():
        if not isinstance(raw_key, str):
            continue
        cleaned = _sanitize_baseline_entry(raw_entry)
        if cleaned is not None:
            canon_key = _baseline_key(
                cleaned["sourceId"],
                cleaned["stage"],
                cleaned["sampleKey"],
                cleaned["profile"],
                cleaned["cohort"],
            )
            clean_entries[canon_key] = cleaned
    raw_updated = data.get("updatedAt")
    updated_at = raw_updated if isinstance(raw_updated, str) and _ISO_UTC_RE.match(raw_updated) else ""
    return Baseline(
        schema_version=version,
        updated_at=updated_at,
        entries=clean_entries,
    )


def save_baseline_atomic(path: Path, baseline: Baseline) -> None:
    """Atomically write baseline JSON to disk using temp file + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(baseline.to_public_dict(), indent=2, ensure_ascii=True, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".baseline-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def compare_to_baseline(report: Report, prior: Baseline) -> list[DriftEntry]:
    """Compare current report against a prior aggregate baseline."""
    drifts: list[DriftEntry] = []
    profile = report.limits.profile
    cohort = report.limits.cohort

    for src in report.sources:
        for st in src.stages:
            if st.verdict in ("skipped", "blocked") or st.coverage == "none":
                continue
            key = _baseline_key(src.id, st.name, st.sample_key, profile, cohort)
            old = prior.entries.get(key)
            if not isinstance(old, dict):
                continue
            is_partial_compare = old.get("coverage") == "complete" and st.coverage != "complete"

            def _sev(default_sev: str) -> str:
                return "info" if is_partial_compare else default_sev

            if (
                old.get("configVersion") != src.config_version
                or old.get("contractFingerprint") != src.contract_fingerprint
            ):
                drifts.append(
                    DriftEntry(
                        source_id=src.id,
                        stage=st.name,
                        sample_key=st.sample_key,
                        metric="contract",
                        before=str(old.get("configVersion") or ""),
                        after=src.config_version,
                        severity="info",
                        code="incompatible_baseline",
                    )
                )
                continue

            old_metrics = old.get("metrics") if isinstance(old.get("metrics"), Mapping) else {}
            new_metrics = st.metrics

            for count_key, zero_code, drop_code in (
                ("rawCount", "count_collapsed_to_zero", "count_drop_gt_50pct"),
                ("mappedCount", "mapped_collapsed_to_zero", "mapped_drop_gt_50pct"),
            ):
                before = old_metrics.get(count_key)
                after = new_metrics.get(count_key)
                if isinstance(before, int) and isinstance(after, int) and before > 0:
                    if after == 0:
                        drifts.append(
                            DriftEntry(
                                src.id, st.name, st.sample_key, count_key, before, after, _sev("error"), zero_code
                            )
                        )
                    elif after <= before * 0.5:
                        drifts.append(
                            DriftEntry(
                                src.id, st.name, st.sample_key, count_key, before, after, _sev("warn"), drop_code
                            )
                        )

            before_dup = old_metrics.get("duplicateIdRatio")
            after_dup = new_metrics.get("duplicateIdRatio")
            if (
                isinstance(before_dup, (int, float))
                and isinstance(after_dup, (int, float))
                and before_dup < 0.2
                and after_dup >= 0.5
            ):
                drifts.append(
                    DriftEntry(
                        src.id,
                        st.name,
                        st.sample_key,
                        "duplicateIdRatio",
                        before_dup,
                        after_dup,
                        "warn",
                        "duplicate_ratio_spike",
                    )
                )

            before_mid = old_metrics.get("missingIdCount")
            after_mid = new_metrics.get("missingIdCount")
            if isinstance(before_mid, int) and isinstance(after_mid, int) and before_mid == 0 and after_mid > 0:
                drifts.append(
                    DriftEntry(
                        src.id,
                        st.name,
                        st.sample_key,
                        "missingIdCount",
                        before_mid,
                        after_mid,
                        _sev("error"),
                        "id_missing_regression",
                    )
                )

            old_strategy = old.get("strategy")
            if isinstance(old_strategy, str) and old_strategy != st.strategy:
                drifts.append(
                    DriftEntry(
                        src.id,
                        st.name,
                        st.sample_key,
                        "strategy",
                        old_strategy,
                        st.strategy,
                        "warn",
                        "strategy_changed",
                    )
                )

            if old_metrics.get("hasNextPage") is True and new_metrics.get("hasNextPage") is False:
                drifts.append(
                    DriftEntry(
                        src.id,
                        st.name,
                        st.sample_key,
                        "hasNextPage",
                        True,
                        False,
                        "warn",
                        "pagination_next_lost",
                    )
                )

    return drifts


def merge_baseline(prior: Baseline, report: Report) -> Baseline:
    """Promote ONLY healthy (pass + complete) stage observations into baseline.

    Blocked, inconclusive, failed, warn, skipped, or partial observations MUST
    NEVER overwrite an existing healthy baseline entry.
    """
    entries = dict(prior.entries)
    profile = report.limits.profile
    cohort = report.limits.cohort
    now_iso = _utc_now_iso()

    for src in report.sources:
        for st in src.stages:
            if st.verdict != "pass" or st.coverage != "complete":
                continue
            key = _baseline_key(src.id, st.name, st.sample_key, profile, cohort)
            entries[key] = {
                "sourceId": src.id,
                "stage": st.name,
                "sampleKey": st.sample_key,
                "profile": profile,
                "cohort": cohort,
                "configVersion": src.config_version,
                "contractFingerprint": src.contract_fingerprint,
                "engine": st.engine,
                "strategy": st.strategy,
                "coverage": st.coverage,
                "verdict": st.verdict,
                "metrics": _sanitize_facts(st.metrics),
                "updatedAt": now_iso,
            }

    return Baseline(
        schema_version=BASELINE_SCHEMA_VERSION,
        updated_at=now_iso,
        entries=entries,
    )


def write_json(report: Report, out: TextIO) -> None:
    """Serialize strictly allowlisted report JSON."""
    json.dump(report.to_public_dict(), out, indent=2, ensure_ascii=True)
    out.write("\n")


def _compute_exit_code(report: Report, *, strict: bool = False) -> int:
    stages = [st for src in report.sources for st in src.stages]
    if any(st.verdict == "fail" for st in stages):
        return 1
    if any(d.severity == "error" for d in report.drift):
        return 1
    applicable = [st for st in stages if st.verdict != "skipped"]
    if strict and any(st.coverage != "complete" for st in applicable):
        return 3
    if applicable and all(st.verdict in ("inconclusive", "blocked") for st in applicable):
        return 3
    return 0


def _parse_stages(raw_values: Sequence[str] | None) -> tuple[str, ...]:
    if not raw_values:
        return ("home",)
    out: list[str] = []
    for raw in raw_values:
        for part in raw.split(","):
            name = part.strip().lower()
            if not name:
                continue
            if name not in ALL_STAGES:
                raise ValueError(f"unsupported stage {name!r}; choose from {', '.join(ALL_STAGES)}")
            if name not in out:
                out.append(name)
    if not out:
        raise ValueError("at least one valid stage is required")
    return tuple(out)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read-only extraction quality validator for Kuron source configs."
    )
    parser.add_argument("--id", action="append", default=[], help="Source id to validate (repeatable).")
    parser.add_argument("--lang", action="append", default=[], help="Language bucket to validate (repeatable).")
    parser.add_argument(
        "--all",
        action="store_true",
        help="Explicitly allow validating all manifest-published sources in live mode.",
    )
    parser.add_argument(
        "--stage",
        action="append",
        default=[],
        help="Comma-separated stages to run: home, search, pagination (default: home).",
    )
    parser.add_argument(
        "--sample-limit",
        type=int,
        default=DEFAULT_SAMPLE_LIMIT,
        help=f"Per-list inspection sample size (default: {DEFAULT_SAMPLE_LIMIT}, max: {MAX_SAMPLE_LIMIT}).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Plan probes without DNS lookup or HTTP requests.",
    )
    parser.add_argument("--baseline", type=str, default=None, help="Path to aggregate baseline JSON.")
    parser.add_argument("--diff", action="store_true", help="Compare report against --baseline.")
    parser.add_argument(
        "--update-baseline",
        action="store_true",
        help="Atomically promote pass+complete observations into --baseline.",
    )
    parser.add_argument("--json", action="store_true", help="Emit versioned JSON report to stdout.")
    parser.add_argument("--strict", action="store_true", help="Exit 3 if any applicable stage lacks complete coverage.")
    parser.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY, help="Max concurrent sources.")
    parser.add_argument("--host-interval", type=float, default=DEFAULT_HOST_INTERVAL, help="Min seconds between requests per host.")
    parser.add_argument("--request-deadline", type=float, default=DEFAULT_REQUEST_DEADLINE, help="Per-request deadline seconds.")
    parser.add_argument("--source-budget", type=float, default=DEFAULT_SOURCE_BUDGET, help="Per-source time budget seconds.")
    parser.add_argument("--max-requests", type=int, default=DEFAULT_MAX_REQUESTS, help="Max HTTP requests per source.")
    parser.add_argument("--profile", type=str, default=DEFAULT_PROFILE, help="Baseline profile label.")
    parser.add_argument("--cohort", type=str, default=DEFAULT_COHORT, help="Baseline cohort label.")
    return parser.parse_args(argv)


def _print_text_summary(report: Report) -> None:
    pub = report.to_public_dict()
    summary = pub["summary"]
    print(
        f"Extraction validation ({report.mode}): "
        f"{summary['sourcesChecked']} sources checked, "
        f"{summary['stagesTotal']} stages, "
        f"{summary['driftCount']} drift entries"
    )
    print(f"  verdicts: {summary['verdicts']}")
    for src in report.sources:
        print(f"  - {src.bucket}/{src.id} ({src.config_version}, {src.contract_fingerprint})")
        for st in src.stages:
            print(f"      [{st.verdict}/{st.coverage}] {st.name} ({st.strategy}) code={st.transport.code} outcome={st.transport.outcome}")
    if report.drift:
        print("Drift:")
        for d in report.drift:
            print(f"  - [{d.severity}] {d.source_id}.{d.stage}: {d.code} ({d.metric}: {d.before} -> {d.after})")


def main(
    argv: list[str] | None = None,
    *,
    root: Path = ROOT,
    fetcher: Fetcher | None = None,
    extractor: StageExtractor | None = None,
    out: TextIO | None = None,
) -> int:
    stream = out if out is not None else sys.stdout
    try:
        args = parse_args(argv)
        stages = _parse_stages(args.stage)
    except (SystemExit, ValueError) as exc:
        if isinstance(exc, SystemExit):
            return int(exc.code) if isinstance(exc.code, int) else 2
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.sample_limit < 1 or args.sample_limit > MAX_SAMPLE_LIMIT:
        print(f"error: --sample-limit must be between 1 and {MAX_SAMPLE_LIMIT}", file=sys.stderr)
        return 2
    if args.concurrency < 1 or args.concurrency > MAX_CONCURRENCY:
        print(f"error: --concurrency must be between 1 and {MAX_CONCURRENCY}", file=sys.stderr)
        return 2
    if not math.isfinite(args.host_interval) or args.host_interval < 0:
        print("error: --host-interval must be >= 0", file=sys.stderr)
        return 2
    if not math.isfinite(args.request_deadline) or args.request_deadline <= 0:
        print("error: --request-deadline must be > 0", file=sys.stderr)
        return 2
    if not math.isfinite(args.source_budget) or args.source_budget <= 0:
        print("error: --source-budget must be > 0", file=sys.stderr)
        return 2
    if args.max_requests < 1:
        print("error: --max-requests must be >= 1", file=sys.stderr)
        return 2
    if not _SAFE_LABEL_RE.match(args.profile or ""):
        print("error: --profile must match ^[A-Za-z0-9._-]{1,64}$", file=sys.stderr)
        return 2
    if not _SAFE_LABEL_RE.match(args.cohort or ""):
        print("error: --cohort must match ^[A-Za-z0-9._-]{1,64}$", file=sys.stderr)
        return 2
    clean_ids = tuple(x.strip() for x in args.id if x and x.strip())
    clean_langs = tuple(x.strip() for x in args.lang if x and x.strip())
    if (args.diff or args.update_baseline) and not args.baseline:
        print("error: --diff and --update-baseline require --baseline PATH", file=sys.stderr)
        return 2
    if not args.dry_run and not (clean_ids or clean_langs or args.all):
        print("error: live validation requires explicit scope (--id, --lang, or --all)", file=sys.stderr)
        return 2

    baseline_path = Path(args.baseline) if args.baseline else None
    prior_baseline: Baseline | None = None
    if baseline_path is not None and (args.diff or baseline_path.exists()):
        if not baseline_path.is_file():
            print(f"error: baseline file not found: {baseline_path}", file=sys.stderr)
            return 2
        try:
            prior_baseline = load_baseline(baseline_path)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(f"error: failed to load baseline: {exc}", file=sys.stderr)
            return 2

    limits = Limits(
        sample_limit=args.sample_limit,
        max_concurrency=args.concurrency,
        host_interval_seconds=args.host_interval,
        request_deadline_seconds=args.request_deadline,
        source_budget_seconds=args.source_budget,
        max_requests=args.max_requests,
        profile=args.profile,
        cohort=args.cohort,
    )

    sources, skipped_count = select_sources(
        root,
        ids=clean_ids,
        langs=clean_langs,
    )

    pacer = _HostPacer(limits.host_interval_seconds)

    def _default_fetcher(req: pinned_http.RequestSpec, pol: pinned_http.FetchPolicy) -> pinned_http.FetchResult:
        pacer.wait_turn(req.url)
        return pinned_http.fetch(req, pol)

    active_fetcher = fetcher or _default_fetcher
    active_extractor = extractor or DefaultStageExtractor()

    source_reports: list[SourceReport] = []
    for src in sources:
        plan = plan_probes(src, stages, limits)
        source_reports.append(
            run_source(
                plan,
                active_fetcher,
                active_extractor,
                dry_run=args.dry_run,
            )
        )

    mode = "offline" if args.dry_run else "live"
    report = Report(
        schema_version=REPORT_SCHEMA_VERSION,
        generated_at=_utc_now_iso(),
        mode=mode,
        limits=limits,
        sources=tuple(source_reports),
        sources_skipped=skipped_count,
    )

    drifts: tuple[DriftEntry, ...] = ()
    if args.diff and prior_baseline is not None:
        drifts = tuple(compare_to_baseline(report, prior_baseline))
        report = Report(
            schema_version=report.schema_version,
            generated_at=report.generated_at,
            mode=report.mode,
            limits=report.limits,
            sources=report.sources,
            drift=drifts,
            sources_skipped=report.sources_skipped,
        )

    if args.update_baseline and baseline_path is not None and not args.dry_run:
        base = prior_baseline or Baseline(BASELINE_SCHEMA_VERSION, _utc_now_iso(), {})
        merged = merge_baseline(base, report)
        try:
            save_baseline_atomic(baseline_path, merged)
        except OSError as exc:
            print(f"error: failed to write baseline: {exc}", file=sys.stderr)
            return 2

    if args.json:
        write_json(report, stream)
    else:
        _print_text_summary(report)

    return _compute_exit_code(report, strict=args.strict)


if __name__ == "__main__":
    raise SystemExit(main())
