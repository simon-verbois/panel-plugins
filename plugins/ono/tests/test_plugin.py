"""ONO: parsers and anonymous reading, against captured pages."""

from __future__ import annotations

import json
from io import BytesIO

import httpx
import pytest
import respx
from helpers import make_plugin
from panel.sdk import UnsupportedOperation
from panel.sdk.web import ChallengeError
from panel_ono import OnoSource, parse_listing, parse_series
from PIL import Image


def image_bytes(color: str) -> bytes:
    output = BytesIO()
    Image.new("RGB", (4, 8), color).save(output, "PNG")
    return output.getvalue()


async def no_progress(done: int, total: int | None) -> None:
    pass


def _flight(payload: str) -> str:
    return f"<html><script>self.__next_f.push([1,{json.dumps(payload)}])</script></html>"


ONO_SERIES = {
    "series": {
        "title": "Les fourmis",
        "contentType": "WEBTOON",
        "publicationStatus": "ONGOING",
        "summary": "Jonathan hérite de la maison de son oncle.",
        "cover": "https://catalog.ono.live/cover.jpg",
        "language": {"label": "FR"},
        "contributors": [{"name": "Kim YongHoi"}, {"name": "Bernard Werber"}],
        "genres": [{"label": "Thriller"}],
        "seriesElements": [{"id": "e1", "num": "1", "title": "Episode 1", "price": "0"}, {"id": "e2", "num": "2", "title": "Episode 2", "price": "50"}],
        "upcomingSeriesElements": [{"id": "e3", "num": "3", "title": "Episode 3", "releaseDate": "Tue Dec 01 2026 23:00:00 GMT+0000 (Coordinated Universal Time)"}],
    }
}


def test_ono_parsers():
    page = _flight('5:["$","$L64",null,' + json.dumps(ONO_SERIES) + "]")
    work = parse_series(page, "webtoon/les-fourmis")
    assert work.title == "Les fourmis" and work.authors == ["Kim YongHoi", "Bernard Werber"]
    assert [c.number for c in work.chapters] == ["1", "2", "3"]
    upcoming = work.chapters[-1]
    assert upcoming.published_at.isoformat() == "2026-12-01T23:00:00+00:00" and upcoming.quality["upcoming"]
    listing = _flight(
        '{"href":"/webtoon/sacrifiee","children":["$","div",null,{"style":{"backgroundImage":"url(https://catalog.ono.live/a.jpg)"},"aria-label":"Sacrifiée - ONO Webtoon"}]}'
        ' [{"slug":"les-fourmis","title":"Les fourmis","contentType":"WEBTOON","genre":"Science Fiction","imageUrl":"https://catalog.ono.live/b.jpg"}]'
    )
    entries = {e.remote_id: e for e in parse_listing(listing)}
    assert entries["webtoon/sacrifiee"].title == "Sacrifiée" and entries["webtoon/les-fourmis"].genres == ["Science Fiction"]


@respx.mock
async def test_ono_requires_solver_and_uses_it():
    plugin = await make_plugin(OnoSource, use_flaresolverr=False)
    respx.get("https://www.ono.live/webtoon/les-fourmis").mock(return_value=httpx.Response(202, text=""))
    with pytest.raises(ChallengeError):
        await plugin.get_work("webtoon/les-fourmis")
    plugin = await make_plugin(OnoSource, flaresolverr_url="http://solver")
    respx.post("http://solver/v1").mock(
        return_value=httpx.Response(200, json={"status": "ok", "solution": {"response": _flight(json.dumps(ONO_SERIES)), "cookies": [], "userAgent": "UA"}})
    )
    assert (await plugin.get_work("webtoon/les-fourmis")).title == "Les fourmis"


@pytest.mark.parametrize("granted", [True, False])
@respx.mock
async def test_ono_download_uses_only_anonymous_session(granted, tmp_path):
    plugin = await make_plugin(OnoSource)
    work_id = "webtoon/les-fourmis"
    public, paid, upcoming = parse_series(_flight(json.dumps(ONO_SERIES)), work_id).chapters
    assert public.downloadable and not paid.downloadable and not upcoming.downloadable
    endpoint = "https://ws.ono.live/graphql"
    payload = {"__typename": "SessionStarted", "publicationMetadata": {"pages": ["https://catalog.ono.live/page.png"]}}
    if not granted:
        payload = {"__typename": "UserHasNotAccess"}
    session = respx.post(endpoint).respond(json={"data": {"startReadingSessionBySlugAndNum": payload}})
    if granted:
        respx.get("https://catalog.ono.live/page.png").respond(content=image_bytes("red"))
        result = await plugin.download(work_id, public, tmp_path, no_progress)
        assert result.pages == 1
    else:
        with pytest.raises(UnsupportedOperation):
            await plugin.download(work_id, public, tmp_path, no_progress)
        assert not (tmp_path / "pages").exists()
    with pytest.raises(UnsupportedOperation):
        await plugin.download(work_id, paid, tmp_path, no_progress)
    assert session.call_count == 1
    request = session.calls[0].request
    assert "authorization" not in request.headers and not request.headers.get("cookie")
    assert json.loads(request.content)["variables"] == {"slug": "les-fourmis", "num": "1"}
