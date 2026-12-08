#!/usr/bin/env python3
"""Contract tests for ``ui.videoLayout`` <-> ``meta.videoLayout`` (Task 1).

Run from the repo root::

    PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s scripts -p test_video_layout_contract.py

Covers the video-layout contract across the three gates:
  * absence means "no override" (manifest must not carry the key)
  * valid enum ``none|poster|tube`` (explicit ``none`` is synced, not dropped)
  * mistyped values fail schema (both engines) and conformance with a
    diagnostic naming the path and source
  * ``refresh_manifest.py`` mirrors add/change/remove on update and
    reports drift under ``--check`` while keeping the SHA-256 checksum
    over the raw config bytes
"""

import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import check_conformance as cc  # noqa: E402
import refresh_manifest as rm  # noqa: E402
import validate_schema as vs  # noqa: E402

LAYOUTS = ("none", "poster", "tube")


def _config_bytes(cfg):
    return json.dumps(cfg, indent=4, ensure_ascii=False).encode("utf-8") + b"\n"


def _write_fixture(tmp, cfg, meta_extra=None):
    """Write config/id/vidsrc-config.json + manifest.json into tmp."""
    raw = _config_bytes(cfg)
    cfg_dir = os.path.join(tmp, "config", "id")
    os.makedirs(cfg_dir, exist_ok=True)
    with open(os.path.join(cfg_dir, "vidsrc-config.json"), "wb") as f:
        f.write(raw)
    meta = {
        "language": "id",
        "bypassStatus": "none",
        "requiresBypass": False,
        "sizeKb": round(len(raw) / 1024),
    }
    if meta_extra:
        meta.update(meta_extra)
    manifest = {
        "installableSources": [{
            "id": "vidsrc",
            "version": cfg.get("version", "1.0.0"),
            "url": "config/id/vidsrc-config.json",
            "meta": meta,
            "checksum": hashlib.sha256(raw).hexdigest(),
        }],
    }
    with open(os.path.join(tmp, "manifest.json"), "w",
              encoding="utf-8") as f:
        json.dump(manifest, f, indent=4, ensure_ascii=False)
        f.write("\n")
    return raw


