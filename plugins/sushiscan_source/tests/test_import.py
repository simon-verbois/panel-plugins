"""From the public site to the library, through Panel's services."""

from __future__ import annotations

import asyncio
import json
from zipfile import ZipFile

import respx
from flows import image_bytes, make_library
from panel.models import DownloadItem, MediaFile
from sqlalchemy import select

PLUGIN = "sushiscan_source"


@respx.mock
async def test_sushiscan_imports_complete_public_volume_only(core, library_dir):
    base = "https://sushiscan.net"
    cdn = "https://c1.sushiscan.net"
    first_page = "/wp-content/uploads/series/test-manga/volume-1/first.jpg"
    work_id = "test-manga"
    respx.get(f"{base}/catalogue/{work_id}/").respond(text="""
        <h1 class="entry-title">Test Manga</h1>
        <table class="infotable"><tr><td>Type</td><td>Manga</td></tr></table>
        <div id="chapterlist"><ul>
          <li><a href="/test-volume-1/">Volume 1</a></li>
          <li><a href="/test-volume-2/">Volume 2</a></li>
          <li><a href="/test-volume-3/">Volume 3</a></li>
        </ul></div>
    """)
    for number, (protected, pages) in enumerate((
        (False, [first_page, f"{cdn}/second.jpg"]),
        (True, [f"{cdn}/private.jpg"]),
        (False, [first_page, f"{cdn}/missing.jpg"]),
    ), 1):
        manifest = {"protected": protected, "sources": [{"source": "Server 1", "images": pages}]}
        respx.get(f"{base}/test-volume-{number}/").respond(text=f"<script>ts_reader.run({json.dumps(manifest)});</script>")
    first = respx.get(f"{base}{first_page}").respond(content=image_bytes())
    respx.get(f"{cdn}/second.jpg").respond(302, headers={"Location": "https://c2.sushiscan.net/second.jpg"})
    second = respx.get("https://c2.sushiscan.net/second.jpg").respond(content=image_bytes())
    private = respx.get(f"{cdn}/private.jpg").respond(content=image_bytes())
    respx.get(f"{cdn}/missing.jpg").respond(404)
    library_id = await make_library(core, library_dir)
    instance, = core.plugins.by_plugin("sushiscan_source")
    instance.http.set_rate_limit(None)
    series_id = await core.monitoring.add_series_from_source(
        library_id=library_id, instance_id=instance.record_id, remote_id=work_id, monitor_mode="all",
    )
    await core.monitoring.refresh_series(series_id)
    assert await core.monitoring.search_wanted(series_id=series_id) == 3
    await core.downloads._dispatch()
    await asyncio.gather(*core.downloads._tasks.values())

    async with core.db.session() as session:
        imported = (await session.scalars(select(MediaFile))).one()
        queue = (await session.scalars(select(DownloadItem).order_by(DownloadItem.id))).all()
        assert imported.format == "cbz" and imported.page_count == 2
        assert [item.status for item in queue] == ["completed", "failed", "failed"]
    assert not private.called
    assert first.calls.last.request.headers["Cookie"] == ""
    assert second.calls.last.request.headers["Referer"] == f"{base}/test-volume-1/"
    with ZipFile(library_dir / imported.path) as archive:
        assert len([name for name in archive.namelist() if name.endswith((".png", ".jpg"))]) == 2
        assert "ComicInfo.xml" in archive.namelist()
