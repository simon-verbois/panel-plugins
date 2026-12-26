"""OPDS 1 and 2 catalogues."""

import json

import httpx
import pytest
import respx
from fake_context import make_plugin
from panel.sdk import BookKind, FileFormat
from panel_opds import OpdsSource


class Progress:
    def __init__(self):
        self.calls = []

    async def __call__(self, done, total):
        self.calls.append((done, total))


ROOT = "https://opds.test/opds/v1.2/catalog"


ROOT_FEED = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <id>root</id><title>Komga</title>
  <link rel="search" type="application/opensearchdescription+xml" href="/opds/v1.2/search"/>
  <link rel="http://opds-spec.org/sort/new" type="application/atom+xml;profile=opds-catalog;kind=acquisition" href="/opds/v1.2/latest"/>
  <entry>
    <id>series-1</id><title>Frieren</title>
    <link rel="subsection" type="application/atom+xml;profile=opds-catalog;kind=acquisition" href="/opds/v1.2/series/1"/>
  </entry>
</feed>"""


OSD = b"""<?xml version="1.0" encoding="UTF-8"?>
<OpenSearchDescription xmlns="http://a9.com/-/spec/opensearch/1.1/">
  <Url type="application/atom+xml;profile=opds-catalog" template="https://opds.test/opds/v1.2/series?search={searchTerms}&amp;page={startPage?}"/>
</OpenSearchDescription>"""


SERIES_FEED = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:dc="http://purl.org/dc/terms/">
  <id>series-1</id><title>Frieren</title>
  <link rel="next" type="application/atom+xml" href="/opds/v1.2/series/1?page=1"/>
  <entry>
    <id>book-1</id><title>Frieren Vol. 1</title><updated>2024-01-01T00:00:00Z</updated>
    <author><name>Kanehito Yamada</name></author>
    <dc:language>en</dc:language>
    <link rel="http://opds-spec.org/image" type="image/jpeg" href="/books/1/cover"/>
    <link rel="http://opds-spec.org/acquisition" type="application/pdf" href="/books/1/file.pdf"/>
    <link rel="http://opds-spec.org/acquisition" type="application/vnd.comicbook+zip" href="/books/1/file"/>
  </entry>
</feed>"""


SERIES_FEED_2 = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <id>series-1</id><title>Frieren</title>
  <entry>
    <id>book-2</id><title>Frieren Vol. 2</title>
    <link rel="http://opds-spec.org/acquisition/buy" type="application/epub+zip" href="https://shop.test/buy/2"/>
  </entry>
