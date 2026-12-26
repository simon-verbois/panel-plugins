"""What the plugin makes of the answers of MangaFire's API (no network, no JavaScript: both are given)."""

from __future__ import annotations

from io import BytesIO

import pytest
import respx
from helpers import make_plugin
from panel.sdk import BrowseKind, NotFoundError, PluginError
from panel_mangafire import MangaFireSource, signer
from PIL import Image

SITE = "https://mangafire.to"
CDN = "https://s.mfcdn.nl/build/assets"
IMAGE = "https://a1.mfcdn2.xyz/mf/abc{}/h/p.jpg"
POSTER = {"large": "https://s.mfcdn.nl/images/poster/a.webp"}


async def no_progress(done, total):
    return None


async def source(answers, **config):
    plugin = await make_plugin(MangaFireSource, **config)
    plugin.calls = []

    async def get(path, params=None):
        plugin.calls.append((path, params or {}))
        answer = answers[path]
        return answer(params or {}) if callable(answer) else answer

    plugin.api.get = get
    return plugin


def row(identifier, number, language, **values):
    return {"id": identifier, "number": number, "language": language, "type": "unofficial", "name": None, "volume": None,
            "created_at": 0, **values}


def title(**values):
    return {"data": {"id": "jpn", "title": "Made", "type": "manga", "status": "releasing", "poster": POSTER,
                     "alt_titles": ["メイド", " "], "authors": [{"name": "A"}], "artists": [{"name": "A"}],
                     "genres": [{"name": "Drama"}], "synopsis_html": "<p>Text &amp; more</p>", "languages": ["en", "fr", "de"],
                     **values}}


def listing(*rows, more=False):
    return {"data": list(rows), "meta": {"has_more": more}}


async def test_catalogue_pages():
    items = [{"id": "jpn", "title": "Made", "type": "manga", "poster": POSTER},
             {"id": "x2w98", "title": "Fortunes", "type": "other", "poster": {"large": "https://elsewhere.test/a.webp"}},
             {"id": "../me", "title": "No"}]
    plugin = await source({"/titles": listing(*items, more=True)})
    page = await plugin.search("made", page=2)
    assert [(e.remote_id, e.media_type, e.cover_url) for e in page.entries] == [("jpn", "manga", POSTER["large"]), ("x2w98", None, None)]
    assert page.has_next and plugin.calls[0][1] == {"keyword": "made", "order": {"relevance": "desc"}, "page": 2, "limit": 30}
    await plugin.browse(BrowseKind.POPULAR)
    assert plugin.calls[1][1]["order"] == {"follows_total": "desc"}
    assert not (await plugin.search("made", filters={"language": "de"})).entries and len(plugin.calls) == 2


async def test_series_lists_the_configured_languages_once_each():
    pages = {
        ("fr", 1): listing(row("c2", 2, "fr", volume=1, name="Deux"), row("c2b", 2, "fr"), more=True),
        ("fr", 2): listing(row("c71", 71.5, "fr"), row("c71o", 71.5, "fr", type="official")),
        ("en", 1): listing(row("c2en", 2, "en")),
    }
    plugin = await source({
        "/titles/jpn": title(),
        "/titles/jpn/chapters": lambda params: pages[params["language"], params["page"]],
    })
    work = await plugin.get_work("jpn")
    assert (work.status, work.media_type, work.alt_titles, work.authors, work.summary) == ("ongoing", "manga", ["メイド"], ["A"], "Text & more")
    assert [(c.remote_id, c.number, c.volume, c.title, c.language) for c in work.chapters] == [
        ("c2", "2", "1", "Deux", "fr"), ("c71o", "71.5", None, None, "fr"), ("c2en", "2", None, None, "en"),
    ]
    assert await plugin.get_work("jpn") == work and len(plugin.calls) == 4  # cached
    with pytest.raises(NotFoundError):
        await plugin.get_work("../me")


@respx.mock
async def test_downloads_every_page_in_order_with_the_site_as_referer(tmp_path):
    contents = []
    for number, color in ((1, "red"), (2, "blue")):
        out = BytesIO()
        Image.new("RGB", (4, 4), color).save(out, format="PNG")
        contents.append(out.getvalue())
        respx.get(IMAGE.format(number), headers={"Referer": f"{SITE}/"}).respond(content=out.getvalue())
    answers = {
        "/titles/jpn": title(languages=["fr"]),
        "/titles/jpn/chapters": listing(row("c2", 2, "fr")),
        "/chapters/c2": {"data": {"pages": {"items": [{"url": IMAGE.format(1)}, {"url": IMAGE.format(2)}]}}},
    }
    plugin = await source(answers)
    chapter, = await plugin.list_chapters("jpn")
    result = await plugin.download("jpn", chapter, tmp_path, no_progress)
    assert result.pages == 2 and [p.read_bytes() for p in sorted(result.path.iterdir())] == contents

    for broken in ([], [{"url": "https://evil.test/mf/a.jpg"}]):
        answers["/chapters/c2"] = {"data": {"pages": {"items": broken}}}
        with pytest.raises(PluginError):
            await plugin.download("jpn", chapter, tmp_path / "broken", no_progress)


@respx.mock
async def test_requests_are_signed_by_the_site_script(monkeypatch):
    boxes = []

    class Box:
        def __init__(self, modules):
            self.modules = modules
            boxes.append(self)

        async def call(self, value):
            if "path" in value:
                return f"{SITE}/api/v2{value['path']}?vrf=x"
            return {"decrypted": value["body"]}

        async def close(self):
            return None

    monkeypatch.setattr(signer, "JsSandbox", Box)
    respx.get(f"{SITE}/browse").respond(text=f'<script type="module" src="{CDN}/main-1.js"></script>')
    respx.get(f"{CDN}/main-1.js").respond(
        text='import{a as M,r as te}from"./polyfill-1.js";'
        "de.interceptors.request.use(e=>M(e,e=>de.getUri(e))),de.interceptors.response.use(e=>(ae(e),te(e)),x)"
    )
    respx.get(f"{CDN}/polyfill-1.js").respond(text='import"./runtime-1.js";')
    respx.get(f"{CDN}/runtime-1.js").respond(text="export const n=1;")
    respx.get(f"{SITE}/api/v2/titles?vrf=x").respond(content=b"secret", headers={"x-enc": "1"})
    respx.get(f"{SITE}/api/v2/titles/gone?vrf=x").respond(404, json={})

    plugin = await make_plugin(MangaFireSource)
    assert await plugin.api.get("/titles") == {"decrypted": "c2VjcmV0"}
    modules = boxes[0].modules
    assert list(modules) == ["browser.js", "runtime-1.js", "polyfill-1.js", "entry.js"]
    assert 'import { a as sign, r as decrypt } from "./polyfill-1.js"' in modules["entry.js"]
    with pytest.raises(NotFoundError):
        await plugin.api.get("/titles/gone")
    assert len(boxes) == 1


async def test_links():
    plugin = await source({})
    assert await plugin.resolve_url(f"{SITE}/title/jpn-made-in-abysss/chapter/43ejpj") == "jpn"
    assert await plugin.resolve_url(f"{SITE}/browse") is None
    assert await plugin.resolve_url("https://evil.test/title/jpn") is None
