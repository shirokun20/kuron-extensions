#!/usr/bin/env python3
"""Offline unit tests for pinned_http, check_redirects, and validate_extraction.

Uses injected DNS resolvers, fake HTTP connections, fake monotonic clocks, and
synthetic fixtures only. Performs zero live network calls.
"""

from __future__ import annotations

import gzip
import http.client
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

SCRIPT_DIR = Path(__file__).resolve().parent.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import check_redirects
import pinned_http
import validate_extraction as ve


class _FakeClock:
    def __init__(self, start: float = 0.0, step: float = 0.0) -> None:
        self.t = start
        self.step = step

    def __call__(self) -> float:
        val = self.t
        self.t += self.step
        return val


class _FakeResponse:
    def __init__(
        self,
        status: int,
        body: bytes = b"",
        headers: list[tuple[str, str]] | None = None,
    ) -> None:
        self.status = status
        self._buf = io.BytesIO(body)
        msg = http.client.HTTPMessage()
        for k, v in headers or []:
            msg.add_header(k, v)
        self.headers = msg
        self.closed = False

    def read(self, amt: int = -1) -> bytes:
        return self._buf.read(amt)

    def close(self) -> None:
        self.closed = True


class _FakeConnection:
    def __init__(
        self,
        pinned_ip: str,
        port: int,
        timeout: float,
        use_tls: bool,
        server_hostname: str,
        response: _FakeResponse,
        recorded: list[dict],
    ) -> None:
        self.pinned_ip = pinned_ip
        self.port = port
        self.timeout = timeout
        self.use_tls = use_tls
        self.server_hostname = server_hostname
        self._response = response
        self._recorded = recorded
        self.sock = None

    def request(
        self,
        method: str,
        target: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self._recorded.append(
            {
                "pinned_ip": self.pinned_ip,
                "port": self.port,
                "timeout": self.timeout,
                "use_tls": self.use_tls,
                "server_hostname": self.server_hostname,
                "method": method,
                "target": target,
                "body": body,
                "headers": dict(headers or {}),
            }
        )

    def getresponse(self) -> _FakeResponse:
        return self._response

    def close(self) -> None:
        return None


def _make_connector(responses: list[_FakeResponse], recorded: list[dict]):
    idx = {"i": 0}

    def _connect(pinned_ip, port, timeout, use_tls, server_hostname, ssl_context):
        resp = responses[idx["i"]]
        idx["i"] += 1
        return _FakeConnection(pinned_ip, port, timeout, use_tls, server_hostname, resp, recorded)

    return _connect


class PinnedHttpTests(unittest.TestCase):
    def test_positive_safe_header_allowlist_and_cross_host_referer_strip(self) -> None:
        recorded: list[dict] = []
        responses = [
            _FakeResponse(
                302,
                headers=[("Location", "https://cdn.example.org/next")],
            ),
            _FakeResponse(200, body=b"ok"),
        ]
        res = pinned_http.fetch(
            pinned_http.RequestSpec(
                method="GET",
                url="https://origin.example.com/start",
                headers={
                    "Authorization": "Bearer secret-token",
                    "Cookie": "session=abc",
                    "X-Api-Key": "k123",
                    "X-Custom-Secret": "supersecret",
                    "Referer": "https://origin.example.com/",
                    "User-Agent": "test-ua/1.0",
                },
            ),
            pinned_http.FetchPolicy(deadline_seconds=5.0, max_hops=3),
            resolve=lambda host, port: ["93.184.216.34"] if host == "origin.example.com" else ["93.184.216.35"],
            connect=_make_connector(responses, recorded),
            now=_FakeClock(),
        )
        self.assertEqual(res.outcome, "ok")
        self.assertEqual(res.effective_url, "https://cdn.example.org/next")
        self.assertEqual(len(recorded), 2)
        self.assertEqual(recorded[0]["pinned_ip"], "93.184.216.34")
        self.assertEqual(recorded[0]["server_hostname"], "origin.example.com")
        self.assertEqual(recorded[0]["headers"]["Referer"], "https://origin.example.com/")
        for forbidden in ("Authorization", "Cookie", "X-Api-Key", "X-Custom-Secret"):
            self.assertNotIn(forbidden, recorded[0]["headers"])
            self.assertNotIn(forbidden, recorded[1]["headers"])
        self.assertEqual(recorded[1]["pinned_ip"], "93.184.216.35")
        self.assertEqual(recorded[1]["server_hostname"], "cdn.example.org")
        self.assertNotIn("Referer", recorded[1]["headers"])
        self.assertEqual(recorded[1]["headers"]["User-Agent"], "test-ua/1.0")

    def test_mixed_or_non_public_dns_rejected_without_connect(self) -> None:
        called = {"connect": 0}

        def _never_connect(*args, **kwargs):
            called["connect"] += 1
            raise AssertionError("connect must not be called")

        res = pinned_http.fetch(
            pinned_http.RequestSpec(method="GET", url="https://example.com/"),
            resolve=lambda host, port: ["93.184.216.34", "10.0.0.5"],
            connect=_never_connect,
            now=_FakeClock(),
        )
        self.assertEqual(res.outcome, "invalid_url")
        self.assertEqual(called["connect"], 0)

        res_lit = pinned_http.fetch(
            pinned_http.RequestSpec(method="GET", url="http://127.0.0.1/secret"),
            resolve=lambda host, port: ["93.184.216.34"],
            connect=_never_connect,
            now=_FakeClock(),
        )
        self.assertEqual(res_lit.outcome, "invalid_url")
        self.assertEqual(called["connect"], 0)

    def test_url_syntax_rejects_userinfo_and_controls(self) -> None:
        ok, _reason, _parsed = pinned_http.validate_url_syntax("https://user:pass@example.com/")
        self.assertFalse(ok)
        ok, _reason, _parsed = pinned_http.validate_url_syntax("https://example.com/\r\nInjected: 1")
        self.assertFalse(ok)
        ok, _reason, _parsed = pinned_http.validate_url_syntax("file:///etc/passwd")
        self.assertFalse(ok)

    def test_allowed_hosts_exact_and_dot_boundary_suffix(self) -> None:
        self.assertTrue(pinned_http.is_allowed_host("example.com", ("example.com",)))
        self.assertTrue(pinned_http.is_allowed_host("cdn.example.com", ("example.com",)))
        self.assertFalse(pinned_http.is_allowed_host("evil-example.com", ("example.com",)))
        self.assertFalse(pinned_http.is_allowed_host("notexample.com", ("example.com",)))

        recorded: list[dict] = []
        responses = [_FakeResponse(302, headers=[("Location", "https://evil-example.com/x")])]
        res = pinned_http.fetch(
            pinned_http.RequestSpec(
                method="GET",
                url="https://example.com/",
                allowed_hosts=("example.com",),
            ),
            resolve=lambda host, port: ["93.184.216.34"],
            connect=_make_connector(responses, recorded),
            now=_FakeClock(),
        )
        self.assertEqual(res.outcome, "disallowed_host")

    def test_redirect_loop_and_max_hops(self) -> None:
        recorded: list[dict] = []
        loop_responses = [
            _FakeResponse(302, headers=[("Location", "https://example.com/b")]),
            _FakeResponse(302, headers=[("Location", "https://example.com/a")]),
        ]
        res = pinned_http.fetch(
            pinned_http.RequestSpec(method="GET", url="https://example.com/a"),
            pinned_http.FetchPolicy(max_hops=5),
            resolve=lambda host, port: ["93.184.216.34"],
            connect=_make_connector(loop_responses, recorded),
            now=_FakeClock(),
        )
        self.assertEqual(res.outcome, "redirect_loop")

        cap_responses = [
            _FakeResponse(302, headers=[("Location", "https://example.com/1")]),
            _FakeResponse(302, headers=[("Location", "https://example.com/2")]),
        ]
        res_cap = pinned_http.fetch(
            pinned_http.RequestSpec(method="GET", url="https://example.com/0"),
            pinned_http.FetchPolicy(max_hops=1),
            resolve=lambda host, port: ["93.184.216.34"],
            connect=_make_connector(cap_responses, []),
            now=_FakeClock(),
        )
        self.assertEqual(res_cap.outcome, "too_many_redirects")

    def test_challenge_classification_distinguishes_bare_cf_header(self) -> None:
        bare = _FakeResponse(200, body=b"<html><body>Hello</body></html>", headers=[("Server", "cloudflare")])
        res_ok = pinned_http.fetch(
            pinned_http.RequestSpec(method="GET", url="https://example.com/"),
            resolve=lambda host, port: ["93.184.216.34"],
            connect=_make_connector([bare], []),
            now=_FakeClock(),
        )
        self.assertEqual(res_ok.outcome, "ok")

        interstitial = _FakeResponse(
            200,
            body=b"<html><head><title>Just a moment...</title></head></html>",
        )
        res_cf = pinned_http.fetch(
            pinned_http.RequestSpec(method="GET", url="https://example.com/"),
            resolve=lambda host, port: ["93.184.216.34"],
            connect=_make_connector([interstitial], []),
            now=_FakeClock(),
        )
        self.assertEqual(res_cf.outcome, "cf_challenge")

        hdr_cf = _FakeResponse(403, headers=[("cf-mitigated", "challenge")])
        res_hdr = pinned_http.fetch(
            pinned_http.RequestSpec(method="GET", url="https://example.com/"),
            resolve=lambda host, port: ["93.184.216.34"],
            connect=_make_connector([hdr_cf], []),
            now=_FakeClock(),
        )
        self.assertEqual(res_hdr.outcome, "cf_challenge")

        anubis = _FakeResponse(
            200,
            body=b"<html>Making sure you're not a bot - Anubis</html>",
        )
        res_anubis = pinned_http.fetch(
            pinned_http.RequestSpec(method="GET", url="https://example.com/"),
            resolve=lambda host, port: ["93.184.216.34"],
            connect=_make_connector([anubis], []),
            now=_FakeClock(),
        )
        self.assertEqual(res_anubis.outcome, "interstitial_challenge")

    def test_wire_and_decoded_byte_caps(self) -> None:
        big = b"A" * 1024
        res_wire = pinned_http.fetch(
            pinned_http.RequestSpec(method="GET", url="https://example.com/"),
            pinned_http.FetchPolicy(max_wire_bytes=128, max_decoded_bytes=128),
            resolve=lambda host, port: ["93.184.216.34"],
            connect=_make_connector([_FakeResponse(200, body=big)], []),
            now=_FakeClock(),
        )
        self.assertEqual(res_wire.outcome, "body_limit_exceeded")

        compressed = gzip.compress(b"B" * 4096)
        self.assertLess(len(compressed), 128)
        res_dec = pinned_http.fetch(
            pinned_http.RequestSpec(method="GET", url="https://example.com/"),
            pinned_http.FetchPolicy(max_wire_bytes=512, max_decoded_bytes=256),
            resolve=lambda host, port: ["93.184.216.34"],
            connect=_make_connector(
                [_FakeResponse(200, body=compressed, headers=[("Content-Encoding", "gzip")])],
                [],
            ),
            now=_FakeClock(),
        )
        self.assertEqual(res_dec.outcome, "body_limit_exceeded")

    def test_deadline_enforcement(self) -> None:
        clock = _FakeClock(start=0.0, step=2.0)
        res = pinned_http.fetch(
            pinned_http.RequestSpec(method="GET", url="https://example.com/"),
            pinned_http.FetchPolicy(deadline_seconds=1.5),
            resolve=lambda host, port: ["93.184.216.34"],
            connect=_make_connector([_FakeResponse(200, body=b"ok")], []),
            now=clock,
        )
        self.assertEqual(res.outcome, "timeout")

    def test_identity_encoding_enforces_decoded_cap(self) -> None:
        res = pinned_http.fetch(
            pinned_http.RequestSpec(method="GET", url="https://example.com/"),
            pinned_http.FetchPolicy(max_wire_bytes=512, max_decoded_bytes=64),
            resolve=lambda host, port: ["93.184.216.34"],
            connect=_make_connector(
                [_FakeResponse(200, body=b"Z" * 128, headers=[("Content-Encoding", "identity")])],
                [],
            ),
            now=_FakeClock(),
        )
        self.assertEqual(res.outcome, "body_limit_exceeded")

    def test_generic_403_text_not_classified_as_cloudflare(self) -> None:
        res = pinned_http.fetch(
            pinned_http.RequestSpec(method="GET", url="https://example.com/"),
            resolve=lambda host, port: ["93.184.216.34"],
            connect=_make_connector([_FakeResponse(403, body=b"Please verify you are human")], []),
            now=_FakeClock(),
        )
        self.assertEqual(res.outcome, "interstitial_challenge")

    def test_blocking_dns_times_out_within_deadline(self) -> None:
        import time as _time

        def _slow_resolve(host: str, port: int) -> list[str]:
            _time.sleep(0.3)
            return ["93.184.216.34"]

        res = pinned_http.fetch(
            pinned_http.RequestSpec(method="GET", url="https://example.com/"),
            pinned_http.FetchPolicy(deadline_seconds=0.05),
            resolve=_slow_resolve,
            connect=_make_connector([_FakeResponse(200, body=b"ok")], []),
        )
        self.assertEqual(res.outcome, "timeout")


class CheckRedirectsCompatTests(unittest.TestCase):
    def test_host_changed_and_anubis_compat(self) -> None:
        target = check_redirects.ConfigTarget(
            source_id="demo",
            bucket="en",
            path="config/en/demo-config.json",
            primary_url="https://old.example.com/",
            url_source="baseUrl",
        )
        responses = [
            _FakeResponse(301, headers=[("Location", "https://new.example.com/")]),
            _FakeResponse(200, body=b"<html>Making sure you're not a bot - Anubis</html>"),
        ]
        res = check_redirects.check_target(
            target,
            timeout=5.0,
            max_redirects=5,
            user_agent="test/1.0",
            resolve=lambda host, port: ["93.184.216.34"],
            connect=_make_connector(responses, []),
            now=_FakeClock(),
        )
        self.assertEqual(res.status, "redirect_host_changed")
        self.assertEqual(res.terminal_status, "cf_challenge")
        self.assertTrue(res.host_changed)
        self.assertEqual(res.changed_hosts, ["new.example.com"])

    def test_rejected_redirect_not_promoted_to_host_changed(self) -> None:
        target = check_redirects.ConfigTarget(
            source_id="demo",
            bucket="en",
            path="config/en/demo-config.json",
            primary_url="https://old.example.com/",
            url_source="baseUrl",
        )
        responses = [
            _FakeResponse(302, headers=[("Location", "http://127.0.0.1/admin")]),
        ]
        res = check_redirects.check_target(
            target,
            timeout=5.0,
            max_redirects=5,
            user_agent="test/1.0",
            resolve=lambda host, port: ["93.184.216.34"],
            connect=_make_connector(responses, []),
            now=_FakeClock(),
        )
        self.assertEqual(res.status, "invalid_url")
        self.assertEqual(res.terminal_status, "invalid_url")
        self.assertEqual(res.final_url, "https://old.example.com/")
        self.assertFalse(res.host_changed)
        self.assertEqual(res.changed_hosts, [])


def _html_source(
    source_id: str = "sample",
    *,
    container: str = ".card",
    next_sel: str = "a.next",
    search_url: str = "/search?q={query}&page={page}",
    version: str = "1.0.0",
) -> ve.SourceSpec:
    cfg = {
        "source": source_id,
        "version": version,
        "enabled": True,
        "baseUrl": "https://example.test",
        "scraper": {
            "enabled": True,
            "urlPatterns": {
                "home": {
                    "url": "/",
                    "list": {
                        "container": container,
                        "fields": {
                            "id": {"selector": "a", "attribute": "href", "transform": "slug"},
                            "title": {"selector": ".title", "transform": "cleanText"},
                            "coverUrl": {"selector": "img", "attribute": "src"},
                        },
                        "pagination": {"next": next_sel},
                    },
                },
                "homePage": {"url": "/page/{page}/", "inherits": "home"},
                "search": {"url": search_url, "inherits": "home"},
                "detail": {"url": "/manga/{id}/"},
            },
        },
    }
    return ve.SourceSpec(
        source_id=source_id,
        bucket="en",
        config_path=f"config/en/{source_id}-config.json",
        config_version=version,
        contract_fingerprint=ve.compute_contract_fingerprint(cfg),
        enabled=True,
        config=cfg,
    )


def _ok_fetch(url: str, body: str) -> pinned_http.FetchResult:
    return pinned_http.FetchResult(
        status=200,
        headers={"Content-Type": "text/html"},
        effective_url=url,
        hops=[pinned_http.Hop(url=url, status=200)],
        body=body.encode("utf-8"),
        outcome="ok",
        elapsed_ms=10,
    )


class ValidateExtractionTests(unittest.TestCase):
    def test_dry_run_performs_zero_dns_and_exits_0(self) -> None:
        buf = io.StringIO()
        with mock.patch("socket.getaddrinfo", side_effect=AssertionError("DNS must not run")):
            code = ve.main(
                ["--dry-run", "--id", "lilymanga", "--stage", "home,search,pagination", "--json"],
                out=buf,
            )
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["schemaVersion"], 1)
        self.assertEqual(payload["mode"], "offline")
        self.assertEqual(payload["summary"]["sourcesChecked"], 1)
        self.assertEqual(payload["sources"][0]["id"], "lilymanga")

    def test_home_derived_url_placeholder_cover_and_raw_vs_mapped(self) -> None:
        html = """
        <div class="card"><a href="/manga/alpha-1"><img src="https://img.example.test/1.jpg"></a><div class="title">Alpha Secret Title</div></div>
        <div class="card"><a href="/manga/beta-2"><img src="data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"></a><div class="title">Beta Story</div></div>
        <div class="card"></div>
        """
        src = _html_source()
        plan = ve.plan_probes(src, ("home",), ve.Limits(sample_limit=12))
        sr = ve.run_source(
            plan,
            lambda req, pol: _ok_fetch(req.url, html),
            ve.DefaultStageExtractor(),
        )
        st = sr.stages[0]
        self.assertEqual(st.verdict, "warn")
        self.assertEqual(st.metrics["rawCount"], 3)
        self.assertEqual(st.metrics["mappedCount"], 2)
        self.assertEqual(st.metrics["discardedCount"], 1)
        self.assertEqual(st.metrics["derivedUrlCount"], 2)
        self.assertEqual(st.metrics["extractedUrlCount"], 0)
        self.assertEqual(st.metrics["placeholderCoverCount"], 1)
        # Ensure zero raw-data leakage
        dumped = json.dumps(sr.to_public_dict())
        self.assertNotIn("Alpha Secret Title", dumped)
        self.assertNotIn("alpha-1", dumped)
        self.assertNotIn("R0lGODlh", dumped)
        self.assertNotIn("https://img.example.test", dumped)

    def test_pagination_duplicate_page2_fails(self) -> None:
        page_html = """
        <div class="card"><a href="/manga/a"><img src="https://img.example.test/a.jpg"></a><div class="title">Alpha</div></div>
        <div class="card"><a href="/manga/b"><img src="https://img.example.test/b.jpg"></a><div class="title">Beta</div></div>
        <a class="next" href="/page/2/">Next</a>
        """
        src = _html_source()
        plan = ve.plan_probes(src, ("home", "pagination"), ve.Limits())
        sr = ve.run_source(
            plan,
            lambda req, pol: _ok_fetch(req.url, page_html),
            ve.DefaultStageExtractor(),
        )
        pag = [s for s in sr.stages if s.name == "pagination"][0]
        self.assertEqual(pag.verdict, "fail")
        self.assertEqual(pag.metrics["idOverlapRatio"], 1.0)
        self.assertTrue(any(f.code == "pagination_duplicate_page" for f in pag.findings))

    def test_search_query_encoding_and_overlap(self) -> None:
        home_html = """
        <div class="card"><a href="/manga/dr1"><img src="https://img.example.test/1.jpg"></a><div class="title">Dragon Quest</div></div>
        <div class="card"><a href="/manga/dr2"><img src="https://img.example.test/2.jpg"></a><div class="title">Magic Knight</div></div>
        <div class="card"><a href="/manga/dr3"><img src="https://img.example.test/3.jpg"></a><div class="title">Star Wars</div></div>
        """
        search_html = """
        <div class="card"><a href="/manga/dr1"><img src="https://img.example.test/1.jpg"></a><div class="title">Dragon Quest</div></div>
        """
        seen_urls: list[str] = []

        def _fake_fetch(req, pol):
            seen_urls.append(req.url)
            if "/search" in req.url:
                return _ok_fetch(req.url, search_html)
            return _ok_fetch(req.url, home_html)

        src = _html_source()
        plan = ve.plan_probes(src, ("home", "search"), ve.Limits())
        sr = ve.run_source(plan, _fake_fetch, ve.DefaultStageExtractor())
        search_stage = [s for s in sr.stages if s.name == "search"][0]
        self.assertEqual(search_stage.metrics["tokenMatchCount"], 1)
        self.assertEqual(search_stage.metrics["homeOverlapCount"], 1)
        # Query token must not leak into serialized output
        dumped = json.dumps(sr.to_public_dict()).lower()
        self.assertNotIn("dragon", dumped)
        self.assertTrue(any("q=dragon" in u for u in seen_urls))

    def _post_form_source(self, source_id: str = "postsample") -> ve.SourceSpec:
        cfg = {
            "source": source_id,
            "version": "1.0.0",
            "enabled": True,
            "baseUrl": "https://example.test",
            "scraper": {
                "enabled": True,
                "urlPatterns": {
                    "home": {
                        "url": "/api/search.php",
                        "method": "post",
                        "form": {"text": "", "order": "recent", "page": "1"},
                        "list": {
                            "container": ".card",
                            "fields": {
                                "id": {"selector": "self", "attribute": "href", "regex": "/watch/([^/?#]+)"},
                                "title": {"selector": ".title", "transform": "cleanText"},
                                "coverUrl": {"selector": "img", "attribute": "src"},
                            },
                            "pagination": {"mode": "paged"},
                        },
                    },
                    "homePage": {
                        "url": "/api/search.php",
                        "method": "post",
                        "form": {"text": "", "order": "recent", "page": "{page}"},
                        "inherits": "home",
                    },
                    "search": {
                        "url": "/api/search.php",
                        "method": "post",
                        "form": {"text": "{query}", "order": "recent", "page": "1"},
                        "inherits": "home",
                    },
                    "detail": {"url": "/watch/{id}"},
                },
            },
        }
        return ve.SourceSpec(
            source_id=source_id,
            bucket="en",
            config_path=f"config/en/{source_id}-config.json",
            config_version="1.0.0",
            contract_fingerprint=ve.compute_contract_fingerprint(cfg),
            enabled=True,
            config=cfg,
        )

    def test_post_form_home_search_and_page2_send_encoded_bodies(self) -> None:
        home_html = """
        <a class="card" href="/watch/alpha-1"><img src="https://img.example.test/1.jpg"><span class="title">Dragon Tale</span></a>
        <a class="card" href="/watch/beta-2"><img src="https://img.example.test/2.jpg"><span class="title">Beta Story</span></a>
        """
        page2_html = """
        <a class="card" href="/watch/gamma-3"><img src="https://img.example.test/3.jpg"><span class="title">Gamma Story</span></a>
        """
        search_html = """
        <a class="card" href="/watch/dragon-9"><img src="https://img.example.test/9.jpg"><span class="title">Dragon Other</span></a>
        """
        seen: list[tuple[str, str, str]] = []

        def _fake_fetch(req, pol):
            body = (req.body or b"").decode("utf-8")
            seen.append((req.method, req.url, body))
            if "page=2" in body:
                return _ok_fetch(req.url, page2_html)
            if "text=dragon" in body:
                return _ok_fetch(req.url, search_html)
            return _ok_fetch(req.url, home_html)

        src = self._post_form_source()
        plan = ve.plan_probes(src, ("home", "search", "pagination"), ve.Limits())
        sr = ve.run_source(plan, _fake_fetch, ve.DefaultStageExtractor())
        home_stage = [s for s in sr.stages if s.name == "home"][0]
        search_stage = [s for s in sr.stages if s.name == "search"][0]
        pag_stage = [s for s in sr.stages if s.name == "pagination"][0]
        self.assertEqual(home_stage.verdict, "pass")
        self.assertTrue(any(m == "POST" and "text=" in b and "page=1" in b for m, _, b in seen))
        self.assertTrue(any(m == "POST" and "text=dragon" in b for m, _, b in seen))
        self.assertTrue(any(m == "POST" and "page=2" in b for m, _, b in seen))
        self.assertEqual(search_stage.verdict, "pass")
        self.assertFalse(pag_stage.metrics.get("nextIsSelfLink"))
        self.assertEqual(pag_stage.metrics.get("page2MappedCount"), 1)

    def test_nonce_post_form_search_is_skipped_not_fetched_as_get(self) -> None:
        src = _html_source()
        cfg = dict(src.config)
        cfg["scraper"] = {
            "enabled": True,
            "urlPatterns": {
                **src.config["scraper"]["urlPatterns"],
                "search": {
                    "url": "/search",
                    "method": "post",
                    "form": {"_token": "{nonce}", "live-search": "{query}"},
                    "nonce": {"url": "/", "pattern": "name=\"_token\" value=\"([^\"]+)\""},
                    "inherits": "home",
                },
            },
        }
        src = ve.SourceSpec(
            source_id=src.source_id,
            bucket=src.bucket,
            config_path=src.config_path,
            config_version=src.config_version,
            contract_fingerprint=ve.compute_contract_fingerprint(cfg),
            enabled=True,
            config=cfg,
        )
        seen_urls: list[str] = []

        def _fake_fetch(req, pol):
            seen_urls.append(req.url)
            return _ok_fetch(req.url, "<html></html>")

        plan = ve.plan_probes(src, ("home", "search"), ve.Limits())
        sr = ve.run_source(plan, _fake_fetch, ve.DefaultStageExtractor())
        search_stage = [s for s in sr.stages if s.name == "search"][0]
        self.assertEqual(search_stage.verdict, "skipped")
        self.assertTrue(any(f.code == "unsupported_post_form" for f in search_stage.findings))
        self.assertFalse(any("/search" in u for u in seen_urls))

    def _rebuild_with_patterns(self, src: ve.SourceSpec, patterns: dict) -> ve.SourceSpec:
        cfg = dict(src.config)
        cfg["scraper"] = {"enabled": True, "urlPatterns": patterns}
        return ve.SourceSpec(
            source_id=src.source_id,
            bucket=src.bucket,
            config_path=src.config_path,
            config_version=src.config_version,
            contract_fingerprint=ve.compute_contract_fingerprint(cfg),
            enabled=True,
            config=cfg,
        )

    def test_unbuildable_home_post_form_step_is_none(self) -> None:
        src = self._post_form_source()
        cfg = dict(src.config)
        cfg["scraper"] = {
            "enabled": True,
            "urlPatterns": {
                **src.config["scraper"]["urlPatterns"],
                "home": {
                    "url": "/api/search.php",
                    "method": "post",
                    "form": {"_token": "{nonce}", "page": "1"},
                    "list": src.config["scraper"]["urlPatterns"]["home"]["list"],
                },
            },
        }
        step = ve._build_home_step(cfg, ("example.test",))
        self.assertEqual(step.kind, "none")
        self.assertEqual(step.skip_reason, "unsupported_post_form")

    def test_invalid_post_form_search_skipped_through_runner(self) -> None:
        src0 = _html_source()
        patterns = {
            **src0.config["scraper"]["urlPatterns"],
            "search": {
                "url": "/search",
                "method": "post",
                "form": {"enabled": True},
                "inherits": "home",
            },
        }
        src = self._rebuild_with_patterns(src0, patterns)
        seen: list[tuple[str, str]] = []

        def _fake_fetch(req, pol):
            seen.append((req.method, req.url))
            return _ok_fetch(req.url, "<html></html>")

        plan = ve.plan_probes(src, ("home", "search"), ve.Limits())
        sr = ve.run_source(plan, _fake_fetch, ve.DefaultStageExtractor())
        search_stage = [s for s in sr.stages if s.name == "search"][0]
        self.assertEqual(search_stage.verdict, "skipped")
        self.assertTrue(any(f.code == "unsupported_post_form" for f in search_stage.findings))
        self.assertFalse(any("/search" in u for _, u in seen))

    def test_nonce_home_skip_reason_through_runner(self) -> None:
        src0 = self._post_form_source()
        patterns = {
            **src0.config["scraper"]["urlPatterns"],
            "home": {
                "url": "/api/search.php",
                "method": "post",
                "form": {"_token": "{nonce}", "page": "1"},
                "list": src0.config["scraper"]["urlPatterns"]["home"]["list"],
            },
        }
        src = self._rebuild_with_patterns(src0, patterns)
        seen: list[str] = []

        def _fake_fetch(req, pol):
            seen.append(req.url)
            return _ok_fetch(req.url, "<html></html>")

        plan = ve.plan_probes(src, ("home",), ve.Limits())
        sr = ve.run_source(plan, _fake_fetch, ve.DefaultStageExtractor())
        home_stage = [s for s in sr.stages if s.name == "home"][0]
        self.assertEqual(home_stage.verdict, "skipped")
        self.assertTrue(any(f.code == "unsupported_post_form" for f in home_stage.findings))
        self.assertEqual(seen, [])

    def _post_cards_html(self, *ids: str, next_link: bool = False) -> str:
        cards = "".join(
            f'<a class="card" href="/watch/{i}"><img src="https://img.example.test/{i}.jpg">'
            f'<span class="title">Title {i}</span></a>'
            for i in ids
        )
        if next_link:
            cards += '<a class="next" href="/api/search.php">Next</a>'
        return cards

    def test_post_pagination_extracted_next_keeps_body(self) -> None:
        src0 = self._post_form_source()
        home_entry = dict(src0.config["scraper"]["urlPatterns"]["home"])
        home_entry["list"] = {**home_entry["list"], "pagination": {"mode": "paged", "next": "a.next"}}
        patterns = {**src0.config["scraper"]["urlPatterns"], "home": home_entry}
        src = self._rebuild_with_patterns(src0, patterns)
        seen: list[tuple[str, str]] = []

        def _fake_fetch(req, pol):
            body = (req.body or b"").decode("utf-8")
            seen.append((req.method, body))
            if "page=2" in body:
                return _ok_fetch(req.url, self._post_cards_html("gamma-3"))
            return _ok_fetch(req.url, self._post_cards_html("alpha-1", "beta-2", next_link=True))

        plan = ve.plan_probes(src, ("home", "pagination"), ve.Limits())
        sr = ve.run_source(plan, _fake_fetch, ve.DefaultStageExtractor())
        pag = [s for s in sr.stages if s.name == "pagination"][0]
        self.assertTrue(any(m == "POST" and "page=2" in b for m, b in seen))
        self.assertEqual(pag.metrics.get("page2MappedCount"), 1)
        self.assertFalse(pag.metrics.get("nextIsSelfLink"))

    def test_body_only_home_post_pagination(self) -> None:
        src0 = self._post_form_source()
        patterns = dict(src0.config["scraper"]["urlPatterns"])
        home_entry = dict(patterns["home"])
        home_entry["form"] = {"text": "", "page": "{page}"}
        patterns["home"] = home_entry
        del patterns["homePage"]
        src = self._rebuild_with_patterns(src0, patterns)
        seen: list[tuple[str, str]] = []

        def _fake_fetch(req, pol):
            body = (req.body or b"").decode("utf-8")
            seen.append((req.method, body))
            if "page=2" in body:
                return _ok_fetch(req.url, self._post_cards_html("gamma-3"))
            return _ok_fetch(req.url, self._post_cards_html("alpha-1"))

        plan = ve.plan_probes(src, ("home", "pagination"), ve.Limits())
        sr = ve.run_source(plan, _fake_fetch, ve.DefaultStageExtractor())
        pag = [s for s in sr.stages if s.name == "pagination"][0]
        self.assertTrue(any(m == "POST" and "page=2" in b for m, b in seen))
        self.assertEqual(pag.metrics.get("page2MappedCount"), 1)

    def test_post_pagination_identical_body_is_self_link(self) -> None:
        src0 = self._post_form_source()
        home_entry = dict(src0.config["scraper"]["urlPatterns"]["home"])
        home_entry["form"] = {"text": "", "page": "2"}
        home_entry["list"] = {**home_entry["list"], "pagination": {"mode": "paged", "next": "a.next"}}
        hp_entry = dict(src0.config["scraper"]["urlPatterns"]["homePage"])
        hp_entry["form"] = {"text": "", "page": "{page}"}
        patterns = {
            **src0.config["scraper"]["urlPatterns"],
            "home": home_entry,
            "homePage": hp_entry,
        }
        src = self._rebuild_with_patterns(src0, patterns)

        def _fake_fetch(req, pol):
            return _ok_fetch(req.url, self._post_cards_html("alpha-1", next_link=True))

        plan = ve.plan_probes(src, ("home", "pagination"), ve.Limits())
        sr = ve.run_source(plan, _fake_fetch, ve.DefaultStageExtractor())
        pag = [s for s in sr.stages if s.name == "pagination"][0]
        self.assertEqual(pag.verdict, "fail")
        self.assertTrue(pag.metrics.get("nextIsSelfLink"))
        self.assertTrue(any(f.code == "pagination_self_link" for f in pag.findings))

    def test_templated_post_homepage_url_and_form_resolve_together(self) -> None:
        src0 = self._post_form_source()
        hp_entry = dict(src0.config["scraper"]["urlPatterns"]["homePage"])
        hp_entry["url"] = "/api/search.php?page={page}"
        patterns = {**src0.config["scraper"]["urlPatterns"], "homePage": hp_entry}
        src = self._rebuild_with_patterns(src0, patterns)
        seen: list[tuple[str, str, str]] = []

        def _fake_fetch(req, pol):
            seen.append((req.method, req.url, (req.body or b"").decode("utf-8")))
            if "page=2" in (req.body or b"").decode("utf-8"):
                return _ok_fetch(req.url, self._post_cards_html("gamma-3"))
            return _ok_fetch(req.url, self._post_cards_html("alpha-1"))

        plan = ve.plan_probes(src, ("home", "pagination"), ve.Limits())
        sr = ve.run_source(plan, _fake_fetch, ve.DefaultStageExtractor())
        pag = [s for s in sr.stages if s.name == "pagination"][0]
        self.assertTrue(
            any(m == "POST" and u.endswith("?page=2") and "page=2" in b for m, u, b in seen)
        )
        self.assertEqual(pag.metrics.get("page2MappedCount"), 1)

    def test_nonce_post_homepage_skips_pagination_through_runner(self) -> None:
        src0 = self._post_form_source()
        hp_entry = dict(src0.config["scraper"]["urlPatterns"]["homePage"])
        hp_entry["form"] = {"_token": "{nonce}", "page": "{page}"}
        patterns = {**src0.config["scraper"]["urlPatterns"], "homePage": hp_entry}
        src = self._rebuild_with_patterns(src0, patterns)
        seen: list[tuple[str, str]] = []

        def _fake_fetch(req, pol):
            seen.append((req.method, req.url))
            return _ok_fetch(req.url, self._post_cards_html("alpha-1"))

        plan = ve.plan_probes(src, ("home", "pagination"), ve.Limits())
        sr = ve.run_source(plan, _fake_fetch, ve.DefaultStageExtractor())
        pag = [s for s in sr.stages if s.name == "pagination"][0]
        self.assertEqual(pag.verdict, "skipped")
        self.assertTrue(any(f.code == "unsupported_post_form" for f in pag.findings))
        self.assertEqual(len(seen), 1)

    def test_static_post_homepage_resolves_own_route_not_home(self) -> None:
        src0 = self._post_form_source()
        home_entry = dict(src0.config["scraper"]["urlPatterns"]["home"])
        home_entry["url"] = "/api/list.php"
        home_entry["list"] = {**home_entry["list"], "pagination": {"mode": "paged", "next": "a.next"}}
        hp_entry = {
            "url": "/api/search.php",
            "method": "post",
            "form": {"text": "", "page": "1"},
            "inherits": "home",
        }
        patterns = {
            **src0.config["scraper"]["urlPatterns"],
            "home": home_entry,
            "homePage": hp_entry,
        }
        src = self._rebuild_with_patterns(src0, patterns)
        seen: list[tuple[str, str, str]] = []

        def _fake_fetch(req, pol):
            seen.append((req.method, req.url, (req.body or b"").decode("utf-8")))
            if req.url.endswith("search.php"):
                return _ok_fetch(req.url, self._post_cards_html("gamma-3"))
            return _ok_fetch(req.url, self._post_cards_html("alpha-1", next_link=True))

        plan = ve.plan_probes(src, ("home", "pagination"), ve.Limits())
        sr = ve.run_source(plan, _fake_fetch, ve.DefaultStageExtractor())
        pag = [s for s in sr.stages if s.name == "pagination"][0]
        self.assertTrue(
            any(m == "POST" and u.endswith("search.php") and "page=1" in b for m, u, b in seen)
        )
        self.assertEqual(pag.metrics.get("page2MappedCount"), 1)
        self.assertFalse(pag.metrics.get("nextIsSelfLink"))

    def test_mixed_get_homepage_selected_over_post_home(self) -> None:
        src0 = self._post_form_source()
        home_entry = dict(src0.config["scraper"]["urlPatterns"]["home"])
        home_entry["list"] = {**home_entry["list"], "pagination": {"next": "a.next"}}
        hp_entry = {"url": "/page/{page}/", "inherits": "home"}
        patterns = {
            **src0.config["scraper"]["urlPatterns"],
            "home": home_entry,
            "homePage": hp_entry,
        }
        src = self._rebuild_with_patterns(src0, patterns)
        seen: list[tuple[str, str]] = []

        def _fake_fetch(req, pol):
            seen.append((req.method, req.url))
            if req.url.endswith("/page/2/"):
                return _ok_fetch(req.url, self._post_cards_html("gamma-3"))
            html = self._post_cards_html("alpha-1")
            return _ok_fetch(req.url, html + '<a class="next" href="/page/2/">Next</a>')

        plan = ve.plan_probes(src, ("home", "pagination"), ve.Limits())
        sr = ve.run_source(plan, _fake_fetch, ve.DefaultStageExtractor())
        pag = [s for s in sr.stages if s.name == "pagination"][0]
        self.assertTrue(any(m == "GET" and u.endswith("/page/2/") for m, u in seen))
        self.assertEqual(pag.metrics.get("page2MappedCount"), 1)

    def test_templated_home_fallback_does_not_override_static_post_homepage(self) -> None:
        src0 = self._post_form_source()
        home_entry = dict(src0.config["scraper"]["urlPatterns"]["home"])
        home_entry["url"] = "/api/list.php?page={page}"
        home_entry["form"] = {"text": "", "page": "{page}"}
        hp_entry = {
            "url": "/api/search.php",
            "method": "post",
            "form": {"text": "", "page": "1"},
            "inherits": "home",
        }
        patterns = {
            **src0.config["scraper"]["urlPatterns"],
            "home": home_entry,
            "homePage": hp_entry,
        }
        src = self._rebuild_with_patterns(src0, patterns)
        seen: list[tuple[str, str, str]] = []

        def _fake_fetch(req, pol):
            seen.append((req.method, req.url, (req.body or b"").decode("utf-8")))
            if req.url.endswith("search.php"):
                return _ok_fetch(req.url, self._post_cards_html("gamma-3"))
            return _ok_fetch(req.url, self._post_cards_html("alpha-1"))

        plan = ve.plan_probes(src, ("home", "pagination"), ve.Limits())
        sr = ve.run_source(plan, _fake_fetch, ve.DefaultStageExtractor())
        pag = [s for s in sr.stages if s.name == "pagination"][0]
        self.assertTrue(
            any(m == "POST" and u.endswith("search.php") and "page=1" in b for m, u, b in seen)
        )
        self.assertFalse(any(m == "GET" and "list.php?page=2" in u for m, u, _ in seen))
        self.assertEqual(pag.metrics.get("page2MappedCount"), 1)

    def test_static_post_home_without_homepage_invents_no_candidate(self) -> None:
        src0 = self._post_form_source()
        patterns = dict(src0.config["scraper"]["urlPatterns"])
        del patterns["homePage"]
        src = self._rebuild_with_patterns(src0, patterns)
        seen: list[tuple[str, str]] = []

        def _fake_fetch(req, pol):
            seen.append((req.method, req.url))
            return _ok_fetch(req.url, self._post_cards_html("alpha-1"))

        plan = ve.plan_probes(src, ("home", "pagination"), ve.Limits())
        sr = ve.run_source(plan, _fake_fetch, ve.DefaultStageExtractor())
        pag = [s for s in sr.stages if s.name == "pagination"][0]
        self.assertEqual(len(seen), 1)
        self.assertNotEqual(pag.verdict, "fail")
        self.assertFalse(pag.metrics.get("nextIsSelfLink"))
        self.assertTrue(any(f.code == "no_next_page_advertised" for f in pag.findings))

    def _api_source_with_homepage(self, hp_entry: dict) -> ve.SourceSpec:
        cfg = {
            "source": "rest-post-demo",
            "version": "1.0.0",
            "enabled": True,
            "baseUrl": "https://api.example.test",
            "api": {
                "enabled": True,
                "endpoints": {"allGalleries": "/items?page={page}", "detail": "/items/{id}"},
                "list": {
                    "items": "$.data[*]",
                    "pagination": {
                        "currentPage": {"path": "$.page"},
                        "total": {"path": "$.total"},
                    },
                    "fields": {
                        "id": {"selector": "$.id"},
                        "title": {"selector": "$.title"},
                        "coverUrl": {"selector": "$.cover"},
                    },
                },
            },
            "scraper": {"enabled": True, "urlPatterns": {"homePage": hp_entry}},
        }
        return ve.SourceSpec(
            source_id="rest-post-demo",
            bucket="en",
            config_path="config/en/rest-post-demo-config.json",
            config_version="1.0.0",
            contract_fingerprint=ve.compute_contract_fingerprint(cfg),
            enabled=True,
            config=cfg,
        )

    def _api_paged_fetch(self, seen: list[tuple[str, str]]):
        def _fake_fetch(req, pol):
            seen.append((req.method, req.url))
            page = "2" if "page=2" in req.url else "1"
            payload = json.dumps(
                {
                    "page": int(page),
                    "total": 40,
                    "data": [
                        {
                            "id": f"{page}0",
                            "title": f"Title {page}",
                            "cover": "https://img.example.test/x.jpg",
                        }
                    ],
                }
            )
            return _ok_fetch(req.url, payload)

        return _fake_fetch

    def test_api_pagination_ignores_static_scraper_post_homepage(self) -> None:
        src = self._api_source_with_homepage(
            {
                "url": "/api/search.php",
                "method": "post",
                "form": {"text": "", "page": "1"},
            }
        )
        seen: list[tuple[str, str]] = []
        plan = ve.plan_probes(src, ("home", "pagination"), ve.Limits())
        sr = ve.run_source(plan, self._api_paged_fetch(seen), ve.DefaultStageExtractor())
        pag = [s for s in sr.stages if s.name == "pagination"][0]
        self.assertTrue(any(m == "GET" and "page=2" in u for m, u in seen))
        self.assertFalse(any(m == "POST" for m, _ in seen))
        self.assertEqual(pag.metrics.get("page2MappedCount"), 1)

    def test_api_pagination_ignores_nonce_scraper_post_homepage(self) -> None:
        src = self._api_source_with_homepage(
            {
                "url": "/api/search.php",
                "method": "post",
                "form": {"_token": "{nonce}", "page": "{page}"},
            }
        )
        seen: list[tuple[str, str]] = []
        plan = ve.plan_probes(src, ("home", "pagination"), ve.Limits())
        sr = ve.run_source(plan, self._api_paged_fetch(seen), ve.DefaultStageExtractor())
        pag = [s for s in sr.stages if s.name == "pagination"][0]
        self.assertNotEqual(pag.verdict, "skipped")
        self.assertTrue(any(m == "GET" and "page=2" in u for m, u in seen))
        self.assertEqual(pag.metrics.get("page2MappedCount"), 1)

    def test_unsupported_css_syntax_marks_partial_coverage(self) -> None:
        src = _html_source(container=".card:has(img)")
        plan = ve.plan_probes(src, ("home",), ve.Limits())
        sr = ve.run_source(
            plan,
            lambda req, pol: _ok_fetch(req.url, "<html></html>"),
            ve.DefaultStageExtractor(),
        )
        st = sr.stages[0]
        self.assertEqual(st.coverage, "partial")
        self.assertEqual(st.verdict, "inconclusive")
        self.assertTrue(any(f.code == "unsupported_selector_syntax" for f in st.findings))

    def test_baseline_safe_promotion_and_diff(self) -> None:
        src = _html_source()
        healthy_stage = ve.StageReport(
            name="home",
            sample_key="default",
            engine="python_css",
            strategy="dom_list",
            coverage="complete",
            verdict="pass",
            transport=ve.TransportInfo(200, "ok", "example.test", 0, 10),
            metrics={"rawCount": 10, "mappedCount": 10, "missingIdCount": 0, "duplicateIdRatio": 0.0},
            findings=(),
        )
        healthy_report = ve.Report(
            schema_version=1,
            generated_at="2026-12-26T00:00:00Z",
            mode="live",
            limits=ve.Limits(),
            sources=(
                ve.SourceReport(
                    id=src.source_id,
                    bucket=src.bucket,
                    config_path=src.config_path,
                    config_version=src.config_version,
                    contract_fingerprint=src.contract_fingerprint,
                    stages=(healthy_stage,),
                ),
            ),
        )
        empty = ve.Baseline(schema_version=1, updated_at="", entries={})
        promoted = ve.merge_baseline(empty, healthy_report)
        self.assertEqual(len(promoted.entries), 1)

        # Blocked / partial / failed observations must NOT overwrite healthy baseline
        for bad_verdict, bad_cov in (("blocked", "none"), ("inconclusive", "none"), ("pass", "partial"), ("fail", "complete")):
            bad_stage = ve.StageReport(
                name="home",
                sample_key="default",
                engine="python_css",
                strategy="dom_list",
                coverage=bad_cov,
                verdict=bad_verdict,
                transport=ve.TransportInfo(200, "ok", "example.test", 0, 10),
                metrics={"rawCount": 0, "mappedCount": 0},
                findings=(),
            )
            bad_report = ve.Report(
                schema_version=1,
                generated_at="2026-12-26T01:00:00Z",
                mode="live",
                limits=ve.Limits(),
                sources=(
                    ve.SourceReport(
                        id=src.source_id,
                        bucket=src.bucket,
                        config_path=src.config_path,
                        config_version=src.config_version,
                        contract_fingerprint=src.contract_fingerprint,
                        stages=(bad_stage,),
                    ),
                ),
            )
            merged = ve.merge_baseline(promoted, bad_report)
            entry = next(iter(merged.entries.values()))
            self.assertEqual(entry["metrics"]["rawCount"], 10)

        # Collapse to zero triggers error drift
        zero_report = ve.Report(
            schema_version=1,
            generated_at="2026-12-26T02:00:00Z",
            mode="live",
            limits=ve.Limits(),
            sources=(
                ve.SourceReport(
                    id=src.source_id,
                    bucket=src.bucket,
                    config_path=src.config_path,
                    config_version=src.config_version,
                    contract_fingerprint=src.contract_fingerprint,
                    stages=(
                        ve.StageReport(
                            name="home",
                            sample_key="default",
                            engine="python_css",
                            strategy="dom_list",
                            coverage="complete",
                            verdict="fail",
                            transport=ve.TransportInfo(200, "ok", "example.test", 0, 10),
                            metrics={"rawCount": 0, "mappedCount": 0},
                            findings=(),
                        ),
                    ),
                ),
            ),
        )
        drifts = ve.compare_to_baseline(zero_report, promoted)
        self.assertTrue(any(d.code == "count_collapsed_to_zero" and d.severity == "error" for d in drifts))

        with tempfile.TemporaryDirectory() as tmp:
            bpath = Path(tmp) / "baseline.json"
            ve.save_baseline_atomic(bpath, promoted)
            loaded = ve.load_baseline(bpath)
            self.assertEqual(loaded.entries, promoted.entries)

    def test_exit_codes_0_1_2_3(self) -> None:
        buf = io.StringIO()
        # Exit 2: invalid invocation (including unscoped, whitespace-only, or bad profile/cohort)
        self.assertEqual(ve.main(["--sample-limit", "999"], out=buf), 2)
        self.assertEqual(ve.main(["--diff"], out=buf), 2)
        self.assertEqual(ve.main(["--json"], out=buf), 2)
        self.assertEqual(ve.main(["--id", "   ", "--json"], out=buf), 2)
        self.assertEqual(ve.main(["--lang", "  ", "--json"], out=buf), 2)
        self.assertEqual(ve.main(["--id", "demo", "--profile", "bad profile", "--json"], out=buf), 2)
        self.assertEqual(ve.main(["--id", "demo", "--cohort", "bad cohort", "--json"], out=buf), 2)

        # Exit 1: confirmed failure
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / "config" / "en"
            cfg_dir.mkdir(parents=True)
            cfg = _html_source("demo").config
            (cfg_dir / "demo-config.json").write_text(json.dumps(cfg), encoding="utf-8")

            fail_out = io.StringIO()
            code_fail = ve.main(
                ["--id", "demo", "--json"],
                root=root,
                fetcher=lambda req, pol: _ok_fetch(req.url, "<html></html>"),
                out=fail_out,
            )
            self.assertEqual(code_fail, 1)

            # Exit 3: all inconclusive / blocked
            inc_out = io.StringIO()
            blocked_res = pinned_http.FetchResult(
                status=403,
                headers={},
                effective_url="https://example.test/",
                hops=[pinned_http.Hop(url="https://example.test/", status=403)],
                body=b"",
                outcome="cf_challenge",
                marker="cf-mitigated: challenge",
            )
            code_inc = ve.main(
                ["--id", "demo", "--json"],
                root=root,
                fetcher=lambda req, pol: blocked_res,
                out=inc_out,
            )
            self.assertEqual(code_inc, 3)

            # Exit 0: healthy pass
            ok_html = '<div class="card"><a href="/manga/one"><img src="https://img.example.test/1.jpg"></a><div class="title">One Piece</div></div>'
            ok_out = io.StringIO()
            code_ok = ve.main(
                ["--id", "demo", "--json"],
                root=root,
                fetcher=lambda req, pol: _ok_fetch(req.url, ok_html),
                out=ok_out,
            )
            self.assertEqual(code_ok, 0)

    def test_baseline_sanitizes_loaded_entries_and_downgrades_partial_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bpath = Path(tmp) / "baseline.json"
            raw_baseline = {
                "schemaVersion": 1,
                "updatedAt": "2026-12-26T00:00:00Z",
                "entries": {
                    "sample|home|default|default|local": {
                        "sourceId": "sample",
                        "stage": "home",
                        "sampleKey": "default",
                        "profile": "default",
                        "cohort": "local",
                        "configVersion": "1.0.0",
                        "contractFingerprint": "abc",
                        "coverage": "complete",
                        "verdict": "pass",
                        "rawHtmlLeak": "<html>secret</html>",
                        "metrics": {
                            "rawCount": 10,
                            "mappedCount": 10,
                            "secretUrl": "https://evil.test/?token=123",
                        },
                    }
                },
            }
            bpath.write_text(json.dumps(raw_baseline), encoding="utf-8")
            loaded = ve.load_baseline(bpath)
            entry = next(iter(loaded.entries.values()))
            self.assertNotIn("rawHtmlLeak", entry)
            self.assertNotIn("secretUrl", entry["metrics"])
            self.assertIn("sample|home|default|default|local", loaded.entries)

            partial_report = ve.Report(
                schema_version=1,
                generated_at="2026-12-26T01:00:00Z",
                mode="live",
                limits=ve.Limits(),
                sources=(
                    ve.SourceReport(
                        id="sample",
                        bucket="en",
                        config_path="config/en/sample-config.json",
                        config_version="1.0.0",
                        contract_fingerprint="abc",
                        stages=(
                            ve.StageReport(
                                name="home",
                                sample_key="default",
                                engine="python_css",
                                strategy="dom_list",
                                coverage="partial",
                                verdict="inconclusive",
                                transport=ve.TransportInfo(200, "ok", "example.test", 0, 10),
                                metrics={"rawCount": 0, "mappedCount": 0},
                                findings=(),
                            ),
                        ),
                    ),
                ),
            )
            drifts = ve.compare_to_baseline(partial_report, loaded)
            self.assertTrue(all(d.severity == "info" for d in drifts))

    def test_select_sources_uses_manifest_installable_sources(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / "config" / "en"
            cfg_dir.mkdir(parents=True)
            (cfg_dir / "listed-config.json").write_text(
                json.dumps({"source": "listed", "version": "1.0.0", "enabled": True}),
                encoding="utf-8",
            )
            (cfg_dir / "unlisted-config.json").write_text(
                json.dumps({"source": "unlisted", "version": "1.0.0", "enabled": True}),
                encoding="utf-8",
            )
            manifest = {
                "schemaVersion": 2,
                "installableSources": [
                    {"id": "listed", "url": "config/en/listed-config.json"}
                ],
            }
            (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            sources, _skipped = ve.select_sources(root)
            self.assertEqual([s.source_id for s in sources], ["listed"])

    def test_slow_headers_deadline_exceeded(self) -> None:
        clock = _FakeClock(start=0.0, step=0.0)

        class _SlowHeaderConn(_FakeConnection):
            def getresponse(self) -> _FakeResponse:
                clock.t += 0.25
                return self._response

        res = pinned_http.fetch(
            pinned_http.RequestSpec(method="GET", url="https://example.com/"),
            pinned_http.FetchPolicy(deadline_seconds=0.1),
            resolve=lambda host, port: ["93.184.216.34"],
            connect=lambda ip, port, timeout, use_tls, host, ctx: _SlowHeaderConn(
                ip, port, timeout, use_tls, host, _FakeResponse(200, body=b"ok"), []
            ),
            now=clock,
        )
        self.assertEqual(res.outcome, "timeout")

    def test_unknown_css_pseudo_and_nested_jsonpath_unsupported(self) -> None:
        self.assertTrue(ve._has_unsupported_css(".card:focus-within"))
        self.assertTrue(ve._has_unsupported_css(".card:first-child"))
        self.assertTrue(ve._has_unsupported_css(".card:last-child"))
        self.assertTrue(ve._has_unsupported_css(".card:nth-child(2)"))
        self.assertTrue(ve._has_unsupported_css(".card[unclosed"))
        self.assertFalse(ve._has_unsupported_css(".card:not(.ad)"))
        self.assertTrue(ve._has_unsupported_jsonpath("$.data[*].nested[*]"))
        self.assertTrue(ve._has_unsupported_jsonpath("$.data[0]"))
        self.assertFalse(ve._has_unsupported_jsonpath("$.data[*]"))

    def test_terminal_api_page_skips_page2_fetch(self) -> None:
        cfg = {
            "source": "rest-demo",
            "version": "1.0.0",
            "enabled": True,
            "baseUrl": "https://api.example.test",
            "api": {
                "enabled": True,
                "endpoints": {
                    "allGalleries": "/items?limit=20&offset={offset}",
                    "detail": "/items/{id}",
                },
                "list": {
                    "items": "$.data[*]",
                    "pagination": {
                        "offsetMode": True,
                        "total": {"path": "$.total"},
                        "limit": {"path": "$.limit"},
                        "offset": {"path": "$.offset"},
                        "pageSize": 20,
                    },
                    "fields": {
                        "id": {"selector": "$.id"},
                        "title": {"selector": "$.title"},
                        "coverUrl": {"selector": "$.cover"},
                    },
                },
            },
        }
        src = ve.SourceSpec(
            source_id="rest-demo",
            bucket="en",
            config_path="config/en/rest-demo-config.json",
            config_version="1.0.0",
            contract_fingerprint=ve.compute_contract_fingerprint(cfg),
            enabled=True,
            config=cfg,
        )
        payload = json.dumps(
            {
                "total": 1,
                "limit": 20,
                "offset": 0,
                "data": [{"id": "1", "title": "Only One", "cover": "https://img.example.test/1.jpg"}],
            }
        )
        calls: list[str] = []

        def _fake_fetch(req, pol):
            calls.append(req.url)
            return _ok_fetch(req.url, payload)

        plan = ve.plan_probes(src, ("home", "pagination"), ve.Limits())
        sr = ve.run_source(plan, _fake_fetch, ve.DefaultStageExtractor())
        self.assertEqual(len(calls), 1)
        pag = [s for s in sr.stages if s.name == "pagination"][0]
        self.assertFalse(pag.metrics["hasNextPage"])
        self.assertEqual(pag.verdict, "pass")

    def test_baseline_rejects_arbitrary_metadata_and_timestamps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bpath = Path(tmp) / "baseline.json"
            raw = {
                "schemaVersion": 1,
                "updatedAt": "secret-token-value",
                "entries": {
                    "tampered-raw-key": {
                        "sourceId": "sample",
                        "stage": "home",
                        "sampleKey": "default",
                        "profile": "default",
                        "cohort": "local",
                        "configVersion": "not-semver",
                        "contractFingerprint": "secret-short",
                        "engine": "arbitrary-engine",
                        "strategy": "arbitrary-strategy",
                        "updatedAt": "not-iso-utc",
                        "coverage": "complete",
                        "verdict": "pass",
                        "metrics": {"rawCount": 5},
                    }
                },
            }
            bpath.write_text(json.dumps(raw), encoding="utf-8")
            loaded = ve.load_baseline(bpath)
            self.assertEqual(loaded.updated_at, "")
            self.assertNotIn("tampered-raw-key", loaded.entries)
            entry = loaded.entries["sample|home|default|default|local"]
            for dropped in ("configVersion", "contractFingerprint", "engine", "strategy", "updatedAt"):
                self.assertNotIn(dropped, entry)

    def test_terminal_pagination_propagates_partial_home_coverage(self) -> None:
        cfg = {
            "source": "rest-partial",
            "version": "1.0.0",
            "enabled": True,
            "baseUrl": "https://api.example.test",
            "api": {
                "enabled": True,
                "endpoints": {"allGalleries": "/items?limit=20&offset={offset}"},
                "list": {
                    "items": "$.data[*]",
                    "pagination": {
                        "offsetMode": True,
                        "total": {"path": "$.total"},
                        "limit": {"path": "$.limit"},
                        "offset": {"path": "$.offset"},
                    },
                    "fields": {
                        "id": {"selector": "$.id"},
                        "title": {"selector": "$.title"},
                        "coverUrl": {"type": "coverBuilder"},
                    },
                },
            },
        }
        src = ve.SourceSpec(
            source_id="rest-partial",
            bucket="en",
            config_path="config/en/rest-partial-config.json",
            config_version="1.0.0",
            contract_fingerprint=ve.compute_contract_fingerprint(cfg),
            enabled=True,
            config=cfg,
        )
        payload = json.dumps({"total": 1, "limit": 20, "offset": 0, "data": [{"id": "1", "title": "One"}]})
        plan = ve.plan_probes(src, ("home", "pagination"), ve.Limits())
        sr = ve.run_source(plan, lambda req, pol: _ok_fetch(req.url, payload), ve.DefaultStageExtractor())
        pag = [s for s in sr.stages if s.name == "pagination"][0]
        self.assertEqual(pag.coverage, "partial")

    def test_slow_body_read_interrupts_at_deadline(self) -> None:
        import time as _time

        class _SlowBodyResp(_FakeResponse):
            def read(self, amt: int = -1) -> bytes:
                _time.sleep(0.3)
                return b"late"

        start = _time.monotonic()
        res = pinned_http.fetch(
            pinned_http.RequestSpec(method="GET", url="https://example.com/"),
            pinned_http.FetchPolicy(deadline_seconds=0.05),
            resolve=lambda host, port: ["93.184.216.34"],
            connect=_make_connector([_SlowBodyResp(200)], []),
        )
        elapsed = _time.monotonic() - start
        self.assertEqual(res.outcome, "timeout")
        self.assertLess(elapsed, 0.25)

    def test_socketpair_chunked_drip_aborts_socket_near_deadline(self) -> None:
        import socket as _socket
        import threading as _threading
        import time as _time

        client_sock, server_sock = _socket.socketpair()
        peer_closed = _threading.Event()

        def _drip_server() -> None:
            try:
                server_sock.settimeout(1.0)
                server_sock.recv(4096)
                server_sock.sendall(
                    b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
                )
                for byte in (b"1", b"0", b"\r"):
                    _time.sleep(0.06)
                    try:
                        server_sock.sendall(byte)
                    except OSError:
                        peer_closed.set()
                        return
                # Keep checking if peer closed our connection
                _time.sleep(0.05)
                try:
                    data = server_sock.recv(16)
                    if not data:
                        peer_closed.set()
                except OSError:
                    peer_closed.set()
            finally:
                try:
                    server_sock.close()
                except OSError:
                    pass

        srv = _threading.Thread(target=_drip_server, daemon=True)
        srv.start()

        class _SocketPairConn(http.client.HTTPConnection):
            def connect(self) -> None:
                self.sock = client_sock

        start = _time.monotonic()
        res = pinned_http.fetch(
            pinned_http.RequestSpec(method="GET", url="http://example.com/stream"),
            pinned_http.FetchPolicy(deadline_seconds=0.1),
            resolve=lambda host, port: ["93.184.216.34"],
            connect=lambda ip, port, timeout, use_tls, host, ctx: _SocketPairConn(
                ip, port=port, timeout=timeout
            ),
        )
        elapsed = _time.monotonic() - start
        srv.join(timeout=1.0)
        self.assertEqual(res.outcome, "timeout")
        self.assertLess(elapsed, 0.2)
        self.assertTrue(peer_closed.is_set())

    def test_pinned_https_recomputes_deadline_between_tcp_and_tls(self) -> None:
        import time as _time

        timeouts_seen: list[float] = []

        class _FakeSock:
            def settimeout(self, t: float) -> None:
                timeouts_seen.append(t)

            def close(self) -> None:
                pass

        class _FakeSSLContext:
            def wrap_socket(self, sock, server_hostname=None):
                raise AssertionError("wrap_socket must not run after deadline expired")

        clock = _FakeClock(start=0.0, step=0.0)

        def _slow_tcp(addr, timeout, source_address=None):
            clock.t += 0.08
            return _FakeSock()

        conn = pinned_http.PinnedHTTPSConnection(
            connect_ip="93.184.216.34",
            server_hostname="example.com",
            port=443,
            timeout=0.1,
            context=_FakeSSLContext(),
            deadline_at=0.1,
            now=clock,
        )
        # First verify remaining budget is reduced (0.1 - 0.08 = 0.02) when wrapping
        wrap_timeouts: list[float] = []

        class _CheckingSSLContext:
            def wrap_socket(self, sock, server_hostname=None):
                wrap_timeouts.extend(timeouts_seen)
                return sock

        conn_ok = pinned_http.PinnedHTTPSConnection(
            connect_ip="93.184.216.34",
            server_hostname="example.com",
            port=443,
            timeout=0.1,
            context=_CheckingSSLContext(),
            deadline_at=0.1,
            now=clock,
        )
        with mock.patch("socket.create_connection", side_effect=_slow_tcp):
            conn_ok.connect()
        self.assertTrue(wrap_timeouts)
        self.assertLess(wrap_timeouts[0], 0.03)

        # Now verify expired deadline after TCP aborts before wrap_socket
        clock.t = 0.05
        with mock.patch("socket.create_connection", side_effect=_slow_tcp):
            with self.assertRaises(TimeoutError):
                conn.connect()

    def test_fetch_recomputes_timeout_after_connect_before_request_send(self) -> None:
        clock = _FakeClock(start=0.0, step=0.0)
        sock_timeouts: list[float] = []

        class _MockSock:
            def settimeout(self, t: float) -> None:
                sock_timeouts.append(t)

            def close(self) -> None:
                pass

        class _LazyConn(_FakeConnection):
            def connect(self) -> None:
                clock.t += 0.075
                self.sock = _MockSock()

        res = pinned_http.fetch(
            pinned_http.RequestSpec(method="GET", url="https://example.com/"),
            pinned_http.FetchPolicy(deadline_seconds=0.1),
            resolve=lambda host, port: ["93.184.216.34"],
            connect=lambda ip, port, timeout, use_tls, host, ctx: _LazyConn(
                ip, port, timeout, use_tls, host, _FakeResponse(200, body=b"ok"), []
            ),
            now=clock,
        )
        self.assertEqual(res.outcome, "ok")
        self.assertTrue(sock_timeouts)
        self.assertLess(sock_timeouts[0], 0.03)

    def test_pagination_unmapped_page2_fails(self) -> None:
        facts = ve.ExtractionFacts(
            stage="pagination",
            sample_key="page-2",
            engine="python_css",
            strategy="paged_route",
            coverage="complete",
            transport=ve.TransportInfo(200, "ok", "example.test", 0, 10),
            metrics={
                "paginationMode": "paged_route",
                "hasNextPage": True,
                "nextUrlValid": True,
                "nextIsSelfLink": False,
                "page2RawCount": 3,
                "page2MappedCount": 0,
            },
        )
        report = ve.evaluate("pagination", facts)
        self.assertEqual(report.verdict, "fail")
        self.assertTrue(any(f.code == "pagination_unmapped_page2" for f in report.findings))


if __name__ == "__main__":
    unittest.main()
