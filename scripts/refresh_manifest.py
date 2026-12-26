#!/usr/bin/env python3
"""Sync kuron-extensions manifest.json from config/ files.

Run from the repo root::

    python3 scripts/refresh_manifest.py          # rewrite checksum/sizeKb/version/lastUpdated
    python3 scripts/refresh_manifest.py --check  # report only, exit 1 on issues

Rules enforced (see .agents/skills/kuron-source-config/SKILL.md):
  - one source id lives in exactly one language bucket (config/new/ is staging)
  - filename <id>-config.json matches the "source" field inside
  - file version is strict semver and is synced INTO the manifest entry
  - checksum/sizeKb/lastUpdated are generated, never hand-edited
  - meta.maintenance/meta.maintenanceMessage mirror the config file
    (Refs #60: a stale manual override in manifest.json is drift, not truth)
  - entry.enabled is set to false when config has enabled=false (omitted otherwise)
  - meta.supportsSearch mirrors features.search strictly as a boolean (false if omitted/non-bool)
  - meta.bypassStatus/meta.requiresBypass are derived from
    network.requiresBypass/network.cloudflare (Refs #63); meta keys are
    additive so the minimumAppVersion contract with kuron-mobile is kept
"""

import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone, timedelta

SEMVER = re.compile(r"^\d+\.\d+\.\d+$")
ISO_639_1 = re.compile(r"^[a-z]{2}$")
BUCKETS = ("id", "en", "ja", "vi", "ch", "global")
MANIFEST_URL = "https://raw.githubusercontent.com/shirokun20/kuron-extensions/main/manifest.json"
RAW_BASE_URL = "https://raw.githubusercontent.com/shirokun20/kuron-extensions/main"
# Refs #63: bypass states exported to every manifest meta entry.
BYPASS_NONE = "none"
BYPASS_LAZY = "lazy"
BYPASS_TURNSTILE = "turnstile"


def desired_maintenance(cfg, source):
    """(maintenance, maintenanceMessage|None) the manifest must mirror.

    Refs #60: the config file is the source of truth. A manifest entry
    carrying maintenance=true while the config says otherwise is drift.
    """
    if cfg.get("maintenance") is True:
        msg = cfg.get("maintenanceMessage") or (
            "%s sedang dalam perbaikan, mohon tunggu" % source
        )
        return True, msg
    return False, None


def desired_bypass(cfg):
    """(bypassStatus, requiresBypass) derived from network/cloudflare blocks.

    Refs #63: `requiresBypass: true` (or cloudflare.bypassEnabled) means the
    source needs a lazy bypass before install; an explicit turnstile block
    upgrades that to `turnstile`. Everything else is `none`.
    """
    net = cfg.get("network") or {}
    cf = net.get("cloudflare") or {}
    turnstile = net.get("turnstile") or cf.get("turnstile") or {}
    if isinstance(turnstile, dict) and turnstile.get("enabled") is True:
        return BYPASS_TURNSTILE, True
    if net.get("requiresBypass") is True or cf.get("bypassEnabled") is True:
        return BYPASS_LAZY, True
    return BYPASS_NONE, False


def desired_supports_search(cfg):
    """Return strict bool reflecting config.features.search (defaults to False)."""
    features = cfg.get("features")
    if not isinstance(features, dict):
        return False
    return features.get("search") is True
STAGING = os.path.join("config", "new")
BUCKET_ORDER = {b: i for i, b in enumerate(BUCKETS)}


def load_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def entry_key(e):
    url = e.get("url", "")
    parts = url.split("/")
    bucket = parts[1] if len(parts) > 1 else ""
    return (BUCKET_ORDER.get(bucket, 99), e.get("id", ""))


VIDEO_LAYOUTS = ("none", "poster", "tube")


def desired_video_layout(cfg):
    """Return ui.videoLayout if valid enum string, else None."""
    ui = cfg.get("ui")
    if not isinstance(ui, dict):
        return None
    val = ui.get("videoLayout")
    if isinstance(val, str) and val in VIDEO_LAYOUTS:
        return val
    return None

WATCH_ROLES = ("anime", "movie", "adult")
EXPOSURES = ("sfw", "mixedAdult", "adult")
CONTENT_MODES = ("read", "stream", "hybrid")


