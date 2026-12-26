#!/usr/bin/env python3
"""Build ``index.json`` from repository.json and each plugin's pyproject.toml and descriptions.toml.

    scripts/build_index.py --tag 2026.52.1     write the index for this release
    scripts/build_index.py --dev               write index.dev.json: the plugins as they are on `main` of the origin remote
    scripts/build_index.py --check             fail if a plugin or an index is invalid
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLUGIN_ID = re.compile(r"[a-z0-9][a-z0-9_-]*")
CAPABILITIES = {
    "source", "metadata", "translation", "page_translation", "server",
    "storage", "processing", "notification", "authentication",
}


def plugin_dirs(root: Path) -> list[Path]:
    return sorted(p for p in (root / "plugins").iterdir() if p.is_dir())


def read_plugin(directory: Path) -> dict:
    plugin_id = directory.name

    def fail(message: str) -> ValueError:
        return ValueError(f"plugins/{plugin_id}: {message}")

    if not PLUGIN_ID.fullmatch(plugin_id):
        raise fail("the folder name is the plugin id: lowercase letters, digits, '-' and '_'")
    if not (directory / "pyproject.toml").is_file():
        raise fail("pyproject.toml is missing")
    data = tomllib.loads((directory / "pyproject.toml").read_text())
    project, panel = data.get("project", {}), data.get("tool", {}).get("panel", {})
    for key in ("version", "description"):
        if not project.get(key):
            raise fail(f"[project] {key} is missing")
    if not panel.get("name"):
        raise fail("[tool.panel] name is missing")
    capabilities = panel.get("capabilities", [])
    if not capabilities or set(capabilities) - CAPABILITIES:
        raise fail(f"[tool.panel] capabilities must be taken from {sorted(CAPABILITIES)}")
    if list(project.get("entry-points", {}).get("panel.plugins", {})) != [plugin_id]:
        raise fail(f'declare exactly one entry point "{plugin_id}" in [project.entry-points."panel.plugins"]')
    if any(re.match(r"panel($|[^a-z0-9_-])", d, re.I) for d in project.get("dependencies", [])):
        raise fail("do not depend on panel: the host provides it")
    entry = {
        "id": plugin_id,
        "name": panel["name"],
        "description": project["description"],
        "version": project["version"],
        "author": ", ".join(a["name"] for a in project.get("authors", []) if a.get("name")),
        "capabilities": capabilities,
        "api_versions": panel.get("api_versions", [1]),
    }
    path = directory / "descriptions.toml"
    if path.is_file():
        descriptions = tomllib.loads(path.read_text(encoding="utf-8"))
        if any(
            not re.fullmatch(r"[a-z]{2,3}", language) or not isinstance(text, str) or not text.strip()
            for language, text in descriptions.items()
        ):
            raise fail("descriptions.toml needs non-empty descriptions keyed by language code")
        if descriptions:
            entry["descriptions"] = descriptions
            entry["description"] = descriptions.get("en", entry["description"])
    return entry


def build(root: Path, tag: str) -> dict:
    repository = json.loads((root / "repository.json").read_text())
    url = repository["public_url"].rstrip("/")
    plugins = [read_plugin(directory) for directory in plugin_dirs(root)]
    for entry in plugins:
        entry["homepage"] = f"{url}/tree/main/plugins/{entry['id']}"
        # An archive of the release tag: installable without git in the Panel image.
        entry["install"] = f"{url}/archive/refs/tags/{tag}.tar.gz#subdirectory=plugins/{entry['id']}"
    return {"schema": 1, "name": repository["name"], "description": repository["description"], "homepage": url, "plugins": plugins}


def origin_url(root: Path) -> str:
    """The http address of the origin remote (``ssh://git@host/owner/name.git`` becomes ``http://host/owner/name``)."""
    shown = subprocess.run(["git", "-C", str(root), "remote", "get-url", "origin"], capture_output=True, text=True)
    remote = shown.stdout.strip()
    if shown.returncode or not remote:
        raise ValueError("no origin remote: set DEV_URL to the address of the repository")
    match = re.fullmatch(r"(?:\w+://)?(?:[^@/]+@)?([^/:]+)(?::\d+)?[:/](.+?)(?:\.git)?", remote)
    if not match:
        raise ValueError(f"cannot read the origin remote {remote!r}: set DEV_URL to the address of the repository")
    return f"http://{match[1]}/{match[2]}"


def build_dev(root: Path, url: str) -> dict:
    """An index installing every plugin from the tip of ``main``, to try a change before releasing it.

    Meant for a private Forgejo: add ``<url>/raw/branch/main/index.dev.json`` as a repository in Panel."""
    url = url.rstrip("/")
    plugins = [read_plugin(directory) for directory in plugin_dirs(root)]
    for entry in plugins:
        entry["homepage"] = f"{url}/src/branch/main/plugins/{entry['id']}"
        entry["install"] = f"{url}/archive/main.tar.gz#subdirectory=plugins/{entry['id']}"
    name = f"{json.loads((root / 'repository.json').read_text())['name']} (dev)"
    return {"schema": 1, "name": name, "description": "Plugins as they are on main, before any release.", "homepage": url, "plugins": plugins}


def stale_dev_index(root: Path) -> bool:
    """Whether the development index matches the plugin metadata and repository homepage."""
    path = root / "index.dev.json"
    if not path.is_file():
        return False
    data = json.loads(path.read_text())
    return data["plugins"] != build_dev(root, data["homepage"])["plugins"]


def unchanged_versions(root: Path, previous_tag: str) -> list[str]:
    """Plugins modified since ``previous_tag`` without a new version: Panel would offer no update."""
    shown = subprocess.run(["git", "-C", str(root), "show", f"{previous_tag}:index.json"], capture_output=True, text=True)
    if shown.returncode:
        raise ValueError(f"cannot read index.json of {previous_tag}")
    released = {p["id"]: p["version"] for p in json.loads(shown.stdout)["plugins"]}
    stale = []
    for directory in plugin_dirs(root):
        if released.get(directory.name) != read_plugin(directory)["version"]:
            continue
        diff = ["git", "-C", str(root), "diff", "--quiet", previous_tag, "--", f"plugins/{directory.name}"]
        if subprocess.run(diff).returncode:
            stale.append(directory.name)
    return stale


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--tag")
    mode.add_argument("--dev", action="store_true")
    mode.add_argument("--check", action="store_true")
    parser.add_argument("--previous-tag", help="with --tag: require a new version for modified plugins")
    args = parser.parse_args()
    path = ROOT / "index.json"
    if args.tag:
        if args.previous_tag and (stale := unchanged_versions(ROOT, args.previous_tag)):
            raise ValueError(f"modified since {args.previous_tag}, bump the version of: {', '.join(stale)}")
        path.write_text(json.dumps(build(ROOT, args.tag), indent=2, ensure_ascii=False) + "\n")
        return
    if args.dev:
        url = os.environ.get("DEV_URL") or origin_url(ROOT)
        (ROOT / "index.dev.json").write_text(json.dumps(build_dev(ROOT, url), indent=2, ensure_ascii=False) + "\n")
        return
    json.loads(path.read_text())
    build(ROOT, "TAG")
    if stale_dev_index(ROOT):
        raise ValueError("index.dev.json is out of date: run scripts/build_index.py --dev")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError) as error:
        sys.exit(f"index: {error}")
