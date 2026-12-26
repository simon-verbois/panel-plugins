"""Contract checks for the catalogue and series markup."""

import httpx
import pytest
import respx
from helpers import make_plugin
from panel.sdk import (
    BookKind,
    BrowseKind,
    FileFormat,
    MediaType,
    NotFoundError,
    PluginError,
    PublicationStatus,
    UnsupportedOperation,
)
from panel_sushiscan import CATALOGUE, SITE, SushiScanSource

CATALOGUE_HTML = """
<div class="listupd">
  <article class="bs"><div class="bsx">
    <a href="/catalogue/sample-series/" title="Les Aventures d&rsquo;Émile">
      <img src="/placeholder.svg" data-src="/covers/emile.webp">
      <span class="type Manhwa">Manhwa</span>
    </a>
  </div></article>
  <article class="bs"><div class="bsx"><a href="/catalogue/sample-series/" title="Duplicate"></a></div></article>
  <article class="bs"><div class="bsx"><a href="https://elsewhere.test/catalogue/other/" title="External"></a></div></article>
</div>
<div class="hpage"><a class="r" href="?page=3">Suivant</a></div>
"""

WORK_HTML = """
<h1 class="entry-title">Les Aventures d&rsquo;Émile</h1>
<table class="infotable">
  <tr><td>Type</td><td>Manhwa</td></tr>
  <tr><td>Auteur</td><td>Auteur fictif</td></tr>
  <tr><td>Statut</td><td>En Cours</td></tr>
</table>
<div class="thumb"><img src="/covers/emile.webp"></div>
<div class="desc"><p>Une aventure.</p></div>
<div class="mgen"><a>Aventure</a><a>Aventure</a></div>
<div id="chapterlist"><ul>
  <li data-num="12.5"><a href="/sample-series-chapitre-12-5/"><span class="chapternum">Chapitre 12,5</span>
    <span class="chapterdate">1er février 2026</span></a></li>
  <li><a href="/sample-series-volume-2/"><span class="chapternum">Volume 02</span><time datetime="2026-02-01"></time></a></li>
  <li><a href="/sample-series-one-shot/"><span class="chapternum">One-Shot</span></a></li>
  <li><a href="https://elsewhere.test/chapter/"><span class="chapternum">Chapitre 1</span></a></li>
</ul></div>
"""


@respx.mock
async def test_sushiscan_catalogue_search_and_work():
    plugin = await make_plugin(SushiScanSource)
    respx.get(f"{SITE}/page/2/", params={"s": "Émile"}).respond(text=CATALOGUE_HTML)
    respx.get(CATALOGUE, params={"page": "2", "order": "popular"}).respond(text=CATALOGUE_HTML)
    respx.get(CATALOGUE + "sample-series/").respond(text=WORK_HTML)

    page = await plugin.search(" Émile ", page=2)
    assert page.has_next and page.page == 2
    (entry,) = page.entries
    assert (entry.remote_id, entry.media_type, entry.cover_url) == (
        "sample-series",
        MediaType.MANHWA,
        f"{SITE}/covers/emile.webp",
    )
    assert await plugin.browse(BrowseKind.POPULAR, page=2) == page
    assert await plugin.resolve_url(entry.url + "?from=catalogue") == entry.remote_id
    assert await plugin.resolve_url("https://sushiscan.net.evil.test/catalogue/sample-series/") is None
    with pytest.raises(NotFoundError):
        await plugin.get_work("../unsafe")

    work = await plugin.get_work(entry.remote_id)
    assert work.title == "Les Aventures d’Émile"
    assert work.status == PublicationStatus.ONGOING
    assert work.authors == ["Auteur fictif"]
    assert work.genres == ["Aventure"] and work.summary == "Une aventure."
    assert [(r.kind, r.number, r.volume) for r in work.chapters] == [
        (BookKind.CHAPTER, "12.5", None),
        (BookKind.VOLUME, "2", "2"),
        (BookKind.ONESHOT, None, None),
    ]
    assert work.chapters[0].published_at.date().isoformat() == "2026-02-01"
    assert all(chapter.downloadable and chapter.format == FileFormat.IMAGES for chapter in work.chapters)
    assert plugin.supports_download


@respx.mock
async def test_sushiscan_denial_is_not_an_empty_search():
    plugin = await make_plugin(SushiScanSource)
    respx.get(CATALOGUE).mock(return_value=httpx.Response(403, text="<h1>Access denied</h1>"))
    with pytest.raises(PluginError, match="HTTP 403"):
        await plugin.browse()


@respx.mock
async def test_sushiscan_refuses_image_redirect_outside_provider(tmp_path):
    plugin = await make_plugin(SushiScanSource)
    respx.get(CATALOGUE + "sample-series/").respond(text=WORK_HTML)
    read_url = SITE + "/sample-series-chapitre-12-5/"
    cdn_url = "https://c3.sushiscan.net/page.jpg"
    respx.get(read_url).respond(302, headers={"Location": "./read/"})
    respx.get(read_url + "read/").respond(text=f'''
        <script>ts_reader.run({{"protected":false,"sources":[{{"images":["{cdn_url}"]}}]}});</script>
    ''')
    respx.get(cdn_url).respond(302, headers={"Location": "https://other.example/page.jpg"})
    chapter = (await plugin.list_chapters("sample-series"))[0]

    async def progress(done: int, total: int | None):
        pass

    with pytest.raises(UnsupportedOperation, match="outside its allowed hosts"):
        await plugin.download("sample-series", chapter, tmp_path, progress)


def test_sushiscan_covers_use_the_image_proxy():
    # The site's uploads answer 403 without a sushiscan.net Referer, so the browser cannot load them directly.
    assert SushiScanSource.image_referer == f"{SITE}/"
    assert "sushiscan.net" in SushiScanSource.image_hosts
