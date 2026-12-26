"""A real Panel core with the plugin under test (``PLUGIN`` in the test module), without network."""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from helpers import MockChrome
from panel.config import Settings
from panel.core.context import PanelCore
from panel.models import Library
from PIL import Image


@pytest.fixture
async def core(request, tmp_path: Path, monkeypatch):
    # curl would reach the network: every page goes through the mocked Chrome instead.
    monkeypatch.setattr("panel.core.plugins.impersonate_chrome", None, raising=False)
    settings = Settings(
        data_dir=tmp_path / "data",
        run_background=False,
        plugin_registries="",
        disabled_plugins="anilist,bedetheque,bnf,googlebooks,mangadex,mangaupdates,openlibrary,wikipedia",
    )
    panel = PanelCore(settings)
    panel.plugins.web_browser = MockChrome()
    await panel.start()
    await panel.plugins.ensure_default_instances(installed=request.module.PLUGIN)
    try:
        yield panel
    finally:
        await panel.stop()


@pytest.fixture
def library_dir(tmp_path: Path) -> Path:
    path = tmp_path / "manga"
    path.mkdir()
    return path


def image_bytes(width: int = 800, height: int = 1200, color: str = "red") -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (width, height), color).save(out, format="JPEG")
    return out.getvalue()


async def make_library(core: PanelCore, root: Path, **kwargs) -> int:
    async with core.db.session() as session:
        library = Library(name=kwargs.pop("name", "Manga"), root_path=str(root), media_type=kwargs.pop("media_type", "manga"), **kwargs)
        session.add(library)
        await session.flush()
        return library.id
