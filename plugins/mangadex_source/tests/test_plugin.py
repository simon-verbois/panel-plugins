"""MangaDex as a source: chapters of the wanted languages, one version of each, and the pages from MangaDex@Home."""

import httpx
import pytest
import respx
from flows import image_bytes
from helpers import make_plugin
from panel.sdk import FileFormat, NotFoundError, SourceQuery, UnsupportedOperation
from panel_mangadex_source import API_URL, MangaDexSource

MID = "bd6d0982-0091-4945-ad70-c028ed3c0917"
HOME = "https://abc.def.mangadex.network/token"


async def no_progress(done, total):
    return None


def chapter(identifier: str, number: str | None, language: str = "fr", *, pages: int = 20, publish: str = "2025-01-01T00:00:00+00:00", **attributes):
    return {
        "id": identifier, "type": "chapter",
        "attributes": {"chapter": number, "volume": None, "title": None, "translatedLanguage": language, "pages": pages, "publishAt": publish, "externalUrl": None, **attributes},
        "relationships": [{"type": "scanlation_group", "attributes": {"name": "Team A"}}],
    }  # fmt: skip


def work(identifier: str = MID, title: str = "Mushoku Tensei - Isekai Ittara Honki Dasu"):
    return {
        "id": identifier, "type": "manga",
        "attributes": {"title": {"en": title}, "altTitles": [{"ja": "無職転生"}, {"fr": "Mushoku Tensei : Nouvelle vie, nouvelle chance"}], "originalLanguage": "ja", "status": "ongoing", "description": {"en": "A man..."}},
        "relationships": [{"type": "author", "attributes": {"name": "Rifujin na Magonote"}}, {"type": "cover_art", "attributes": {"fileName": "c.jpg"}}],
    }  # fmt: skip


@respx.mock
async def test_chapters_of_the_wanted_languages_one_version_of_each():
    feed = respx.get(f"{API_URL}/manga/{MID}/feed").respond(json={"result": "ok", "total": 7, "data": [
        chapter("c1", "1", pages=18), chapter("c1b", "1", pages=22),  # another group's, with more pages
        chapter("c2", "2", volume="1"), chapter("c2en", "2", "en"),
        chapter("c3", "3", externalUrl="https://official.example/3"), chapter("c4", None), chapter("c5", "5", pages=0),
    ]})
    source = await make_plugin(MangaDexSource, languages=["fr", "en"])
    chapters = await source.list_chapters(MID)

    assert [(c.remote_id, c.number, c.language, c.volume, c.scanlator_or_edition) for c in chapters] == [
        ("c2en", "2", "en", None, "Team A"), ("c1b", "1", "fr", None, "Team A"), ("c2", "2", "fr", "1", "Team A"),
    ]
    assert all(c.format == FileFormat.IMAGES and c.downloadable and c.url.endswith(c.remote_id) for c in chapters)
    params = feed.calls[0].request.url.params
    assert params.get_list("translatedLanguage[]") == ["fr", "en"] and params["includeExternalUrl"] == "0" and params["includeEmptyPages"] == "0"
    assert "pornographic" not in params.get_list("contentRating[]")


@respx.mock
async def test_a_long_feed_is_read_page_after_page():
    pages = [
        {"result": "ok", "total": 501, "data": [chapter(f"c{n}", str(n)) for n in range(500)]},
        {"result": "ok", "total": 501, "data": [chapter("last", "500")]},
    ]
    feed = respx.get(f"{API_URL}/manga/{MID}/feed").mock(side_effect=[httpx.Response(200, json=p) for p in pages])
    source = await make_plugin(MangaDexSource)
    assert len(await source.list_chapters(MID)) == 501
    assert [c.request.url.params["offset"] for c in feed.calls] == ["0", "500"]
    with pytest.raises(NotFoundError):
        await source.list_chapters("not-an-id")


@respx.mock
async def test_a_series_is_found_by_the_identifier_its_metadata_carries_or_by_its_titles():
    respx.get(f"{API_URL}/manga/{MID}").respond(json={"result": "ok", "data": work()})
    search = respx.get(f"{API_URL}/manga").respond(json={"result": "ok", "data": [work()]})
    source = await make_plugin(MangaDexSource)

    page = await source.suggest(SourceQuery(title="Mushoku Tensei : Nouvelle vie", alt_titles=["Jobless"], external_ids={"mangadex": MID}))
    assert [e.remote_id for e in page.entries] == [MID] and "Mushoku Tensei : Nouvelle vie" in page.entries[0].alt_titles
    assert page.entries[0].authors == ["Rifujin na Magonote"] and not search.called

    page = await source.suggest(SourceQuery(title="Mushoku Tensei", search_titles=["Mushoku Tensei", "Jobless Reincarnation"]))
    assert [e.remote_id for e in page.entries] == [MID] and "Mushoku Tensei : Nouvelle vie, nouvelle chance" in page.entries[0].alt_titles
    assert search.call_count == 2 and await source.resolve_url(f"https://mangadex.org/title/{MID}/mushoku") == MID


@respx.mock
async def test_the_pages_come_from_the_home_server_in_order(tmp_path):
    server = respx.get(f"{API_URL}/at-home/server/{MID}").respond(json={"result": "ok", "baseUrl": HOME, "chapter": {"hash": "h", "data": ["1-a.png", "2-b.png"], "dataSaver": ["1-a.jpg"]}})
    red, blue = image_bytes(color="red"), image_bytes(color="blue")
    respx.get(f"{HOME}/data/h/1-a.png").respond(content=red)
    respx.get(f"{HOME}/data/h/2-b.png").respond(content=blue)
    source = await make_plugin(MangaDexSource)
    source.ctx.http.impersonate = None  # MangaDex@Home belongs to the API: no impersonation
    result = await source.download(MID, (await _one(source)), tmp_path, no_progress)
    assert result.format == FileFormat.IMAGES and result.pages == 2
    assert [p.read_bytes() for p in sorted(result.path.iterdir())] == [red, blue]
    assert server.calls[0].request.url.params["forcePort443"] == "true"

    respx.get(f"{HOME}/data-saver/h/1-a.jpg").respond(content=red)
    saver = await make_plugin(MangaDexSource, data_saver=True)
    assert (await saver.download(MID, await _one(saver), tmp_path / "saver", no_progress)).pages == 1

    respx.get(f"{API_URL}/at-home/server/{MID}").respond(json={"result": "ok", "baseUrl": "https://evil.example/x", "chapter": {"hash": "h", "data": ["1.png"]}})
    with pytest.raises(UnsupportedOperation):
        await source.download(MID, await _one(source), tmp_path / "evil", no_progress)


async def _one(source):
    respx.get(f"{API_URL}/manga/{MID}/feed").respond(json={"result": "ok", "total": 1, "data": [chapter(MID, "1")]})
    return (await source.list_chapters(MID))[0]
