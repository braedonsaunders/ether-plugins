#!/usr/bin/env python3
"""Check every signed-index artifact with Ether's conformance kit."""
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

MAX_PACKAGE = 64 * 1024 * 1024
MAX_UNPACKED = 128 * 1024 * 1024

REMOVED_SECTIONS_FIELD_RE = re.compile(r"^ether\.contributes\.screens\[\d+\]\.(sections|pages)$")
REMOVED_SECTIONS_MESSAGES = {
    "fixed sections are gone: this plugin was built for an older Ether. Update it; screens are documents (pages) now",
    "must declare the screen's pages",
}


def parse_semver(raw):
    match = re.fullmatch(
        r"v?([0-9]+)\.([0-9]+)\.([0-9]+)(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
        r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?",
        raw.strip(),
    )
    if not match:
        raise ValueError(f"invalid Ether version: {raw!r}")
    major, minor, patch, prerelease = match.groups()
    identifiers = tuple(
        (0, int(part)) if part.isdigit() else (1, part)
        for part in prerelease.split(".")
    ) if prerelease else ()
    return (int(major), int(minor), int(patch), prerelease is None, identifiers)


def validation_kit(label, version_entry):
    stable_bin = os.environ.get("ETHER_BIN", "ether")
    stable_ref = os.environ.get("ETHER_REF", "").strip()
    minimum = (version_entry.get("minEther") or "").strip()
    if not minimum or not stable_ref or parse_semver(minimum) <= parse_semver(stable_ref):
        return stable_bin, "stable"

    beta_bin = os.environ.get("ETHER_BETA_BIN", "").strip()
    beta_ref = os.environ.get("BETA_ETHER_REF", "").strip()
    # A version tag describes itself. A rolling branch needs an explicit
    # supported version until the release has a tag.
    beta_version = os.environ.get("BETA_ETHER_VERSION", "").strip() or beta_ref
    if not beta_bin:
        raise ValueError(f"{label}: minEther {minimum} exceeds {stable_ref}; configure BETA_ETHER_REF")
    if parse_semver(minimum) > parse_semver(beta_version):
        raise ValueError(f"{label}: minEther {minimum} exceeds beta validator {beta_version}")
    return beta_bin, "beta"


# Keep these levels aligned with Ether's catalogueReviewDiff and PermissionDiff.
# Catalogue reviews use the package's own contributions and runtime settings;
# capabilities are reviewed on the entry and permissions may be version-specific.
PERMISSION_LEVELS = {
    "catalog": ("read",),
    "collections": ("write",),
    "folders": ("read",),
    "media": ("probe",),
    "storage": ("durable",),
    "ai": ("complete", "complete+search"),
    "viewers.identity": ("granted_viewers", "all"),
    "viewers.watch_history": ("own_items", "granted_viewers", "all"),
    "viewers.write_watch_state": ("granted_viewers",),
}
SOURCE_LEVELS = {"search": 1, "search+check": 1, "acquire": 2, "acquire+check": 2}


def reviewed_permissions(entry, version):
    override = version.get("permissions")
    return override if override is not None else entry.get("permissions") or {}


def permission_value(permissions, field):
    if field.startswith("viewers."):
        return (permissions.get("viewers") or {}).get(field.split(".")[1])
    value = permissions.get(field)
    if field == "storage" and isinstance(value, dict):
        return "durable" if value.get("durable") else None
    return value


def permission_additions(reviewed, requested):
    added = []
    for field in ("network", "secrets"):
        missing = set(requested.get(field) or []) - set(reviewed.get(field) or [])
        added.extend(f"permissions.{field}: {value}" for value in sorted(missing))

    for field, levels in PERMISSION_LEVELS.items():
        ranks = {level: rank for rank, level in enumerate(levels, 1)}
        before = permission_value(reviewed, field)
        after = permission_value(requested, field)
        if ranks.get(after, 0) > ranks.get(before, 0):
            added.append(f"permissions.{field}: {after}")

    check_levels = {"search+check", "acquire+check"}
    before = reviewed.get("sources")
    after = requested.get("sources")
    if SOURCE_LEVELS.get(after, 0) > SOURCE_LEVELS.get(before, 0):
        added.append(f"permissions.sources: {after.split('+')[0]}")
    if after in check_levels and before not in check_levels:
        added.append("permissions.sources: background Usenet checks")
    return added


