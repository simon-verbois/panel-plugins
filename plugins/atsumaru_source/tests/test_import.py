"""From the public site to the library, through Panel's services."""

from __future__ import annotations

import asyncio
from zipfile import ZipFile

import respx
from flows import image_bytes, make_library
from panel.models import Book, MediaFile, PluginInstance
from sqlalchemy import select

PLUGIN = "atsumaru_source"


@respx.mock
async def test_atsumaru_imports_chapters_and_native_volumes(core, library_dir):
    base = "https://atsu.moe"
    cdn = "https://cdn.atsu.moe"
    work_id = "TestComic"
    instance, = core.plugins.by_plugin("atsumaru_source")
    async with core.db.session() as session:
        record = await session.get(PluginInstance, instance.record_id)
        record.config = core.plugins.prepare_config("atsumaru_source", {"authorized_works": [f"{base}/manga/{work_id}"]})
    await core.plugins.reload_instance(instance.record_id)
    instance, = core.plugins.by_plugin("atsumaru_source")
    instance.http.set_rate_limit(None)

    releases = [
        {"id": "c1", "number": 1, "title": "Chapter 1", "pageCount": 2, "scanlationMangaId": "group"},
        {"id": "v2", "number": 2, "title": "Volume 2", "pageCount": 2, "scanlationMangaId": "group"},
        {"id": "locked", "number": 8, "title": "Chapter 8", "pageCount": 2, "locked": True},
    ]
    respx.get(f"{base}/api/manga/page", params={"id": work_id}).respond(json={"mangaPage": {
        "id": work_id, "title": "Example Atsumaru Comic", "type": "Manga", "medium": "Comic",
        "chapters": releases[:1], "hasMoreChapters": True, "hasVolumes": True,
        "scanlators": [{"id": "group", "name": "Test group"}],
    }})
    respx.get(f"{base}/api/manga/allChapters", params={"mangaId": work_id}).respond(json={"chapters": releases})
    respx.get(f"{base}/api/volumes", params={"mangaId": work_id}).respond(json={"volumes": [
        {"number": 1, "firstChapter": 1, "lastChapter": 6},
        {"number": 2, "firstChapter": 7, "lastChapter": 12},
    ]})
    for identifier in ("c1", "v2"):
        pages = [{"number": index, "image": f"/static/pages/{identifier}/{index}.png"} for index in (1, 0)]
        respx.get(f"{base}/api/read/chapter", params={"mangaId": work_id, "chapterId": identifier}).respond(
            json={"readChapter": {"id": identifier, "pages": pages}}
        )
        for page in pages:
            respx.get(cdn + page["image"]).respond(content=image_bytes(color=("red", "blue")[page["number"]]))

    work = await instance.plugin.get_work(work_id)
    assert [(release.kind, release.number, release.volume, release.downloadable) for release in work.chapters] == [
        ("chapter", "1", "1", True), ("volume", "2", "2", True), ("chapter", "8", "2", False),
    ]
    library_id = await make_library(core, library_dir, default_language="en", assemble_volumes=False)
    series_id = await core.monitoring.add_series_from_source(
        library_id=library_id, instance_id=instance.record_id, remote_id=work_id, monitor_mode="all",
    )
    await core.monitoring.refresh_series(series_id)
    assert await core.monitoring.search_wanted(series_id=series_id) == 2
    await core.downloads._dispatch()
    await asyncio.gather(*core.downloads._tasks.values())

    async with core.db.session() as session:
        imported = (await session.execute(select(Book, MediaFile).join(MediaFile).order_by(Book.number))).all()
    assert [(book.kind, book.number, media.format, media.page_count) for book, media in imported] == [
        ("chapter", "1", "cbz", 2), ("volume", "2", "cbz", 2),
    ]
    for _, media in imported:
        with ZipFile(library_dir / media.path) as archive:
            images = [name for name in archive.namelist() if name.endswith(".jpg")]
            assert [archive.read(name) for name in images] == [image_bytes(color="red"), image_bytes(color="blue")]
