#!/usr/bin/env python3
"""Add new GitHub releases of first-party plugin repos to the catalogue.

For each repo in first-party.txt, reads its latest release. If the release's
.etherpkg version is not yet in plugins/<id>.yaml, downloads the asset,
reviews its manifest and prepends a version entry. minEther comes from the
release notes line "minEther: X.Y.Z". Prints the ids it changed.
"""
import argparse
import hashlib
import io
import json
import re
import subprocess
import sys
import zipfile
from pathlib import Path

from check_artifacts import (
    MAX_UNPACKED,
    download_package,
    missing_capabilities,
    parse_semver,
    permission_additions,
    permission_value,
    read_manifest,
    reviewed_permissions,
    verify_catalogue_identity,
)
from ruamel.yaml import YAML

ROOT = Path(__file__).resolve().parent.parent


def gh(*args):
    return json.loads(subprocess.check_output(["gh", "api", *args], text=True))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pr-body", type=Path)
    args = parser.parse_args()
    yaml = YAML()
    yaml.indent(mapping=4, sequence=6, offset=4)
    yaml.preserve_quotes = True
    yaml.width = 4096
    changed = []
    new_permissions = []
    repos = (ROOT / "first-party.txt").read_text().splitlines()
    for repo in map(str.strip, repos):
        if not repo or repo.startswith("#"):
            continue
        try:
            rel = gh(f"repos/{repo}/releases/latest")
        except subprocess.CalledProcessError:
            print(f"{repo}: no release yet", file=sys.stderr)
            continue
        assets = [a for a in rel.get("assets", []) if a["name"].endswith(".etherpkg")]
        if len(assets) != 1:
            print(f"{repo}: expected one .etherpkg on {rel['tag_name']}", file=sys.stderr)
            continue
        asset = assets[0]
        m = re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9._-]*)-(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)\.etherpkg", asset["name"])
        if not m:
            print(f"{repo}: unexpected asset name {asset['name']}", file=sys.stderr)
            continue
        pid, version = m.groups()
        if rel["tag_name"] != "v" + version:
            print(f"{repo}: tag {rel['tag_name']} does not match {version}", file=sys.stderr)
            continue
        mm = re.search(
            r"^minEther:\s*([0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?)\s*$",
            rel.get("body") or "",
            re.MULTILINE,
        )
        if not mm:
            print(f"{repo}: release notes lack 'minEther: X.Y.Z'", file=sys.stderr)
            continue
        path = ROOT / "plugins" / (pid + ".yaml")
        if not path.exists():
            print(f"{repo}: plugins/{pid}.yaml does not exist; add the first entry by hand", file=sys.stderr)
            continue
        entry = yaml.load(path)
        if any(item["version"] == version for item in entry["versions"]):
            continue
        if entry.get("revoked"):
            continue

        label = f"{pid} {version}"
        url = asset["browser_download_url"]
        data = download_package(url, label)
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            try:
                info = archive.getinfo("manifest.json")
            except KeyError as exc:
                raise ValueError(f"{label}: package has no manifest.json") from exc
            if info.file_size > MAX_UNPACKED:
                raise ValueError(f"{label}: manifest exceeds size limit")
            with archive.open(info) as stream:
                raw_manifest = stream.read(MAX_UNPACKED + 1)
            if len(raw_manifest) > MAX_UNPACKED:
                raise ValueError(f"{label}: manifest exceeds size limit")
            manifest = read_manifest(raw_manifest, label)

        release = {
            "version": version,
            "url": url,
            "sha256": hashlib.sha256(data).hexdigest(),
            "releasedAt": rel["published_at"].replace(".000", ""),
            "minEther": mm.group(1),
        }
        verify_catalogue_identity(label, entry, release, manifest)
        ether = manifest["ether"]
        requested = (ether.get("permissions") or {}).copy()
        if isinstance(requested.get("storage"), dict):
            storage = permission_value(requested, "storage")
            if storage:
                requested["storage"] = storage
            else:
                del requested["storage"]

        latest = max(entry["versions"], key=lambda item: parse_semver(item["version"]))
        added = permission_additions(reviewed_permissions(entry, latest), requested)
        capabilities = missing_capabilities(entry, ether)
        added.extend(f"capabilities: {cap}" for cap in capabilities)
        if (entry.get("repo") or "").rstrip("/").lower() != f"https://github.com/{repo.lower()}":
            detail = f" Missing review: {', '.join(added)}." if added else ""
            raise ValueError(f"{label}: catalogue entry is not owned by allowlisted repo {repo}.{detail}")

        # Keep older releases on their existing reviews, including the entry
        # default. An empty override explicitly approves no permissions.
        if requested != reviewed_permissions(entry, release):
            release["permissions"] = requested
        if capabilities:
            if entry.get("capabilities") is None:
                entry["capabilities"] = []
            entry["capabilities"].extend(capabilities)
        entry["versions"].insert(0, release)
        yaml.dump(entry, path)
        changed.append(label)
        new_permissions.extend(f"- {label} — {permission}" for permission in added)

    body = [
        "Catalogue checks passed for the GitHub release assets listed in this PR. Merge to publish.",
        "",
        "## New permissions",
        "",
        *(new_permissions or ["None."]),
    ]
    if args.pr_body:
        args.pr_body.write_text("\n".join(body) + "\n", encoding="utf-8")
    print("\n".join(changed))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
        sys.exit(f"First-party sync failed: {exc}")