def read_manifest(data, label=""):
    prefix = f"{label}: " if label else ""

    def unique_fields(pairs):
        fields = {}
        for key, value in pairs:
            if key in fields:
                raise ValueError(f"{prefix}duplicate manifest field: {key}")
            fields[key] = value
        return fields

    try:
        manifest = json.loads(data, object_pairs_hook=unique_fields)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{prefix}invalid manifest.json: {exc.msg}") from exc
    if not isinstance(manifest, dict):
        raise ValueError(f"{prefix}manifest.json must be a JSON object")
    return manifest


def _check_string_list(label, field, value):
    if value is None:
        return
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{label}: manifest field {field} must be a list of strings")


def verify_catalogue_identity(label, entry, version, manifest):
    # Go accepts case-insensitive JSON field names. Require canonical names
    # here so the review sees the same permission fields as the installer.
    if not isinstance(manifest, dict):
        raise ValueError(f"{label}: manifest.json must be a JSON object")
    top_keys = {"id", "version", "ether"}
    for key in manifest:
        if key.casefold() in top_keys and key not in top_keys:
            raise ValueError(f"{label}: use the canonical manifest field {key.casefold()}")
    if manifest.get("id") != entry["id"] or manifest.get("version") != version["version"]:
        raise ValueError(f"{label}: package identity does not match index")
    ether = manifest.get("ether")
    if ether is None:
        ether = {}
    elif not isinstance(ether, dict):
        raise ValueError(f"{label}: manifest field ether must be an object")
    review_keys = {"kind", "permissions", "capabilities", "stremio"}
    for key in ether:
        if key.casefold() in review_keys and key not in review_keys:
            raise ValueError(f"{label}: use the canonical manifest field ether.{key.casefold()}")
    if ether.get("stremio"):
        raise ValueError(f"{label}: ether.stremio manifests are not supported by catalogue permission review")
    kind = ether.get("kind")
    if kind != entry.get("kind"):
        raise ValueError(
            f"{label}: manifest kind {kind!r} does not match catalogue entry kind {entry.get('kind')!r}"
        )
    _check_string_list(label, "ether.capabilities", ether.get("capabilities"))
    permissions = ether.get("permissions")
    if permissions is None:
        permissions = {}
    elif not isinstance(permissions, dict):
        raise ValueError(f"{label}: manifest field ether.permissions must be an object")
    fields = {"network", "secrets", "sources"} | {path.split(".")[0] for path in PERMISSION_LEVELS}
    viewers_fields = {path.split(".")[1] for path in PERMISSION_LEVELS if path.startswith("viewers.")}
    unknown = set(permissions) - fields
    viewers = permissions.get("viewers")
    if viewers is not None and not isinstance(viewers, dict):
        raise ValueError(f"{label}: manifest field ether.permissions.viewers must be an object")
    unknown.update(f"viewers.{key}" for key in set(viewers or {}) - viewers_fields)
    storage = permissions.get("storage")
    if isinstance(storage, dict):
        unknown.update(f"storage.{key}" for key in storage.keys() - {"durable", "kv"})
        if "durable" in storage and not isinstance(storage["durable"], bool):
            raise ValueError(f"{label}: manifest field ether.permissions.storage.durable must be a boolean")
    if unknown:
        raise ValueError(f"{label}: unsupported manifest permission fields: {', '.join(sorted(unknown))}")
    _check_string_list(label, "ether.permissions.network", permissions.get("network"))
    _check_string_list(label, "ether.permissions.secrets", permissions.get("secrets"))
    for field, levels in {**PERMISSION_LEVELS, "sources": tuple(SOURCE_LEVELS)}.items():
        value = permission_value(permissions, field)
        if value not in (None, "", "none", *levels):
            raise ValueError(f"{label}: unsupported manifest permission level permissions.{field}: {value!r}")


def missing_capabilities(entry, ether):
    return sorted(set(ether.get("capabilities") or []) - set(entry.get("capabilities") or []))


def verify_catalogue_review(label, entry, version, manifest):
    verify_catalogue_identity(label, entry, version, manifest)
    ether = manifest["ether"]
    added = [f"capabilities: {cap}" for cap in missing_capabilities(entry, ether)]
    added.extend(permission_additions(reviewed_permissions(entry, version), ether.get("permissions") or {}))
    if added:
        raise ValueError(f"{label}: manifest requests permissions beyond the catalogue review: {'; '.join(added)}")


def download_package(url, label):
    request = urllib.request.Request(url, headers={"User-Agent": "Ether catalogue CI"})
    with urllib.request.urlopen(request, timeout=60) as response:
        data = response.read(MAX_PACKAGE + 1)
    if len(data) > MAX_PACKAGE:
        raise ValueError(f"{label}: package exceeds size limit")
    return data