</feed>"""


@pytest.fixture
def opds(tmp_path):
    return make_plugin(OpdsSource, tmp_path, url=ROOT, username="u", password="p")


@respx.mock
async def test_opds1_search_and_chapters(opds):
    root = respx.get(ROOT).mock(
        return_value=httpx.Response(200, content=ROOT_FEED, headers={"Content-Type": "application/atom+xml"})
    )
    respx.get("https://opds.test/opds/v1.2/search").mock(return_value=httpx.Response(200, content=OSD))
    search = respx.get("https://opds.test/opds/v1.2/series").mock(
        return_value=httpx.Response(200, content=ROOT_FEED)
    )
    page = await opds.search("fri ren")
    assert search.calls[0].request.url.params["search"] == "fri ren"
    assert page.entries[0].remote_id == "feed:https://opds.test/opds/v1.2/series/1"
    assert root.calls[0].request.headers["Authorization"].startswith("Basic ")

    respx.get("https://opds.test/opds/v1.2/series/1", params={"page": "1"}).mock(
        return_value=httpx.Response(200, content=SERIES_FEED_2)
    )
    respx.get("https://opds.test/opds/v1.2/series/1").mock(
        return_value=httpx.Response(200, content=SERIES_FEED)
    )
    work = await opds.get_work(page.entries[0].remote_id)
    assert work.title == "Frieren" and work.authors == ["Kanehito Yamada"]
    assert work.cover_url == "https://opds.test/books/1/cover"
    first, second = work.chapters
    assert first.remote_id == "https://opds.test/books/1/file"  # CBZ preferred over PDF
    assert first.format == FileFormat.CBZ and first.volume == "1" and first.kind == BookKind.VOLUME
    assert first.language == "en" and first.downloadable
    assert second.format == FileFormat.EPUB and not second.downloadable  # buy link

    latest = respx.get("https://opds.test/opds/v1.2/latest").mock(
        return_value=httpx.Response(200, content=SERIES_FEED_2)
    )
    browse = await opds.browse()
    assert latest.called and browse.entries[0].remote_id.startswith(
        "entry:https://opds.test/opds/v1.2/latest::"
    )
    chapters = await opds.list_chapters(browse.entries[0].remote_id)
    assert chapters[0].remote_id == "https://shop.test/buy/2"


@respx.mock
async def test_opds_download_streams_with_progress(opds, tmp_path):
    payload = b"PK\x03\x04" + b"0" * 5000
    respx.get("https://opds.test/books/1/file").mock(
        return_value=httpx.Response(
            200,
            content=payload,
            headers={
                "Content-Type": "application/vnd.comicbook+zip",
                "Content-Disposition": 'attachment; filename="Frieren v01.cbz"',
            },
        )
    )
    respx.get(ROOT).mock(return_value=httpx.Response(200, content=ROOT_FEED))
    respx.get("https://opds.test/opds/v1.2/series/1").mock(
        return_value=httpx.Response(200, content=SERIES_FEED)
    )
    chapter = (await opds.list_chapters("feed:https://opds.test/opds/v1.2/series/1"))[0]
    progress = Progress()
    result = await opds.download("feed:x", chapter, tmp_path / "dl", progress)
    assert result.path.name == "Frieren v01.cbz" and result.format == FileFormat.CBZ
    assert result.path.read_bytes() == payload
    assert progress.calls[-1] == (len(payload), len(payload))
    assert not list((tmp_path / "dl").glob("*.part"))


async def test_opds_credentials_only_for_same_origin(opds):
    assert opds._auth("https://opds.test/books/1") == ("u", "p")
    assert opds._auth("https://cdn.other.test/books/1") is None


OPDS2 = {
    "metadata": {"title": "Library"},
    "links": [
        {"rel": "search", "href": "/search{?query}", "type": "application/opds+json", "templated": True}
    ],
    "navigation": [{"href": "/series/9", "title": "Saga", "type": "application/opds+json"}],
    "publications": [
        {
            "metadata": {
                "identifier": "urn:isbn:9781",
                "title": "Saga #3",
                "author": [{"name": "Brian K. Vaughan"}],
                "belongsTo": {"series": {"name": "Saga", "position": 3}},
                "language": "en",
            },
            "links": [
                {"rel": "self", "href": "/pub/3", "type": "application/opds-publication+json"},
                {
                    "rel": "http://opds-spec.org/acquisition/open-access",
                    "href": "/pub/3.epub",
                    "type": "application/epub+zip",
                },
            ],
            "images": [{"href": "/pub/3.jpg", "type": "image/jpeg"}],
        }
    ],
}


@respx.mock
async def test_opds2(tmp_path):
    plugin = make_plugin(OpdsSource, tmp_path, url="https://o2.test/catalog")
    respx.get("https://o2.test/catalog").mock(
        return_value=httpx.Response(200, json=OPDS2, headers={"Content-Type": "application/opds+json"})
    )
    search = respx.get("https://o2.test/search").mock(
        return_value=httpx.Response(200, content=json.dumps(OPDS2).encode())
    )
    page = await plugin.search("saga")
    assert search.calls[0].request.url.params["query"] == "saga"
    assert [e.remote_id for e in page.entries] == [
        "feed:https://o2.test/series/9",
        "entry:https://o2.test/pub/3",
    ]
    pub = page.entries[1]
    assert pub.cover_url == "https://o2.test/pub/3.jpg" and pub.authors == ["Brian K. Vaughan"]

    respx.get("https://o2.test/pub/3").mock(return_value=httpx.Response(200, json=OPDS2["publications"][0]))
    chapters = await plugin.list_chapters("entry:https://o2.test/pub/3")
    assert chapters[0].number == "3" and chapters[0].format == FileFormat.EPUB and chapters[0].downloadable
