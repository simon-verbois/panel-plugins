"""MangaDraft public chapters."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path

import httpx
import pytest
import respx
from helpers import make_plugin
from panel.sdk import BookKind, UnsupportedOperation
from panel_mangadraft import MangaDraftSource, build_chapters
from PIL import Image

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text()


def image_bytes(color: str) -> bytes:
    output = BytesIO()
    Image.new("RGB", (4, 8), color).save(output, "PNG")
    return output.getvalue()


async def no_progress(done: int, total: int | None) -> None:
    pass


@respx.mock
async def test_mangadraft_plugin():
    plugin = await make_plugin(MangaDraftSource)
    respx.get("https://www.mangadraft.com/api/search/project").mock(return_value=httpx.Response(200, text=fixture("mangadraft_search.json")))
    respx.get("https://www.mangadraft.com/api/project/26062").mock(return_value=httpx.Response(200, text=fixture("mangadraft_project.json")))
    respx.get("https://www.mangadraft.com/api/project/26062/categories").mock(return_value=httpx.Response(200, text=fixture("mangadraft_categories.json")))
    page = await plugin.search("railos")
    assert page.entries[0].remote_id == "26062"
    work = await plugin.get_work("26062")
    assert work.title == "Raïlos" and work.language == "fr" and work.summary
    assert work.chapters and work.chapters[0].number == "1" and work.chapters[0].volume == "1"
    assert all(c.published_at for c in work.chapters)


@respx.mock
async def test_mangadraft_download_imports_only_the_public_chapter_group(tmp_path):
    plugin = await make_plugin(MangaDraftSource)
    site = "https://www.mangadraft.com"
    project_data = {"data": {"id": 20, "name": "Demo", "url": f"{site}/manga/demo"}}
    categories = [{"id": 30, "type": "TOME", "is_free": True}, {"id": 31, "type": "TOME", "is_free": True, "ad_unlock": True}]
    respx.get(f"{site}/api/project/20").respond(json=project_data)
    respx.get(f"{site}/api/project/20/categories").respond(json={"data": categories})
    respx.get(f"{site}/manga/demo").respond(text='<a href="/reader/demo/c.30">Read</a>')
    respx.get(f"{site}/reader/demo/c.30").respond(302, headers={"Location": "/reader/demo/101"})
    api = respx.get(f"{site}/api/reader/listPages").respond(json={
        "31": [{"id": 200, "number": 1, "url": f"{site}/other.png"}],
        "30": [
            {"id": 102, "number": 2, "url": f"{site}/second.png"},
            {"id": 101, "number": 1, "url": f"{site}/image/page/first"},
        ],
    })
    red, blue = image_bytes("red"), image_bytes("blue")
    first = respx.get(f"{site}/image/page/first", params={"size": "full"}).respond(content=red)
    respx.get(f"{site}/second.png").respond(content=blue)
    public, locked = await plugin.list_chapters("20")
    with pytest.raises(UnsupportedOperation):
        await plugin.download("20", locked, tmp_path, no_progress)
    result = await plugin.download("20", public, tmp_path, no_progress)
    assert api.calls[0].request.url.params["first_page"] == "101"
    assert first.called
    assert [page.read_bytes() for page in sorted(result.path.iterdir())] == [red, blue]


@pytest.mark.parametrize("project_page, reader_page", [
    # A work without chapters links to its pages.
    ('<a href="/reader/demo/102">2</a><a href="/reader/demo/101">1</a>', None),
    # The reader of a novel opens on the first page instead of redirecting to it.
    ('<a href="/reader/demo/c.30">Read</a>', '<script>window.firstPage = {"id":101,"number":1};</script>'),
])
@respx.mock
async def test_mangadraft_finds_the_first_page_without_a_redirect(tmp_path, project_page, reader_page):
    plugin = await make_plugin(MangaDraftSource)
    site = "https://www.mangadraft.com"
    respx.get(f"{site}/api/project/20").respond(json={"data": {"id": 20, "name": "Demo", "url": f"{site}/manga/demo"}})
    respx.get(f"{site}/api/project/20/categories").respond(json={"data": [{"id": 30, "type": "ROOT", "is_free": True}]})
    respx.get(f"{site}/manga/demo").respond(text=project_page)
    if reader_page:
        respx.get(f"{site}/reader/demo/c.30").respond(text=reader_page)
    api = respx.get(f"{site}/api/reader/listPages").respond(json={"30": [{"id": 101, "number": 1, "url": f"{site}/first.png"}]})
    respx.get(f"{site}/first.png").respond(content=image_bytes("red"))
    [chapter] = await plugin.list_chapters("20")

    await plugin.download("20", chapter, tmp_path, no_progress)

    assert api.calls[0].request.url.params["first_page"] == "101"


def test_mangadraft_volumes_without_chapters():
    chapters = build_chapters(
        [
            {"id": 1, "type": "TOME", "parent_id": None, "order": 1, "name": "Tome 1", "published": 1},
            {"id": 2, "type": "TOME", "parent_id": None, "order": 2, "name": "Tome 2", "published": 1},
            {"id": 3, "type": "TOME", "parent_id": None, "order": 3, "name": "Brouillon", "published": 0},
        ],
        "fr",
        None,
    )
    assert [(c.kind, c.number) for c in chapters] == [(BookKind.VOLUME, "1"), (BookKind.VOLUME, "2")]