def is_only_removed_sections_incompatibility(version_entry, manifest, legacy_max, json_stdout):
    """Return True only when:
    1. The version targets an older Ether line (minEther <= legacy_max),
    2. The manifest declares legacy contributes.screens[].sections without pages, and
    3. Every conformance error from the primary kit is the removed-sections
       hard-cut error (and its paired missing-pages error)."""
    if legacy_max is None:
        return False
    raw_min = version_entry.get("minEther") or (manifest.get("ether") or {}).get("minVersion") or ""
    min_ether = parse_semver(raw_min) if raw_min else None
    if min_ether is None or min_ether > legacy_max:
        return False
    screens = ((manifest.get("ether") or {}).get("contributes") or {}).get("screens") or []
    if not any(isinstance(s, dict) and s.get("sections") and not s.get("pages") for s in screens):
        return False
    try:
        report = json.loads(json_stdout)
    except Exception:
        return False
    errors = report.get("errors") or []
    if not errors:
        return False
    saw_removed_sections = False
    for err in errors:
        if err.get("rule") != "manifest":
            return False
        field = err.get("field") or ""
        msg = err.get("message") or ""
        if not REMOVED_SECTIONS_FIELD_RE.match(field) or msg not in REMOVED_SECTIONS_MESSAGES:
            return False
        if field.endswith(".sections") and "fixed sections are gone" in msg:
            saw_removed_sections = True
    return saw_removed_sections


def run_kit_check(label, plugin_dir, version_entry, manifest):
    ether_bin, kit = validation_kit(label, version_entry)
    legacy_bin = os.environ.get("ETHER_LEGACY_BIN", "").strip()
    legacy_max = parse_semver(os.environ.get("ETHER_LEGACY_MAX_MIN_ETHER", "0.3.20")) if legacy_bin else None
    proc = subprocess.run([ether_bin, "plugin", "check", "--json", str(plugin_dir)], capture_output=True, text=True)
    if proc.returncode == 0:
        suffix = " (beta kit)" if kit == "beta" else ""
        print(f"Checked {label}{suffix}", flush=True)
        return
    if kit == "stable" and legacy_bin and is_only_removed_sections_incompatibility(version_entry, manifest, legacy_max, proc.stdout):
        print(
            f"{label}: primary kit rejected removed screen sections; checking with legacy kit ({legacy_bin})",
            flush=True,
        )
        subprocess.run([legacy_bin, "plugin", "check", str(plugin_dir)], check=True)
        print(f"Checked {label} (legacy kit)", flush=True)
        return
    subprocess.run([ether_bin, "plugin", "check", str(plugin_dir)], check=True)


def check(index_path):
    with open(index_path, encoding="utf-8") as source:
        index = json.load(source)
    for entry in index["entries"]:
        if entry.get("revoked"):
            continue
        for version in entry["versions"]:
            label = f'{entry["id"]} {version["version"]}'
            data = download_package(version["url"], label)
            if hashlib.sha256(data).hexdigest() != version["sha256"].lower():
                raise ValueError(f"{label}: package digest mismatch")
            with tempfile.TemporaryDirectory(prefix="ether-catalogue-") as directory:
                root = Path(directory)
                archive_path = root / "package.etherpkg"
                archive_path.write_bytes(data)
                plugin_dir = root / "plugin"
                plugin_dir.mkdir()
                with zipfile.ZipFile(archive_path) as archive:
                    total = 0
                    names = set()
                    for item in archive.infolist():
                        path = PurePosixPath(item.filename)
                        if (path.is_absolute() or ".." in path.parts or "\\" in item.filename
                                or item.filename in names or (item.external_attr >> 16) & 0o170000 == 0o120000):
                            raise ValueError(f"{label}: unsafe package path")
                        names.add(item.filename)
                        total += item.file_size
                        if total > MAX_UNPACKED:
                            raise ValueError(f"{label}: unpacked package exceeds size limit")
                    archive.extractall(plugin_dir)
                manifest = read_manifest((plugin_dir / "manifest.json").read_bytes(), label)
                verify_catalogue_review(label, entry, version, manifest)
                run_kit_check(label, plugin_dir, version, manifest)


if __name__ == "__main__":
    try:
        check(sys.argv[1] if len(sys.argv) > 1 else "index.json")
    except (OSError, ValueError, KeyError, zipfile.BadZipFile, subprocess.CalledProcessError) as exc:
        print(f"Catalogue check failed: {exc}", file=sys.stderr)
        sys.exit(1)