def desired_watch_role(cfg):
    """Return ui.watchRole if valid enum string, else None."""
    ui = cfg.get("ui")
    if not isinstance(ui, dict):
        return None
    val = ui.get("watchRole")
    if isinstance(val, str) and val in WATCH_ROLES:
        return val
    return None


def desired_exposure(cfg):
    """Return ui.exposure if valid enum string, else None."""
    ui = cfg.get("ui")
    if not isinstance(ui, dict):
        return None
    val = ui.get("exposure")
    if isinstance(val, str) and val in EXPOSURES:
        return val
    return None


def desired_content_mode(cfg):
    """Return ui.contentMode if valid enum string, else None."""
    ui = cfg.get("ui")
    if not isinstance(ui, dict):
        return None
    val = ui.get("contentMode")
    if isinstance(val, str) and val in CONTENT_MODES:
        return val
    return None


def desired_languages(cfg):
    """Return normalized ui.languages list (['all'] or ISO 639-1 codes), else None."""
    ui = cfg.get("ui")
    if not isinstance(ui, dict):
        return None
    val = ui.get("languages")
    if not isinstance(val, list) or not val or not all(isinstance(x, str) for x in val):
        return None
    if val == ["all"]:
        return ["all"]
    if len(val) == len(set(val)) and all(ISO_639_1.match(x) for x in val):
        return list(val)
    return None


def desired_required_primitives(cfg):
    """Return top-level requiredPrimitives list if non-empty string list, else None."""
    val = cfg.get("requiredPrimitives")
    if isinstance(val, list) and val and all(isinstance(x, str) and x for x in val):
        return list(val)
    return None


def desired_schema_version(cfg):
    """Return normalized cfg.schemaVersion string if present, else None."""
    val = cfg.get("schemaVersion")
    if isinstance(val, str) and val:
        return val
    if isinstance(val, int) and not isinstance(val, bool):
        return f"{val}.0"
    return None


def desired_min_app_version(cfg):
    """Return cfg.minAppVersion if valid semver string, else None."""
    val = cfg.get("minAppVersion")
    if isinstance(val, str) and SEMVER.match(val):
        return val
    return None


def desired_icon_url(cfg, existing_icon, source):
    """Return canonical relative iconUrl (preserving existing non-empty iconUrl)."""
    if isinstance(existing_icon, str) and existing_icon:
        return existing_icon
    ui = cfg.get("ui") if isinstance(cfg.get("ui"), dict) else {}
    icon_path = ui.get("iconPath")
    if isinstance(icon_path, str) and icon_path:
        return icon_path[2:] if icon_path.startswith("./") else icon_path
    fallback = f"images/{source}.png"
    return fallback if os.path.exists(fallback) else None


