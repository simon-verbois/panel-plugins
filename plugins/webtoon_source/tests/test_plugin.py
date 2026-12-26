"""WEBTOON: parsers, catalogue and reader, against captured pages."""

from __future__ import annotations

import json
from io import BytesIO
from pathlib import Path

import httpx
import pytest
import respx
from helpers import make_plugin
from panel.sdk import BookKind, FileFormat, PublicationStatus, UnsupportedOperation
from panel_webtoon import WebtoonSource, parse_cards
from panel_webtoon import parse_series as parse_webtoon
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


def test_webtoon_parsers():
    cards = parse_cards(fixture("wt_search.html"))
    assert cards and cards[0].remote_id.startswith("fr/") and "title_no=" in cards[0].remote_id
    assert cards[0].title and cards[0].authors
    work = parse_webtoon(fixture("wt_list.html"), "en/fantasy/tower-of-god/list?title_no=95")
    assert work.title == "Tower of God" and work.authors == ["SIU"] and work.genres == ["Fantasy"]
    assert work.status == PublicationStatus.ONGOING and work.summary


@pytest.mark.parametrize(
    ("label", "status"),
    [
        ("TERMINÉ", PublicationStatus.ENDED),
        ("ABGESCHLOSSEN", PublicationStatus.ENDED),
        ("FINALIZADAS", PublicationStatus.ENDED),
        ('<span class="txt_ico_completed"></span>Baca Tiap Hari', PublicationStatus.ENDED),
        ("HIATUS", PublicationStatus.HIATUS),
        ("TOUS LES LUNDIS", PublicationStatus.ONGOING),
    ],
)
def test_series_status(label, status):
    page = f'<h1 class="subj">Title</h1><p class="day_info">{label}</p>'
    assert parse_webtoon(page, "fr/fantasy/title/list?title_no=1").status == status


@respx.mock
async def test_webtoon_plugin():
    plugin = await make_plugin(WebtoonSource, language="fr")
    respx.get("https://www.webtoons.com/fr/search").mock(return_value=httpx.Response(200, text=fixture("wt_search.html")))
    respx.get(url__startswith="https://m.webtoons.com/api/v1/webtoon/95/episodes").mock(
        return_value=httpx.Response(200, text=fixture("wt_episodes.json"))
    )
    page = await plugin.search("tower")
    assert all("/canvas/" not in e.remote_id for e in page.entries)
    chapters = await plugin.list_chapters("en/fantasy/tower-of-god/list?title_no=95")
    assert chapters[0].kind == BookKind.EPISODE and chapters[0].number == "1" and chapters[0].downloadable
    assert chapters[0].published_at is not None and chapters[0].url.startswith("https://www.webtoons.com/")
    assert await plugin.resolve_url("https://www.webtoons.com/fr/fantasy/tower-of-god/list?title_no=1832&page=2") == "fr/fantasy/tower-of-god/list?title_no=1832"


@respx.mock
async def test_webtoon_download_checks_catalogue_and_keeps_viewer_order(tmp_path):
    plugin = await make_plugin(WebtoonSource)
    work_id = "en/fantasy/tower-of-god/list?title_no=95"
    catalogue = json.loads(fixture("wt_episodes.json"))
    catalogue["result"]["episodeList"][1]["isLocked"] = True
    respx.get(url__startswith="https://m.webtoons.com/api/v1/webtoon/95/episodes").respond(json=catalogue)
    first, locked, *_ = await plugin.list_chapters(work_id)
    viewer = respx.get(first.url).respond(text=(
        '<img data-url="https://cdn.pstatic.net/two.png" class="_images">'
        '<img class="_images" data-url="https://cdn.pstatic.net/one.png">'
    ))
    red, blue = image_bytes("red"), image_bytes("blue")
    image = respx.get("https://cdn.pstatic.net/two.png").respond(content=red)
    respx.get("https://cdn.pstatic.net/one.png").respond(content=blue)

    with pytest.raises(UnsupportedOperation):
        await plugin.download(work_id, locked.model_copy(update={"downloadable": True}), tmp_path, no_progress)
    result = await plugin.download(work_id, first, tmp_path, no_progress)

    assert result.format == FileFormat.IMAGES and result.pages == 2
    assert [page.read_bytes() for page in sorted(result.path.iterdir())] == [red, blue]
    assert viewer.call_count == 1
    assert image.calls[0].request.headers["referer"] == "https://www.webtoons.com/"
