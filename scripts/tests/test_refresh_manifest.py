#!/usr/bin/env python3
"""Focused unit tests for refresh_manifest.py mirroring rules."""

import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

SCRIPTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import refresh_manifest as rm


def _config_bytes(cfg):
    return json.dumps(cfg, indent=4, ensure_ascii=False).encode("utf-8") + b"\n"


def _write_fixture(tmp, cfg, entry_extra=None, meta_extra=None):
    raw = _config_bytes(cfg)
    cfg_dir = os.path.join(tmp, "config", "id")
    os.makedirs(cfg_dir, exist_ok=True)
    with open(os.path.join(cfg_dir, "sample-config.json"), "wb") as f:
        f.write(raw)
    meta = {
        "language": "id",
        "bypassStatus": "none",
        "requiresBypass": False,
        "exposure": "sfw",
        "sizeKb": round(len(raw) / 1024),
    }
    if meta_extra:
        meta.update(meta_extra)
    entry = {
        "id": "sample",
        "version": cfg.get("version", "1.0.0"),
        "url": "config/id/sample-config.json",
        "meta": meta,
        "checksum": hashlib.sha256(raw).hexdigest(),
    }
    if entry_extra:
        entry.update(entry_extra)
    manifest = {"installableSources": [entry]}
    with open(os.path.join(tmp, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=4, ensure_ascii=False)
        f.write("\n")
    return raw


def _run_refresh(check):
    argv = ["refresh_manifest.py", "--check"] if check else ["refresh_manifest.py"]
    with mock.patch.object(sys, "argv", argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = rm.main()
    return code, buf.getvalue()


def _read_entry(tmp):
    with open(os.path.join(tmp, "manifest.json"), encoding="utf-8") as f:
        return json.load(f)["installableSources"][0]


class RefreshManifestMirrorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cwd = os.getcwd()
        self.addCleanup(os.chdir, self.cwd)
        os.chdir(self.tmp.name)

    def _base_cfg(self, features=None, enabled=True):
        cfg = {
            "source": "sample",
            "version": "1.0.0",
            "baseUrl": "https://example.com",
            "enabled": enabled,
            "defaultLanguage": "id",
            "idType": "slug",
            "ui": {"displayName": "Sample", "exposure": "sfw"},
            "scraper": {"urlPatterns": {}, "selectors": {}},
        }
        if features is not None:
            cfg["features"] = features
        return cfg

    def test_desired_supports_search_strict_bool(self):
        self.assertIs(rm.desired_supports_search({"features": {"search": True}}), True)
        self.assertIs(rm.desired_supports_search({"features": {"search": False}}), False)
        self.assertIs(rm.desired_supports_search({"features": {}}), False)
        self.assertIs(rm.desired_supports_search({}), False)
        self.assertIs(rm.desired_supports_search({"features": None}), False)
        self.assertIs(rm.desired_supports_search({"features": ["search"]}), False)
        for non_bool in (1, 0, "true", "false", None, [], {}):
            with self.subTest(value=non_bool):
                self.assertIs(
                    rm.desired_supports_search({"features": {"search": non_bool}}),
                    False,
                )

    def test_supports_search_sync_and_check_cases(self):
        cases = (
            ("true", {"search": True}, True),
            ("false", {"search": False}, False),
            ("omitted_key", {}, False),
            ("omitted_features", None, False),
            ("non_dict_features", ["search"], False),
            ("non_bool_int", {"search": 1}, False),
            ("non_bool_str", {"search": "true"}, False),
            ("non_bool_none", {"search": None}, False),
        )
        for label, features, expected in cases:
            with self.subTest(case=label):
                cfg = self._base_cfg(features=features)
                _write_fixture(self.tmp.name, cfg)
                check_before, out_before = _run_refresh(check=True)
                self.assertNotEqual(check_before, 0)
                self.assertIn("supportsSearch drift", out_before)

                write_code, _ = _run_refresh(check=False)
                self.assertEqual(write_code, 0)
                meta = _read_entry(self.tmp.name)["meta"]
                self.assertIs(meta["supportsSearch"], expected)

                check_after, _ = _run_refresh(check=True)
                self.assertEqual(check_after, 0)

    def test_supports_search_rejects_non_bool_in_manifest(self):
        cfg = self._base_cfg(features={"search": True})
        _write_fixture(self.tmp.name, cfg, meta_extra={"supportsSearch": 1})
        code, out = _run_refresh(check=True)
        self.assertNotEqual(code, 0)
        self.assertIn("supportsSearch drift", out)

    def test_enabled_false_mirroring_preserved(self):
        cfg_disabled = self._base_cfg(features={"search": False}, enabled=False)
        _write_fixture(self.tmp.name, cfg_disabled)
        code, out = _run_refresh(check=True)
        self.assertNotEqual(code, 0)
        self.assertIn("enabled drift", out)

        self.assertEqual(_run_refresh(check=False)[0], 0)
        entry = _read_entry(self.tmp.name)
        self.assertIs(entry.get("enabled"), False)
        self.assertIs(entry["meta"]["supportsSearch"], False)
        self.assertEqual(_run_refresh(check=True)[0], 0)

        cfg_enabled = self._base_cfg(features={"search": True}, enabled=True)
        _write_fixture(
            self.tmp.name,
            cfg_enabled,
            entry_extra={"enabled": False},
            meta_extra={"supportsSearch": False},
        )
        code, out = _run_refresh(check=True)
        self.assertNotEqual(code, 0)
        self.assertIn("enabled drift", out)
        self.assertIn("supportsSearch drift", out)

        self.assertEqual(_run_refresh(check=False)[0], 0)
        entry = _read_entry(self.tmp.name)
        self.assertNotIn("enabled", entry)
        self.assertIs(entry["meta"]["supportsSearch"], True)
        self.assertEqual(_run_refresh(check=True)[0], 0)


if __name__ == "__main__":
    unittest.main()