def main():
    check_only = "--check" in sys.argv
    errors, warnings = [], []

    try:
        manifest = load_json("manifest.json")
    except (OSError, ValueError) as e:
        print(f"ERROR: cannot read manifest.json: {e}")
        return 2
    now_iso = datetime.now(timezone(timedelta(hours=7))).isoformat()
    has_root_schema = "schemaVersion" in manifest
    if check_only and has_root_schema:
        if manifest.get("manifestUrl") != MANIFEST_URL:
            errors.append(
                f"manifest: manifestUrl drift ({manifest.get('manifestUrl')!r} != {MANIFEST_URL!r})"
            )
        if manifest.get("rawBaseUrl") != RAW_BASE_URL:
            errors.append(
                f"manifest: rawBaseUrl drift ({manifest.get('rawBaseUrl')!r} != {RAW_BASE_URL!r})"
            )
    entries = {}
    for e in manifest.get("installableSources", []):
        if e.get("id") in entries:
            errors.append(f"manifest: duplicate id {e.get('id')!r} — delete the stale entry, then re-run")
        entries[e["id"]] = e

    # Collect config files per bucket (staging excluded from manifest).
    files = {}
    for bucket in BUCKETS:
        d = os.path.join("config", bucket)
        if not os.path.isdir(d):
            continue
        for name in sorted(os.listdir(d)):
            if not name.endswith(".json"):
                continue
            files[os.path.join(d, name)] = bucket

    seen_ids = {}
    synced = 0
    for path, bucket in sorted(files.items()):
        try:
            with open(path, "rb") as f:
                raw = f.read()
            cfg = json.loads(raw.decode("utf-8"))
        except (OSError, ValueError) as e:
            errors.append(f"{path}: unreadable ({e})")
            continue

        source = cfg.get("source")
        if os.path.basename(path) != f"{source}-config.json":
            errors.append(f"{path}: filename does not match \"source\"={source!r}")
        if source in seen_ids:
            errors.append(
                f"{path}: duplicate id {source!r} "
                f"(also in config/{seen_ids[source]}/) — keep one, delete the other"
            )
        seen_ids[source] = bucket

        version = str(cfg.get("version", ""))
        if not SEMVER.match(version):
            errors.append(f"{path}: version {version!r} is not MAJOR.MINOR.PATCH")
            continue

        entry = entries.get(source)
        if entry is None:
            errors.append(
                f"{path}: no installableSources entry for {source!r} "
                "(add it to manifest.json manually, then re-run)"
            )
            continue

        if entry.get("url", "") != path:
            errors.append(
                f"{path}: orphan path — {source!r} is registered as "
                f"{entry.get('url')!r} (duplicate across buckets?)"
            )
            continue

        digest = hashlib.sha256(raw).hexdigest()
        size_kb = round(len(raw) / 1024)
        want_maint, want_msg = desired_maintenance(cfg, source)
        want_disabled = cfg.get("enabled") is False
        want_supports_search = desired_supports_search(cfg)
        want_bypass, want_requires = desired_bypass(cfg)
        want_layout = desired_video_layout(cfg)
        want_role = desired_watch_role(cfg)
        want_exposure = desired_exposure(cfg)
        want_content_mode = desired_content_mode(cfg)
        want_languages = desired_languages(cfg)
        want_primitives = desired_required_primitives(cfg)
        want_schema_ver = desired_schema_version(cfg)
        want_min_app = desired_min_app_version(cfg)
        meta = entry["meta"]
        ui = cfg.get("ui") if isinstance(cfg.get("ui"), dict) else {}
        want_display_name = meta.get("displayName") or ui.get("displayName") or cfg.get("displayName")
        want_description = meta.get("description") or ui.get("description")
        want_icon_url = desired_icon_url(cfg, meta.get("iconUrl"), source)
        want_content_type = cfg.get("contentType") or meta.get("contentType")
        features = cfg.get("features") if isinstance(cfg.get("features"), dict) else {}
        want_requires_auth = meta["requiresAuth"] if "requiresAuth" in meta else bool(features.get("supportsAuth", False))
        want_requires_special = meta["requiresSpecialAdapter"] if "requiresSpecialAdapter" in meta else bool(cfg.get("requiresSpecialAdapter", False))
        maint_ok = (
            (meta.get("maintenance") is True and
             meta.get("maintenanceMessage") == want_msg)
            if want_maint else
            ("maintenance" not in meta and "maintenanceMessage" not in meta)
        )
        enabled_ok = (
            (entry.get("enabled") is False)
            if want_disabled else
            ("enabled" not in entry)
        )
        supports_search_ok = meta.get("supportsSearch") is want_supports_search
        bypass_ok = (
            meta.get("bypassStatus") == want_bypass
            and meta.get("requiresBypass") is want_requires
        )
        layout_ok = (
            meta.get("videoLayout") == want_layout
            if want_layout is not None else
            ("videoLayout" not in meta)
        )
        role_ok = (
            meta.get("watchRole") == want_role
            if want_role is not None else
            ("watchRole" not in meta)
        )
        exposure_ok = (
            meta.get("exposure") == want_exposure
            if want_exposure is not None else
            ("exposure" not in meta)
        )
        content_mode_ok = (
            meta.get("contentMode") == want_content_mode
            if want_content_mode is not None else
            ("contentMode" not in meta)
        )
        languages_ok = (
            meta.get("languages") == want_languages
            if want_languages is not None else
            ("languages" not in meta)
        )
        primitives_ok = (
            meta.get("requiredPrimitives") == want_primitives
            if want_primitives is not None else
            ("requiredPrimitives" not in meta)
        )
        schema_ver_ok = (
            meta.get("schemaVersion") == want_schema_ver
            if want_schema_ver is not None else
            ("schemaVersion" not in meta)
        )
        min_app_ok = (
            entry.get("minAppVersion") == want_min_app
            if want_min_app is not None else
            ("minAppVersion" not in entry)
        )
        core_meta_ok = (
            meta.get("displayName") == want_display_name
            and meta.get("description") == want_description
            and meta.get("iconUrl") == want_icon_url
            and meta.get("contentType") == want_content_type
            and meta.get("requiresAuth") is want_requires_auth
            and meta.get("requiresSpecialAdapter") is want_requires_special
        )
        version_or_checksum_changed = (
            entry.get("version") != version
            or entry.get("checksum") != digest
        )
        need_updated_at = has_root_schema and (
            version_or_checksum_changed
            or not isinstance(entry.get("updatedAt"), str)
            or not entry.get("updatedAt")
        )
        if not check_only:
            if (
                version_or_checksum_changed
                or meta.get("sizeKb") != size_kb
                or not maint_ok
                or not enabled_ok
                or not supports_search_ok
                or not bypass_ok
                or not layout_ok
                or not role_ok
                or not exposure_ok
                or not content_mode_ok
                or not languages_ok
                or not primitives_ok
                or not schema_ver_ok
                or not min_app_ok
                or not core_meta_ok
                or need_updated_at
            ):
                if need_updated_at:
                    entry["updatedAt"] = now_iso
                entry["version"] = version
                entry["checksum"] = digest
                if want_disabled:
                    entry["enabled"] = False
                else:
                    entry.pop("enabled", None)
                if want_min_app is not None:
                    entry["minAppVersion"] = want_min_app
                else:
                    entry.pop("minAppVersion", None)
                meta["sizeKb"] = size_kb
                if want_display_name is not None:
                    meta["displayName"] = want_display_name
                if want_description is not None:
                    meta["description"] = want_description
                if want_icon_url is not None:
                    meta["iconUrl"] = want_icon_url
                if want_content_type is not None:
                    meta["contentType"] = want_content_type
                meta["requiresAuth"] = want_requires_auth
                meta["requiresSpecialAdapter"] = want_requires_special
                if want_maint:
                    meta["maintenance"] = True
                    meta["maintenanceMessage"] = want_msg
                else:
                    meta.pop("maintenance", None)
                    meta.pop("maintenanceMessage", None)
                meta["bypassStatus"] = want_bypass
                meta["requiresBypass"] = want_requires
                meta["supportsSearch"] = want_supports_search
                if want_layout is not None:
                    meta["videoLayout"] = want_layout
                else:
                    meta.pop("videoLayout", None)
                if want_role is not None:
                    meta["watchRole"] = want_role
                else:
                    meta.pop("watchRole", None)
                if want_exposure is not None:
                    meta["exposure"] = want_exposure
                else:
                    meta.pop("exposure", None)
                if want_content_mode is not None:
                    meta["contentMode"] = want_content_mode
                else:
                    meta.pop("contentMode", None)
                if want_languages is not None:
                    meta["languages"] = want_languages
                else:
                    meta.pop("languages", None)
                if want_primitives is not None:
                    meta["requiredPrimitives"] = want_primitives
                else:
                    meta.pop("requiredPrimitives", None)
                if want_schema_ver is not None:
                    meta["schemaVersion"] = want_schema_ver
                else:
                    meta.pop("schemaVersion", None)
                synced += 1
        else:
            if entry.get("version") != version:
                errors.append(
                    f"{source}: version drift "
                    f"(manifest {entry.get('version')} != file {version})"
                )
            if entry.get("checksum") != digest:
                errors.append(f"{source}: checksum mismatch (file changed)")
            if meta.get("sizeKb") != size_kb:
                errors.append(
                    f"{source}: sizeKb drift "
                    f"(manifest {meta.get('sizeKb')} != {size_kb})"
                )
            if not maint_ok:
                errors.append(
                    f"{source}: maintenance drift "
                    f"(manifest {meta.get('maintenance')} != file "
                    f"{cfg.get('maintenance', False)})"
                )
            if not enabled_ok:
                errors.append(
                    f"{source}: enabled drift "
                    f"(manifest {entry.get('enabled', True)!r} != file "
                    f"{cfg.get('enabled', True)!r})"
                )
            if not supports_search_ok:
                errors.append(
                    f"{source}: supportsSearch drift "
                    f"(manifest {meta.get('supportsSearch')!r} != file "
                    f"{want_supports_search!r})"
                )
            if not bypass_ok:
                errors.append(
                    f"{source}: bypass drift "
                    f"(manifest {meta.get('bypassStatus')}/"
                    f"{meta.get('requiresBypass')} != file "
                    f"{want_bypass}/{want_requires})"
                )
            if not layout_ok:
                errors.append(
                    f"{source}: videoLayout drift "
                    f"(manifest {meta.get('videoLayout')!r} != file "
                    f"{want_layout!r})"
                )
            if not role_ok:
                errors.append(
                    f"{source}: watchRole drift "
                    f"(manifest {meta.get('watchRole')!r} != file "
                    f"{want_role!r})"
                )
            if not exposure_ok:
                errors.append(
                    f"{source}: exposure drift "
                    f"(manifest {meta.get('exposure')!r} != file "
                    f"{want_exposure!r})"
                )
            if not content_mode_ok:
                errors.append(
                    f"{source}: contentMode drift "
                    f"(manifest {meta.get('contentMode')!r} != file "
                    f"{want_content_mode!r})"
                )
            if not languages_ok:
                errors.append(
                    f"{source}: languages drift "
                    f"(manifest {meta.get('languages')!r} != file "
                    f"{want_languages!r})"
                )
            if not primitives_ok:
                errors.append(
                    f"{source}: requiredPrimitives drift "
                    f"(manifest {meta.get('requiredPrimitives')!r} != file "
                    f"{want_primitives!r})"
                )
            if not schema_ver_ok:
                errors.append(
                    f"{source}: schemaVersion drift "
                    f"(manifest {meta.get('schemaVersion')!r} != file "
                    f"{want_schema_ver!r})"
                )
            if not min_app_ok:
                errors.append(
                    f"{source}: minAppVersion drift "
                    f"(manifest {entry.get('minAppVersion')!r} != file "
                    f"{want_min_app!r})"
                )
            if has_root_schema:
                if not isinstance(entry.get("updatedAt"), str) or not entry.get("updatedAt"):
                    errors.append(f"{source}: missing entry.updatedAt")
                for req in ("displayName", "description", "iconUrl", "contentType"):
                    if not meta.get(req):
                        errors.append(f"{source}: missing meta.{req}")
                for req in ("requiresAuth", "requiresSpecialAdapter"):
                    if not isinstance(meta.get(req), bool):
                        errors.append(f"{source}: missing/non-bool meta.{req}")

        if entry["meta"].get("language") != bucket:
            errors.append(
                f"{source}: meta.language {entry['meta'].get('language')!r} "
                f"!= bucket {bucket!r}"
            )
        icon = entry["meta"].get("iconUrl")
        if icon and not os.path.exists(icon):
            errors.append(f"{source}: missing icon {icon!r}")

    on_disk = {p for p in files}
    for entry in manifest.get("installableSources", []):
        if entry.get("url") not in on_disk:
            errors.append(
                f"{entry.get('id')}: manifest url {entry.get('url')!r} "
                "has no file on disk"
            )

    staged = []
    if check_only:
        order = [entry_key(e) for e in manifest.get("installableSources", [])]
        if order != sorted(order):
            errors.append("installableSources not sorted by (bucket, id) — run without --check")

    for w in warnings:
        print(f"WARN: {w}")
    for e in errors:
        print(f"ERROR: {e}")

    if check_only:
        if errors:
            print(f"{len(errors)} error(s), {len(warnings)} warning(s).")
            return 1
        print(f"OK: {len(entries)} entries consistent, {len(warnings)} warning(s).")
        return 0

    manifest["installableSources"] = sorted(
        manifest.get("installableSources", []), key=entry_key
    )
    manifest["lastUpdated"] = now_iso
    manifest["manifestUrl"] = MANIFEST_URL
    manifest["rawBaseUrl"] = RAW_BASE_URL
    ordered_manifest = {}
    for k in ("schemaVersion", "lastUpdated", "minimumAppVersion", "manifestUrl", "rawBaseUrl"):
        if k in manifest:
            ordered_manifest[k] = manifest[k]
    for k, v in manifest.items():
        if k not in ordered_manifest:
            ordered_manifest[k] = v
    manifest = ordered_manifest
    with open("manifest.json", "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=4, ensure_ascii=False)
        f.write("\n")
    print(f"OK: manifest.json refreshed ({synced} entries synced).")
    if errors:
        print(f"{len(errors)} error(s) still need manual fixing (see above).")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
