"""From the public site to the library, through Panel's services."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from zipfile import ZipFile

import respx
from flows import image_bytes, make_library
from panel.models import DownloadItem, MediaFile
from sqlalchemy import select

PLUGIN = "webtoon_source"


@respx.mock
async def test_public_webtoon_download_reuses_catalogue_and_import_queue(core, library_dir):
    work_id = "en/fantasy/tower-of-god/list?title_no=95"
    catalogue = json.loads((Path(__file__).parent / "fixtures/wt_episodes.json").read_text())
    episodes = catalogue["result"]["episodeList"][:2]
    catalogue["result"]["episodeList"] = episodes
    for episode in episodes:
        viewer = "https://www.webtoons.com" + episode["viewerLink"]
        if episode is episodes[0]:
            respx.get(viewer).respond(text='<img class="_images" data-url="https://cdn.pstatic.net/page.jpg">')
        else:
            respx.get(viewer).respond(403)
    respx.get(f"https://www.webtoons.com/{work_id}").respond(text='<h1 class="subj">Tower of God</h1>')
    respx.get(url__startswith="https://m.webtoons.com/api/v1/webtoon/95/episodes").respond(json=catalogue)
    respx.get("https://cdn.pstatic.net/page.jpg").respond(content=image_bytes())
    library_id = await make_library(core, library_dir)
    instance, = core.plugins.by_plugin("webtoon_source")
    series_id = await core.monitoring.add_series_from_source(
        library_id=library_id, instance_id=instance.record_id, remote_id=work_id, monitor_mode="all",
    )
    await core.monitoring.refresh_series(series_id)
    assert await core.monitoring.search_wanted(series_id=series_id) == 2
    await core.downloads._dispatch()
    await asyncio.gather(*core.downloads._tasks.values())

    async with core.db.session() as session:
        imported = (await session.scalars(select(MediaFile))).one()
        queue = (await session.scalars(select(DownloadItem).order_by(DownloadItem.id))).all()
        assert imported.format == "cbz" and imported.page_count == 1
        assert [item.status for item in queue] == ["completed", "failed"]
        assert queue[1].attempts == 1 and queue[1].next_attempt_at is None
    with ZipFile(library_dir / imported.path) as archive:
        assert "ComicInfo.xml" in archive.namelist()
