#!/usr/bin/env python3
"""Validate `plugins.yaml` against the registry guidelines documented in README.md.

This script enforces the contribution guidelines described in the project README:

* `plugins.yaml` is valid YAML and has the expected top-level structure.
* Every plugin entry has the required fields with the correct types.
* `name` is unique, uses kebab-case or snake_case (no spaces).
* `category` is a list containing one or more of the standard categories listed in the README.
* Optional `display_name` / `min_avlite_version` / `plugin_subdir` / `require_ros` /
  `min_ros_version` / `max_ros_version` / `dependency_notes` / `site_url` have the correct
  types when present. A non-empty `plugin_subdir` is a relative POSIX path with no
  leading `/` and no `..`. A non-empty `site_url` is a valid URL.
* `description` is short (<= 100 characters as recommended by the guidelines).
* `repository` is a valid public Git URL (http(s) or git@).
* `version` is either `latest` or looks like a (semver-ish) tag.
* Entries are sorted alphabetically by `name`.
* The `Available Plugins` table in `README.md` stays in sync with `plugins.yaml`.
* Optionally (when `--check-remote` is given and `GITHUB_TOKEN` is available),
  each referenced GitHub repository is reachable, public, has a README,
  has a LICENSE, and — when `version` is not `latest` — exposes a tag/release
  matching the declared version. When `plugin_subdir` is set, that directory
  exists in the repository.

Exits with status 0 when all checks pass, 1 otherwise. All discovered problems
are printed to stdout to make the GitHub Actions log easy to read.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

import yaml


REQUIRED_FIELDS: dict[str, type] = {
    "name": str,
    "description": str,
    "repository": str,
    "version": str,
    "author": str,
    "category": list,
}
OPTIONAL_FIELDS: dict[str, type] = {
    "display_name": str,
    "min_avlite_version": str,
    "plugin_subdir": str,
    "require_ros": bool,
    "min_ros_version": str,
    "max_ros_version": str,
    "dependency_notes": str,
    "site_url": str,
}

ROS_DISTROS = {
    "foxy",
    "galactic",
    "humble",
    "iron",
    "jazzy",
    "kilted",
    "rolling",
}

# Official plugins use kebab-case (`avlite-bridge-carla`); community plugins
# often use snake_case. Accept letters/digits separated by hyphens or underscores.
NAME_RE = re.compile(r"^[A-Za-z0-9]+(?:[-_][A-Za-z0-9]+)*$")
VERSION_RE = re.compile(r"^(latest|v?\d+\.\d+(?:\.\d+)?(?:[-+][0-9A-Za-z.-]+)?)$")
MIN_AVLITE_VERSION_RE = re.compile(r"^v?\d+\.\d+(?:\.\d+)?(?:[-+][0-9A-Za-z.-]+)?$")
URL_RE = re.compile(r"^(https?://|git@)[\w.@:/\-~]+?(?:\.git)?/?$")
GITHUB_URL_RE = re.compile(
    r"^https?://github\.com/(?P<owner>[\w.\-]+)/(?P<repo>[\w.\-]+?)(?:\.git)?/?$"
)
DESCRIPTION_MAX_LEN = 100

REPO_ROOT = Path(__file__).resolve().parents[2]
PLUGINS_YAML = REPO_ROOT / "plugins.yaml"
README_MD = REPO_ROOT / "README.md"


class Problems:
    def __init__(self) -> None:
        self.errors: list[str] = []
        self.warnings: list[str] = []

    def error(self, msg: str) -> None:
        self.errors.append(msg)

    def warn(self, msg: str) -> None:
        self.warnings.append(msg)

    def report(self) -> int:
        for w in self.warnings:
            print(f"::warning::{w}")
        for e in self.errors:
            print(f"::error::{e}")
        if self.errors:
            print(f"\nValidation failed with {len(self.errors)} error(s) "
                  f"and {len(self.warnings)} warning(s).")
            return 1
        print(f"Validation passed ({len(self.warnings)} warning(s)).")
        return 0


def readme_categories(problems: Problems) -> set[str]:
    if not README_MD.is_file():
        problems.error(f"{README_MD} does not exist")
        return set()
    section = re.search(
        r"^### Categories\n(.*?)(?=^### |\Z)",
        README_MD.read_text(),
        re.M | re.S,
    )
    if not section:
        problems.error("README.md is missing a ### Categories section")
        return set()
    names = re.findall(r"^- `([^`]+)`", section.group(1), re.M)
    if not names:
        problems.error("README.md ### Categories section lists no categories")
    return set(names)


def load_plugins(problems: Problems) -> list[dict[str, Any]]:
    if not PLUGINS_YAML.is_file():
        problems.error(f"{PLUGINS_YAML} does not exist")
        return []
    try:
        data = yaml.safe_load(PLUGINS_YAML.read_text())
    except yaml.YAMLError as exc:
        problems.error(f"plugins.yaml is not valid YAML: {exc}")
        return []
    if not isinstance(data, dict) or "plugins" not in data:
        problems.error("plugins.yaml must be a mapping with a top-level `plugins` key")
        return []
    plugins = data["plugins"]
    if not isinstance(plugins, list):
        problems.error("`plugins` must be a list")
        return []
    return plugins


def _relative_plugin_subdir(value: str) -> str | None:
    raw = value.strip()
    if not raw:
        return ""
    if "\\" in raw:
        return None
    path = PurePosixPath(raw)
    if path.is_absolute() or ".." in path.parts:
        return None
    return path.as_posix()


def validate_entry(
    idx: int, entry: Any, problems: Problems, allowed_categories: set[str]
) -> None:
    label = f"plugins[{idx}]"
    if not isinstance(entry, dict):
        problems.error(f"{label} must be a mapping, got {type(entry).__name__}")
        return

    name = entry.get("name", f"<index {idx}>")
    label = f"plugin `{name}`"

    # Unknown fields
    known = set(REQUIRED_FIELDS) | set(OPTIONAL_FIELDS)
    for key in entry:
        if key not in known:
            problems.warn(f"{label}: unknown field `{key}`")

    # Required fields presence + type
    for field, expected in REQUIRED_FIELDS.items():
        if field not in entry:
            problems.error(f"{label}: missing required field `{field}`")
            continue
        value = entry[field]
        if not isinstance(value, expected) or (isinstance(value, str) and not value.strip()):
            problems.error(f"{label}: field `{field}` must be a non-empty {expected.__name__}")

    # Optional fields type
    for field, expected in OPTIONAL_FIELDS.items():
        if field in entry and not isinstance(entry[field], expected):
            problems.error(f"{label}: field `{field}` must be a {expected.__name__}")

    # Name format
    if isinstance(entry.get("name"), str):
        if " " in entry["name"]:
            problems.error(f"{label}: `name` must not contain spaces")
        elif not NAME_RE.match(entry["name"]):
            problems.error(
                f"{label}: `name` must be kebab-case or snake_case "
                "(letters/digits separated by hyphens or underscores)"
            )

    # Description length
    desc = entry.get("description")
    if isinstance(desc, str) and len(desc) > DESCRIPTION_MAX_LEN:
        problems.warn(
            f"{label}: `description` is {len(desc)} characters, "
            f"keep it under {DESCRIPTION_MAX_LEN}"
        )

    # Category
    cat = entry.get("category")
    if isinstance(cat, list):
        if not cat:
            problems.error(f"{label}: `category` must contain at least one entry")
        for i, item in enumerate(cat):
            if not isinstance(item, str) or not item.strip():
                problems.error(f"{label}: category[{i}] must be a non-empty string")
            elif item not in allowed_categories:
                problems.error(
                    f"{label}: category[{i}] `{item}` is not one of "
                    f"{sorted(allowed_categories)}"
                )

    # Repository URL
    repo = entry.get("repository")
    if isinstance(repo, str) and not URL_RE.match(repo):
        problems.error(f"{label}: `repository` is not a valid URL: {repo!r}")

    # Version format
    version = entry.get("version")
    if isinstance(version, str) and not VERSION_RE.match(version):
        problems.warn(
            f"{label}: `version` {version!r} is not `latest` and does not look "
            "like a semver tag (e.g. `1.2.0` or `v1.2.0`)"
        )

    # Optional min_avlite_version format (empty string allowed)
    min_ver = entry.get("min_avlite_version")
    if isinstance(min_ver, str) and min_ver.strip() and not MIN_AVLITE_VERSION_RE.match(min_ver):
        problems.warn(
            f"{label}: `min_avlite_version` {min_ver!r} does not look like a "
            "semver version (e.g. `0.4.5` or `v0.4.5`)"
        )

    require_ros = entry.get("require_ros", False)
    min_ros = entry.get("min_ros_version")
    max_ros = entry.get("max_ros_version")
    if require_ros is False and (
        (isinstance(min_ros, str) and min_ros.strip())
        or (isinstance(max_ros, str) and max_ros.strip())
    ):
        problems.warn(f"{label}: `min_ros_version` / `max_ros_version` are ignored unless `require_ros` is true")
    if require_ros is True and not (isinstance(min_ros, str) and min_ros.strip()):
        problems.warn(f"{label}: `require_ros` is true but `min_ros_version` is missing")
    for field in ("min_ros_version", "max_ros_version"):
        value = entry.get(field)
        if isinstance(value, str) and value.strip() and value.strip().lower() not in ROS_DISTROS:
            problems.error(
                f"{label}: `{field}` {value!r} is not a known ROS 2 distro "
                f"({', '.join(sorted(ROS_DISTROS))})"
            )

    subdir = entry.get("plugin_subdir")
    if isinstance(subdir, str) and _relative_plugin_subdir(subdir) is None:
        problems.error(
            f"{label}: `plugin_subdir` must be a relative POSIX path "
            f"with no leading '/' and no '..': {subdir!r}"
        )

    # Optional site_url format (empty string allowed)
    site = entry.get("site_url")
    if isinstance(site, str) and site.strip() and not URL_RE.match(site):
        problems.error(f"{label}: `site_url` is not a valid URL: {site!r}")


def validate_collection(plugins: list[dict[str, Any]], problems: Problems) -> None:
    names = [p.get("name") for p in plugins if isinstance(p, dict) and isinstance(p.get("name"), str)]

    # Uniqueness
    seen: dict[str, int] = {}
    for n in names:
        seen[n] = seen.get(n, 0) + 1
    for n, count in seen.items():
        if count > 1:
            problems.error(f"Duplicate plugin name `{n}` appears {count} times")

    # Alphabetical sort (case-insensitive, as the README asks for sorted entries)
    sorted_names = sorted(names, key=str.lower)
    if names != sorted_names:
        out_of_order = [
            f"{a!r} should come after {b!r}"
            for a, b in zip(names, sorted_names)
            if a != b
        ]
        problems.error(
            "plugins.yaml entries must be sorted alphabetically by `name`. "
            f"First mismatch: {out_of_order[0] if out_of_order else 'unknown'}"
        )


def parse_readme_table(problems: Problems) -> list[dict[str, str]] | None:
    # Deprecated: the README no longer mirrors plugins.yaml in a table.
    return None


def validate_readme_in_sync(
    plugins: list[dict[str, Any]], problems: Problems
) -> None:
    # Deprecated: README no longer lists individual plugins. Kept as a no-op
    # to preserve the public function surface.
    return


# ---------------------------------------------------------------------------
# Optional remote checks (GitHub API)
# ---------------------------------------------------------------------------

def _gh_get(path: str, token: str | None) -> tuple[int, Any]:
    url = f"https://api.github.com{path}"
    req = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": "avlite-plugins-validator",
    })
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as exc:
        body: Any = None
        try:
            body = json.loads(exc.read() or b"null")
        except Exception:
            body = None
        return exc.code, body
    except (urllib.error.URLError, TimeoutError) as exc:
        return 0, str(exc)


def validate_remote(plugins: list[dict[str, Any]], problems: Problems) -> None:
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        problems.warn(
            "GITHUB_TOKEN is not set; remote repository checks will be unauthenticated "
            "and may be rate-limited."
        )

    for entry in plugins:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name", "<unknown>")
        repo_url = entry.get("repository", "")
        version = entry.get("version", "")
        if not isinstance(repo_url, str):
            continue
        m = GITHUB_URL_RE.match(repo_url)
        if not m:
            problems.warn(
                f"plugin `{name}`: repository {repo_url!r} is not a github.com URL; "
                "skipping remote checks"
            )
            continue
        owner, repo = m.group("owner"), m.group("repo")

        status, payload = _gh_get(f"/repos/{owner}/{repo}", token)
        if status == 0:
            problems.warn(f"plugin `{name}`: could not reach GitHub ({payload})")
            continue
        if status == 404:
            problems.error(
                f"plugin `{name}`: repository {repo_url} is not accessible (404). "
                "It must be public."
            )
            continue
        if status >= 400 or not isinstance(payload, dict):
            problems.warn(
                f"plugin `{name}`: GitHub API returned {status} for {repo_url}"
            )
            continue
        if payload.get("private"):
            problems.error(f"plugin `{name}`: repository {repo_url} is private")
        if not payload.get("license"):
            problems.error(
                f"plugin `{name}`: repository {repo_url} has no detected LICENSE"
            )

        # README presence
        status, _ = _gh_get(f"/repos/{owner}/{repo}/readme", token)
        if status == 404:
            problems.error(
                f"plugin `{name}`: repository {repo_url} has no README"
            )
        elif status >= 400 and status != 0:
            problems.warn(
                f"plugin `{name}`: could not verify README (HTTP {status})"
            )

        # Tag matches version
        default_branch = payload.get("default_branch")
        tree_ref = default_branch if isinstance(default_branch, str) and default_branch else None
        pinned = isinstance(version, str) and version not in ("", "latest")
        check_subdir = not pinned
        if pinned:
            status, _ = _gh_get(f"/repos/{owner}/{repo}/git/ref/tags/{version}", token)
            if status == 404:
                # try with a leading 'v'
                alt = version if version.startswith("v") else f"v{version}"
                status2, _ = _gh_get(
                    f"/repos/{owner}/{repo}/git/ref/tags/{alt}", token
                )
                if status2 == 404:
                    problems.error(
                        f"plugin `{name}`: no tag matching version `{version}` "
                        f"found in {repo_url}"
                    )
                elif 0 < status2 < 400:
                    tree_ref = alt
                    check_subdir = True
            elif 0 < status < 400:
                tree_ref = version
                check_subdir = True

        subdir_value = entry.get("plugin_subdir")
        subdir = _relative_plugin_subdir(subdir_value) if isinstance(subdir_value, str) else ""
        if check_subdir and subdir and subdir != ".":
            ref_query = f"?ref={quote(tree_ref, safe='')}" if tree_ref else ""
            status, body = _gh_get(
                f"/repos/{owner}/{repo}/contents/{quote(subdir, safe='/')}{ref_query}",
                token,
            )
            is_dir = isinstance(body, list) or (
                isinstance(body, dict) and body.get("type") == "dir"
            )
            if status == 404:
                problems.error(
                    f"plugin `{name}`: `plugin_subdir` {subdir!r} does not exist "
                    f"in {repo_url}"
                )
            elif status == 200 and not is_dir:
                problems.error(
                    f"plugin `{name}`: `plugin_subdir` {subdir!r} is not a directory "
                    f"in {repo_url}"
                )
            elif status != 200:
                detail = body if status == 0 and isinstance(body, str) else f"HTTP {status}"
                problems.warn(
                    f"plugin `{name}`: could not verify `plugin_subdir` {subdir!r} ({detail})"
                )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check-remote",
        action="store_true",
        help="Also verify that referenced GitHub repositories exist, are public, "
             "have a LICENSE/README, expose the declared version tag, and contain "
             "plugin_subdir when that field is set.",
    )
    args = parser.parse_args()

    problems = Problems()
    allowed_categories = readme_categories(problems)
    plugins = load_plugins(problems)
    if plugins:
        for i, entry in enumerate(plugins):
            validate_entry(i, entry, problems, allowed_categories)
        validate_collection(plugins, problems)
        if args.check_remote:
            validate_remote(plugins, problems)

    return problems.report()


if __name__ == "__main__":
    sys.exit(main())