def _run_refresh(check):
    argv = ["refresh_manifest.py", "--check"] if check else [
        "refresh_manifest.py"]
    with mock.patch.object(sys, "argv", argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = rm.main()
    return code, buf.getvalue()


def _read_manifest(tmp):
    with open(os.path.join(tmp, "manifest.json"), encoding="utf-8") as f:
        return json.load(f)


class VideoLayoutContractTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cwd = os.getcwd()
        self.addCleanup(os.chdir, self.cwd)
        os.chdir(self.tmp.name)
        self.schema = vs.load_schema(vs.SCHEMA_PATH)
        _, self.builtin = vs.make_engine("builtin", self.schema)

    def base_cfg(self, **ui_extra):
        cfg = {"source": "vidsrc", "version": "1.0.0",
               "baseUrl": "https://example.com",
               "enabled": True, "defaultLanguage": "id",
               "idType": "slug",
               "ui": {"displayName": "Vid"},
               "features": {},
               "scraper": {"urlPatterns": {}, "selectors": {}}}
        cfg["ui"].update(ui_extra)
        return cfg

    def check_clean(self, cfg, meta_extra=None):
        raw = _write_fixture(self.tmp.name, cfg, meta_extra)
        code, _ = _run_refresh(check=True)
        return code, raw

    # absence ---------------------------------------------------------
    def test_absence_needs_no_key(self):
        cfg = self.base_cfg()
        self.assertIsNone(rm.desired_video_layout(cfg))
        self.assertEqual(cc._rule_video_layout(cfg, "p"), [])
        self.assertEqual(self.builtin(cfg), [])
        code, _ = self.check_clean(cfg)
        self.assertEqual(code, 0)

    # valid enum ------------------------------------------------------
    def test_valid_layouts_mirror_add(self):
        for layout in LAYOUTS:
            with self.subTest(layout=layout):
                cfg = self.base_cfg(videoLayout=layout)
                self.assertEqual(rm.desired_video_layout(cfg), layout)
                self.assertEqual(
                    cc._rule_video_layout(cfg, "config/id/x-config.json"),
                    [])
                self.assertEqual(self.builtin(cfg), [])
                code, _ = self.check_clean(cfg)
                self.assertNotEqual(code, 0)  # drift: key missing
                write_code, _ = _run_refresh(check=False)
                self.assertEqual(write_code, 0)
                meta = _read_manifest(self.tmp.name)[
                    "installableSources"][0]["meta"]
                self.assertEqual(meta.get("videoLayout"), layout)
                code, _ = _run_refresh(check=True)
                self.assertEqual(code, 0)

    def test_mirror_change(self):
        cfg = self.base_cfg(videoLayout="poster")
        code, _ = self.check_clean(cfg, {"videoLayout": "tube"})
        self.assertNotEqual(code, 0)
        self.assertEqual(_run_refresh(check=False)[0], 0)
        meta = _read_manifest(self.tmp.name)[
            "installableSources"][0]["meta"]
        self.assertEqual(meta.get("videoLayout"), "poster")
        self.assertEqual(_run_refresh(check=True)[0], 0)

    def test_mirror_remove(self):
        cfg = self.base_cfg()
        code, _ = self.check_clean(cfg, {"videoLayout": "poster"})
        self.assertNotEqual(code, 0)
        self.assertEqual(_run_refresh(check=False)[0], 0)
        meta = _read_manifest(self.tmp.name)[
            "installableSources"][0]["meta"]
        self.assertNotIn("videoLayout", meta)
        self.assertEqual(_run_refresh(check=True)[0], 0)

    def test_explicit_none_is_synced_not_dropped(self):
        cfg = self.base_cfg(videoLayout="none")
        code, _ = self.check_clean(cfg)
        self.assertNotEqual(code, 0)
        self.assertEqual(_run_refresh(check=False)[0], 0)
        meta = _read_manifest(self.tmp.name)[
            "installableSources"][0]["meta"]
        self.assertEqual(meta.get("videoLayout"), "none")
        self.assertEqual(_run_refresh(check=True)[0], 0)

    # invalid values --------------------------------------------------
    def test_invalid_enum_rejected(self):
        cfg = self.base_cfg(videoLayout="wide")
        self.assertIsNone(rm.desired_video_layout(cfg))
        self.assertNotEqual(self.builtin(cfg), [])
        violations = cc._rule_video_layout(
            cfg, "config/id/vidsrc-config.json")
        self.assertEqual(len(violations), 1)
        self.assertIn("config/id/vidsrc-config.json", violations[0])
        self.assertIn("vidsrc", violations[0])

    def test_invalid_type_rejected(self):
        for bad in (3, True, None, ["poster"]):
            with self.subTest(bad=bad):
                cfg = self.base_cfg(videoLayout=bad)
                self.assertIsNone(rm.desired_video_layout(cfg))
                self.assertNotEqual(self.builtin(cfg), [])
                violations = cc._rule_video_layout(
                    cfg, "config/id/vidsrc-config.json")
                self.assertEqual(len(violations), 1)

    # checksum + parity ------------------------------------------------
    def test_checksum_is_sha256_of_raw_bytes(self):
        cfg = self.base_cfg(videoLayout="tube")
        raw = _write_fixture(self.tmp.name, cfg,
                             {"videoLayout": "poster"})
        self.assertEqual(_run_refresh(check=False)[0], 0)
        entry = _read_manifest(self.tmp.name)["installableSources"][0]
        self.assertEqual(entry["checksum"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(entry["meta"].get("videoLayout"), "tube")

    def test_schema_engine_parity(self):
        try:
            import jsonschema  # noqa: F401
        except ImportError:
            self.skipTest("jsonschema not installed")
        _, ref = vs.make_engine("jsonschema", self.schema)
        cases = [self.base_cfg(),
                 self.base_cfg(videoLayout="poster"),
                 self.base_cfg(videoLayout="wide"),
                 self.base_cfg(videoLayout=3)]
        for cfg in cases:
            with self.subTest(cfg=cfg.get("ui")):
                self.assertEqual(bool(ref(cfg)), bool(self.builtin(cfg)))

    def test_conformance_keeps_r1_r9(self):
        ids = [rule for rule, _ in cc.STATIC_RULES]
        self.assertEqual(ids[:9],
                         ["R1", "R2", "R3", "R4", "R5",
                          "R6", "R7", "R8", "R9"])
        self.assertIn("R10", ids)


if __name__ == "__main__":
    unittest.main()
