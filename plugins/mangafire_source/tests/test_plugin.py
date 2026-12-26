"""What the plugin makes of the pages MangaFire displays (no browser: its answers are given)."""

from __future__ import annotations

from io import BytesIO
from urllib.parse import parse_qs, urlsplit

import pytest
import respx
from helpers import make_plugin
from panel.sdk import BrowseKind, NotFoundError, PluginError
from panel_mangafire import MangaFireSource, _allowed
from PIL import Image

IMAGE = "https://a1.mfcdn2.xyz/mf/abc{}/h/p.jpg"


async def no_progress(done, total):
    return None


async def source(answers, **config):
    plugin = await make_plugin(MangaFireSource, **config)
    plugin.calls = []

    async def run(url, script, arg, **options):
        plugin.calls.append((url, arg))
        return next(value for path, value in answers.items() if urlsplit(url).path == path)

    plugin.ctx.web_browser.run = run
    return plugin


def row(identifier, label, flag, *, volume="", title="", work="jpn"):
    return {"path": f"/title/{work}-made/chapter/{identifier}", "label": label, "flag": f"https://flagcdn.com/w40/{flag}.png", "volume": volume, "title": title}


def title(**values):
    return {"title": "Made", "alt": ["メイド", " "], "cover": "https://s.mfcdn.nl/images/poster/a.webp", "badges": ["Manga", "2012", "Releasing"],
            "authors": ["A", "A"], "genres": ["Drama"], "summary": "Text", "chapters": [], **values}


async def test_catalogue_pages():
    plugin = await source({"/browse": {"next": True, "rows": [
        {"path": "/title/jpn-made-in-abysss", "title": "Made in Abyss", "meta": "Manga · #1854", "cover": "https://s.mfcdn.nl/images/poster/a@100.webp"},
        {"path": "/title/x2w98", "title": "Fortunes", "meta": "Other", "cover": "https://elsewhere.test/a.webp"},
        {"path": "https://elsewhere.test/title/abc", "title": "No", "meta": "", "cover": None},
    ]}})
    page = await plugin.search("made in abyss", page=2)
    assert [(e.remote_id, e.media_type, e.cover_url) for e in page.entries] == [
        ("jpn", "manga", "https://s.mfcdn.nl/images/poster/a.webp"), ("x2w98", None, None),
    ]
    assert page.has_next and parse_qs(urlsplit(plugin.calls[0][0]).query) == {"keyword": ["made in abyss"], "sort": ["relevance:desc"], "page": ["2"]}
    await plugin.browse(BrowseKind.POPULAR)
    assert "follows_total" in plugin.calls[1][0]
    assert not (await plugin.search("made", filters={"language": "de"})).entries and len(plugin.calls) == 2


async def test_chapters_take_the_language_of_their_flag_once_each():
    plugin = await source({"/title/jpn": title(chapters=[
        row("c2", "Ch. 2", "fr", volume="Vol 1", title="Deux"), row("c2b", "Ch. 2", "fr"), row("c2en", "Ch. 2", "gb"),
        row("x", "Ch. 3", "de"), row("other", "Ch. 4", "fr", work="abc"), row("c71", "Ch. 71.5", "mx"),
    ]), "/title/gone": {"missing": True}, "/title/cut": title(incomplete=True)})
    work = await plugin.get_work("jpn")
    assert (work.status, work.media_type, work.alt_titles, work.authors) == ("ongoing", "manga", ["メイド"], ["A"])
    assert [(c.remote_id, c.number, c.volume, c.title, c.language) for c in work.chapters] == [
        ("c2", "2", "1", "Deux", "fr"), ("c2en", "2", None, None, "en"), ("c71", "71.5", None, None, "es-la"),
    ]
    assert plugin.calls[0][1] == ["French", "English"]
    assert await plugin.get_work("jpn") == work and len(plugin.calls) == 1  # cached
    with pytest.raises(NotFoundError):
        await plugin.get_work("gone")
    with pytest.raises(PluginError):
        await plugin.get_work("cut")
    with pytest.raises(NotFoundError):
        await plugin.get_work("../me")


@respx.mock
async def test_downloads_every_page_in_order_with_the_site_as_referer(tmp_path):
    contents = []
    for number, color in ((1, "red"), (2, "blue")):
        out = BytesIO()
        Image.new("RGB", (4, 4), color).save(out, format="PNG")
        contents.append(out.getvalue())
        respx.get(IMAGE.format(number), headers={"Referer": "https://mangafire.to/"}).respond(content=out.getvalue())
    pages = {"2": IMAGE.format(2), "1": IMAGE.format(1)}
    path = "/title/jpn/chapter/c2"
    answers = {"/title/jpn": title(chapters=[row("c2", "Ch. 2", "fr")]), path: {"total": 2, "pages": pages}}
    plugin = await source(answers)
    chapter, = await plugin.list_chapters("jpn")
    result = await plugin.download("jpn", chapter, tmp_path, no_progress)
    assert result.pages == 2 and [p.read_bytes() for p in sorted(result.path.iterdir())] == contents

    for broken in ({"total": 3, "pages": pages}, {"total": 1, "pages": {"1": "https://evil.test/mf/a.jpg"}}, {"total": 0, "pages": {}}):
        answers[path] = broken
        with pytest.raises(PluginError):
            await plugin.download("jpn", chapter, tmp_path / "broken", no_progress)


async def test_links_and_reachable_addresses():
    plugin = await source({})
    assert await plugin.resolve_url("https://mangafire.to/title/jpn-made-in-abysss/chapter/43ejpj") == "jpn"
    assert await plugin.resolve_url("https://mangafire.to/browse") is None
    assert await plugin.resolve_url("https://evil.test/title/jpn") is None
    assert _allowed("https://mangafire.to/title/jpn") and _allowed(IMAGE.format(1))
    assert not _allowed("https://mfcdn2.xyz.evil.test/mf/a.jpg") and not _allowed("https://a1.mfcdn2.xyz/other")
