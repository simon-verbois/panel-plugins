"""What the plugin makes of the pages Toonkotsu serves (no browser: its answers are given)."""

from __future__ import annotations

import base64
import json
from io import BytesIO
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from helpers import make_plugin
from panel.sdk import BrowseKind, NotFoundError, PluginError, RemoteChapter
from panel.sdk.plugin import BrowserResponse
from panel_toonkotsu import ToonkotsuSource, _allowed
from PIL import Image

WORK = "wmade123"
ITEM = {"id": WORK, "title": "Made", "altTitle": "Meido", "native": "メイド", "cover": "a.jpg", "status": "completed",
        "authors": ["A"], "artists": ["A"], "originalLanguage": "ko", "tagNames": ["Drama"]}
CDN = "https://i.cdn.test"


def document(*rows, ld=None):
    """A page carrying ``rows`` the way Next.js does."""
    payload = "\n".join(row if isinstance(row, str) else json.dumps(row, separators=(",", ":"), ensure_ascii=False) for row in rows)
    html = f"<script>self.__next_f.push([1,{json.dumps(payload)}])</script>"
    if ld:
        html += f'<script type="application/ld+json">{json.dumps(ld)}</script>'
    return {"html": html, "summary": ""}


async def source(answers):
    plugin = await make_plugin(ToonkotsuSource)
    plugin.calls = []

    async def run(url, script, arg, **options):
        plugin.calls.append(url)
        return answers[urlsplit(url).path]

    plugin.ctx.web_browser.run = run
    return plugin


def table(*chapters):
    heads = [f"{WORK}~x~k{index}~" for index in range(len(chapters))]
    rows = [{"id": f"{index}|ch{chapter['number']}", "groups": [0], **chapter} for index, chapter in enumerate(chapters)]
    return {"chapters": {"heads": heads, "names": ["Team", "No group"], "fill": [["title", None], ["external", None]], "chapters": rows}}


async def test_catalogue_counts_pages_from_zero():
    result = {"result": {"items": [ITEM, {"id": "../x", "title": "No"}], "total": 40, "page": 1, "pages": 3}}
    plugin = await source({"/browse": document(result)})
    page = await plugin.search("made", page=2)
    assert [(e.remote_id, e.media_type, e.status, e.cover_url) for e in page.entries] == [
        (WORK, "manhwa", "ended", f"https://img.toonkotsu.com/api/cover/{WORK}/a.jpg?s=512"),
    ]
    assert page.has_next and parse_qs(urlsplit(plugin.calls[0]).query) == {"q": ["made"], "page": ["1"]}
    await plugin.browse(BrowseKind.POPULAR)
    assert parse_qs(urlsplit(plugin.calls[1]).query) == {"sort": ["follows"]}
    assert not (await plugin.search("made", filters={"language": "fr"})).entries and len(plugin.calls) == 2


async def test_series_keeps_the_site_release_of_each_chapter():
    chapters = table(
        {"number": "1", "alt": True, "date": ""}, {"number": "1", "date": 18016, "title": "Start"},
        {"number": "1", "alt": True, "date": ""}, {"number": "2.5", "date": "2026-01-02T03:04:05Z", "groups": [1]},
        {"number": "3", "external": "https://official.test/3"},
    )
    plugin = await source({
        f"/manga/{WORK}": document({"manga": ITEM}, chapters, ld={"@type": "ComicSeries", "alternateName": ["Made!"], "description": "Short…"}),
        "/manga/wgone123": document("E:NEXT_HTTP_ERROR_FALLBACK;404"),
        "/manga/wcut1234": document({"other": 1}),
    })
    work = await plugin.get_work(WORK)
    assert (work.alt_titles, work.authors, work.summary) == (["Meido", "メイド", "Made!"], ["A"], "Short…")
    assert [(c.remote_id, c.number, c.title, c.scanlator_or_edition, c.downloadable) for c in work.chapters] == [
        (f"{WORK}~x~k1~ch1", "1", "Start", "Team", True), (f"{WORK}~x~k3~ch2.5", "2.5", None, None, True),
        (f"{WORK}~x~k4~ch3", "3", None, "Team", False),
    ]
    assert work.chapters[0].published_at.date().isoformat() == "2019-04-30"
    assert await plugin.get_work(WORK) == work and len(plugin.calls) == 1  # cached
    with pytest.raises(NotFoundError):
        await plugin.get_work("wgone123")
    with pytest.raises(PluginError):
        await plugin.get_work("wcut1234")


def picture(color, size, format="PNG"):
    out = BytesIO()
    Image.new("RGB", size, color).save(out, format=format)
    return out.getvalue()


def strips():
    tags = "".join(
        f'<image x="0" y="{y}" width="8" height="4" href="data:image/png;base64,{base64.b64encode(picture(color, (8, 4))).decode()}"/>'
        for y, color in ((0, "red"), (4, "blue"))
    )
    return f'<svg xmlns="http://www.w3.org/2000/svg" width="8" height="8"><use href="#s0"/>{tags}</svg>'.encode()


async def test_downloads_pages_and_stitches_strips(tmp_path):
    chapter = f"{WORK}~x~k0~ch1"
    pages = {0: picture("green", (8, 8)), 1: strips()}
    reader = document({"chapter": {"id": chapter, "pages": 2, "external": None}}, f':HC"{CDN}"')
    plugin = await source({f"/read/{chapter}": reader})
    requested = []
    target = {"host": CDN}

    async def request(method, url, **options):
        requested.append(url)
        assert options["headers"] == {"Referer": "https://toonkotsu.com/"}
        number = int(url.rsplit("/", 1)[1])
        if url.startswith("https://img.toonkotsu.com/"):
            response = httpx.Response(302, headers={"Location": f"{target['host']}/p/{number}"})
        else:
            response = httpx.Response(200, content=pages[number])
        return BrowserResponse(response, {})

    async def no_progress(done, total):
        return None

    plugin.ctx.web_browser.request = request
    result = await plugin.download(WORK, RemoteChapter(remote_id=chapter, number="1"), tmp_path, no_progress)
    files = sorted(result.path.iterdir())
    assert [f.name for f in files] == ["00001.png", "00002.webp"] and files[0].read_bytes() == pages[0]
    with Image.open(files[1]) as image:
        assert image.size == (8, 8)
        top, bottom = image.getpixel((4, 1)), image.getpixel((4, 6))
        assert top[0] > 200 and top[2] < 60 and bottom[2] > 200 and bottom[0] < 60

    target["host"], requested[:] = "https://evil.test", []
    with pytest.raises(PluginError):
        await plugin.download(WORK, RemoteChapter(remote_id=chapter), tmp_path / "evil", no_progress)
    assert len(requested) == 1
    for other in ("wother12~x~k0~ch1", f"{WORK}~x~k0~ch1/../../x"):
        with pytest.raises(PluginError):
            await plugin.download(WORK, RemoteChapter(remote_id=other), tmp_path, no_progress)


async def test_links_and_reachable_addresses():
    plugin = await source({})
    assert await plugin.resolve_url(f"https://toonkotsu.com/manga/{WORK}") == WORK
    assert await plugin.resolve_url(f"https://toonkotsu.com/read/{WORK}~x~k0~ch1") == WORK
    assert await plugin.resolve_url("https://toonkotsu.com/browse") is None
    assert await plugin.resolve_url(f"https://evil.test/manga/{WORK}") is None
    assert _allowed("https://toonkotsu.com/browse") and _allowed("https://challenges.cloudflare.com/x")
    assert not _allowed("https://llvpn.com/tag.min.js")
