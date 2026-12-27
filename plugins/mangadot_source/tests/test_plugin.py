"""Public MangaDot catalogue and reader responses with synthetic content."""

import pytest
import respx
from flows import image_bytes
from helpers import make_plugin
from panel.sdk import BookKind, BrowseKind, FileFormat, RemoteChapter, UnsupportedOperation
from panel_mangadot import SITE, MangaDotSource

DETAIL = [
    {"_1": 2}, "pages/MangaDetailPage", {"_3": 4}, "data", {"_5": 6}, "mangaData", {"_7": 8}, "manga",
    {"_9": 10, "_11": 12, "_13": 14}, "id", 42, "title", "Test Comic", "title_romanized", "Alternate Title",
]


@respx.mock
async def test_search_pagination_and_work(tmp_path):
    source = await make_plugin(MangaDotSource, tmp_path)
    respx.get(f"{SITE}/api/search", params={"search": "Comic", "limit": 28, "adult": "0", "cursor": "next"}).respond(json={
        "manga_list": [{"id": 42, "title": "Test Comic"}], "pagination": {},
    })
    respx.get(f"{SITE}/api/search", params={"search": "Comic", "limit": 28, "adult": "0"}).respond(json={
        "manga_list": [{"id": 41, "title": "Another Comic"}], "pagination": {"next_cursor": "next"},
    })
    respx.get(f"{SITE}/manga/42.data", params={"_routes": "pages/MangaDetailPage"}).respond(json=DETAIL)
    respx.get(f"{SITE}/api/manga/42/chapters/list").respond(json=[
        {"id": 7, "chapter_number": 2.5, "volume_number": 1, "language": "fr", "source": "user", "page_count": 2},
        {"id": 8, "chapter_number": 3, "page_count": 0},
    ])
    respx.get(f"{SITE}/api/manga/42/volumes").respond(json=[
        {"id": 7, "volume_number": 1, "language": "en", "page_count": 20},
    ])

    assert (await source.search("Comic")).has_next
    results = await source.search("Comic", page=2)
    assert [item.remote_id for item in results.entries] == ["42"]
    assert not results.has_next
    assert await source.resolve_url(f"{SITE}/manga/42") == "42"
    work = await source.get_work("42")
    assert work.title == "Test Comic" and work.alt_titles == ["Alternate Title"]
    assert [(item.remote_id, item.kind, item.number, item.volume, item.language, item.downloadable) for item in work.chapters] == [
        ("upload:7", BookKind.CHAPTER, "2.5", "1", "fr", True),
        ("chapter:8", BookKind.CHAPTER, "3", None, None, False),
        ("volume:7", BookKind.VOLUME, "1", "1", "en", True),
    ]


@pytest.mark.parametrize(
    ("kind", "endpoint", "query"),
    [("chapter", "chapters", ""), ("upload", "uploads", "?source=user"), ("volume", "uploads", "?source=user&mode=volume")],
)
@respx.mock
async def test_downloads_reader_pages_in_order(tmp_path, kind, endpoint, query):
    source = await make_plugin(MangaDotSource, tmp_path)
    referer = f"{SITE}/chapter/7{query}"
    listing = respx.get(f"{SITE}/api/{endpoint}/7/images", headers={"Referer": referer}).respond(json={
        "manga": {"id": 42}, "chapter": {"id": 7},
        "images": [{"url": "/chapters/7/z.jpg"}, {"url": "/chapters/7/a.jpg"}],
    })
    first_image = image_bytes(color="red")
    second_image = image_bytes(color="blue")
    respx.get(f"{SITE}/chapters/7/z.jpg", headers={"Referer": referer}).respond(content=first_image)
    respx.get(f"{SITE}/chapters/7/a.jpg", headers={"Referer": referer}).respond(content=second_image)
    progress = []

    async def report(done, total):
        progress.append((done, total))

    result = await source.download("42", RemoteChapter(remote_id=f"{kind}:7"), tmp_path, report)
    assert listing.called and result.format == FileFormat.IMAGES and result.pages == 2
    assert (result.path / "00001.jpg").read_bytes() == first_image
    assert (result.path / "00002.jpg").read_bytes() == second_image
    assert progress[-1] == (len(first_image) + len(second_image),) * 2


@pytest.mark.parametrize(("work_id", "page_url"), [(43, "/chapters/7/1.jpg"), (42, "https://example.com/page.jpg")])
@respx.mock
async def test_refuses_a_mismatched_release_or_foreign_page(tmp_path, work_id, page_url):
    source = await make_plugin(MangaDotSource, tmp_path)
    respx.get(f"{SITE}/api/uploads/7/images").respond(json={
        "manga": {"id": work_id}, "chapter": {"id": 7}, "images": [{"url": page_url}],
    })

    with pytest.raises(UnsupportedOperation):
        await source.download("42", RemoteChapter(remote_id="volume:7"), tmp_path, None)
    assert not (tmp_path / "pages").exists()


@respx.mock
async def test_browse_and_default_series(tmp_path):
    source = await make_plugin(MangaDotSource, tmp_path)
    table = [
        {"_1": 2}, "pages/ViewAllPage", {"_3": 4}, "data", {"_3": 5}, {"_6": 7, "_8": 9},
        "manga_list", [10], "pagination", {"_11": 12}, {"_13": 14, "_15": 16},
        "total_pages", 3, "id", 123, "title", "Witch Hat Atelier",
    ]
    respx.get(
        f"{SITE}/view-all/recently-added.data", params={"page": 2, "adult": "0", "_routes": "pages/ViewAllPage"},
    ).respond(json=table)

    page = await source.browse(BrowseKind.NEW, page=2)

    assert page.has_next and page.page == 2
    assert [item.remote_id for item in page.entries] == [source.fixture.remote_id]
