#!/usr/bin/env python3
"""Load an installed plugin with Panel's SDK and compare its manifest with its pyproject.toml.

Usage: validate_plugin.py <plugin dir> <pip --target directory>
"""

from __future__ import annotations

import importlib.metadata
import sys
from pathlib import Path

from build_index import read_plugin
from panel.sdk.plugin import SDK_API_VERSION, Plugin


def main(directory: Path, target: Path) -> None:
    expected = read_plugin(directory)
    sys.path.append(str(target))
    entry_points = [
        ep
        for dist in importlib.metadata.distributions(path=[str(target)])
        for ep in dist.entry_points
        if ep.group == "panel.plugins"
    ]
    assert len(entry_points) == 1, f"{expected['id']}: expected one entry point, found {len(entry_points)}"
    cls = entry_points[0].load()
    assert isinstance(cls, type) and issubclass(cls, Plugin), f"{expected['id']}: the entry point must be a Plugin class"
    manifest = cls.manifest
    for key in ("id", "version"):
        assert getattr(manifest, key) == expected[key], f"{expected['id']}: manifest.{key} differs from pyproject.toml"
    capabilities = sorted(c.value for c in cls.capabilities())
    assert capabilities == sorted(expected["capabilities"]), f"{expected['id']}: capabilities are {capabilities}"
    assert SDK_API_VERSION in manifest.api_versions, f"{expected['id']}: SDK API {SDK_API_VERSION} not supported"
    print(f"{expected['id']} {expected['version']}: OK")


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))
