#!/usr/bin/env python3
"""Add new releases of the community plugins in community.txt, in two halves.

`find` runs without write access: it writes each new release into its entry, so
that check_artifacts.py can run the package, and prints what it found.

`apply` runs in the job that can open pull requests, which runs no plugin code.
It takes only a plugin id, a version and a checksum from `find`; everything else
it reads again from community.txt and the release, as data.
"""
import json
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path

from sync_first_party import ROOT, add_release, catalogue_yaml, gh

VERSION = r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?"
PLUGIN_ID = r"[a-z0-9]+(?:[.-][a-z0-9]+)*"


def listed():
    plugins = {}
    for line in (ROOT / "community.txt").read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            repo, pid = line.split()
            plugins[pid] = repo
    return plugins


def branch(pid, version):
    return f"sync/community-{pid}-{version}"


def package_asset(repo, rel, version):
    assets = [a for a in rel.get("assets", []) if a["name"].endswith(f"-{version}.etherpkg")]
    if len(assets) != 1:
        raise ValueError(f"{repo}: expected one *-{version}.etherpkg on {rel['tag_name']}")
    url = assets[0]["browser_download_url"]
    if not url.startswith(f"https://github.com/{repo}/releases/download/"):
        raise ValueError(f"{repo}: the package is not a release asset of the repository")
    return assets[0]


def min_ether_line(rel):
    match = re.search(rf"^minEther:\s*({VERSION})\s*$", rel.get("body") or "", re.MULTILINE)
    return match.group(1) if match else None


def proposed_before(pid, version):
    """A release gets one pull request, so a declined one stays declined."""
    owner = os.environ["GITHUB_REPOSITORY"].split("/")[0]
    return bool(gh(f"repos/{os.environ['GITHUB_REPOSITORY']}/pulls?state=all&head={owner}:{branch(pid, version)}"))


def add(yaml, pid, repo, version, rel, expected_sha256=None):
    asset = package_asset(repo, rel, version)
    return add_release(yaml, repo, pid, version, rel, asset, min_ether_line(rel), expected_sha256)


def find():
    yaml, found, failed = catalogue_yaml(), [], False
    for pid, repo in listed().items():
        try:
            rel = gh(f"repos/{repo}/releases/latest")
            tag = re.fullmatch(rf"v({VERSION})", rel["tag_name"])
            if not tag:
                raise ValueError(f"{repo}: tag {rel['tag_name']} is not v<version>")
            version = tag.group(1)
            if proposed_before(pid, version):
                continue
            added = add(yaml, pid, repo, version, rel)
            if added:
                found.append({"id": pid, "version": version, "sha256": added[0]})
        except (OSError, ValueError, KeyError, AttributeError, zipfile.BadZipFile, subprocess.CalledProcessError) as exc:
            print(f"{repo}: {exc}", file=sys.stderr)
            failed = True
    print(json.dumps(found))
    # One repository's fault must not hold back the others' releases.
    if failed and not found:
        sys.exit(1)


def apply(candidate, body_path):
    """Write one checked release into its entry and describe the pull request."""
    pid, version, digest = candidate["id"], candidate["version"], candidate["sha256"]
    if not (re.fullmatch(PLUGIN_ID, pid) and re.fullmatch(VERSION, version) and re.fullmatch(r"[0-9a-f]{64}", digest)):
        raise ValueError("the check job sent a malformed release")
    repo = listed()[pid]
    rel = gh(f"repos/{repo}/releases/tags/v{version}")
    added = add(catalogue_yaml(), pid, repo, version, rel, digest)
    if not added:
        raise ValueError(f"{pid} {version}: already listed")
    body = [
        f"Release [v{version}](https://github.com/{repo}/releases/tag/v{version}) of {repo}.",
        "The catalogue checks passed for this package (sha256 " + digest + "). Read it, then merge to publish.",
        "",
        "## New permissions",
        "",
        *([f"- {permission}" for permission in added[1]] or ["None."]),
    ]
    Path(body_path).write_text("\n".join(body) + "\n", encoding="utf-8")


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["find"]:
            find()
        else:
            apply(json.loads(os.environ["CANDIDATE"]), sys.argv[2])
    except (OSError, ValueError, KeyError, AttributeError, zipfile.BadZipFile, subprocess.CalledProcessError) as exc:
        sys.exit(f"Community sync failed: {exc}")
