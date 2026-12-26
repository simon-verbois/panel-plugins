"""Release names, volume listing and the qBittorrent hand-over."""

import asyncio
import hashlib
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
import respx
from helpers import make_plugin
from panel.sdk import (
    AuthenticationError,
    BookKind,
    ConfigurationError,
    FileFormat,
    PluginError,
    RemoteChapter,
    SourceQuery,
    TemporaryError,
)
from panel_prowlarr import ProwlarrSource, plugin
from panel_prowlarr.releases import file_chapters, file_volumes, parse_release, releases_of
from panel_prowlarr.torrent import magnet_hash, torrent_files, torrent_hash

PROWLARR = "http://prowlarr.test"
QBIT = "http://qbit.test/api/v2/"
CONFIG = {"url": PROWLARR, "api_key": "secret", "client_url": "http://qbit.test/", "client_password": "pw"}


def item(title: str, *, seeders: int = 10, **extra):
    return {"title": title, "protocol": "torrent", "guid": title, "seeders": seeders, "indexer": "Tracker", "indexerId": 1,
            "downloadUrl": f"{PROWLARR}/1/download?link={abs(hash(title))}", **extra}


@pytest.mark.parametrize(("name", "expected"), [
    ("Yasuhisa.Hara.2006.Kingdom.T01-T69.FR.EPUB-Paprika+", ("Kingdom", 1, 69, "fr", "epub")),
    ("Kingdom.of.Knowledge.T04.FRENCH.CBZ.eBook-Di3an.cbz", ("Kingdom of Knowledge", 4, 4, "fr", "cbz")),
    ("Ken le Survivant - T01 à T27 - FR - CBZ", ("Ken le Survivant", 1, 27, "fr", "cbz")),
    ("One.Piece.Tome.[1 à 100].3.HS.Eichiro.Oda.FR.[CBZ]-TEAM", ("One Piece", 1, 100, "fr", "cbz")),
    ("One.Piece.[T01.T105].1997.2025.FR.[CBZ]-TEAM", ("One Piece", 1, 105, "fr", "cbz")),
    ("One Piece (01-100+3HS) (Oda) (2000) [Digital-1920] [CBZ]", ("One Piece", 1, 100, None, "cbz")),
    ("One Piece T106-114 Scan CBZ", ("One Piece", 106, 114, None, "cbz")),
    ("One Piece (T114) (ODA) (2026) - [CBR/FR] -NoFace", ("One Piece", 114, 114, "fr", "cbr")),
    ("One Piece - Édition Originale - Tome 98 : Les neuf rônins [CBZ][1600x2500]", ("One Piece", 98, 98, None, "cbz")),
    ("One Piece - Episode A - T01 & T02 [CBZ] Fr", ("One Piece - Episode A", 1, 2, "fr", "cbz")),
    ("One.Piece.T104.2023.FRENCH.HYBRiD.COMiC.CBZ.eBook-TONER", ("One Piece", 104, 104, "fr", "cbz")),
    ("Kingdom Vol 01-66 [CBZ] EN (Team Scans)", ("Kingdom", 1, 66, "en", "cbz")),
    ("One Piece [Team Chromatique] - Tome #105 - [V1].cbz", ("One Piece en couleurs", 105, 105, None, "cbz")),
    ("Spy x Family - Tome n°04 [Cbz Fr]", ("Spy x Family", 4, 4, "fr", "cbz")),
    ("Berserk.Kentaro.Miura.[1 à 41].FR.[CBZ]-TEAM", ("Berserk Kentaro Miura", 1, 41, "fr", "cbz")),
    ("Promised Neverland (The) (01-20 + HS) (Shirai) (2018) [CBZ]", ("The Promised Neverland", 1, 20, None, "cbz")),
    ("Bleach - Intégrale 74 Tomes [34 eBooks officiels FR]+[40 Scantrads] CBR", ("Bleach", 1, 74, "fr", "cbr")),
    ("Claymore - Intégrale 27 Tomes - T01 à T13 - CBR", ("Claymore", 1, 13, None, "cbr")),
    ("Les.Carnets.(Roman).Hyuga.T01.à.T05.Fr.EPUB", ("Les Carnets Hyuga (roman)", 1, 5, "fr", "epub")),
])
def test_release_names(name, expected):
    release = parse_release(item(name))
    assert (release.titles[0], release.first, release.last, release.language, release.format) == expected


@pytest.mark.parametrize("name", [
    "Ken.Le.Survivant.La.Tour.Maudite.FR.[CBZ]-NOTAG",
    "Kingdom.[INTEGRALE].FR.[EPUB]", "Kingdom.[INTEGRALE].Edition.Deluxe.FR.[CBZ]", "Kingdom Chapitre 800 FR", "Suzuki.Yuto.Sakamoto.Days.C0105.5.FRENCH.CBZ", "T01.cbz",
])
def test_names_without_a_usable_volume_are_ignored(name):
    assert parse_release(item(name)) is None


def of(title: str, *names: str) -> list[str]:
    return [r.name for r in releases_of([parse_release(item(n)) for n in names], title)]


def test_a_title_is_recognised_whatever_the_team_makes_of_it():
    slime = [f"Moi.Quand.Je.Me.Reincarne.En.Slime.T0{n}.Taiki.KAWAKAMI.FUSE.[CBZ]" for n in (1, 2)]
    odd = "Moi.Quand.Je.Me.Rincarne.En.Slime.Taiki.KAWAKAMI.T28.FR.[CBZ]"  # accent dropped, author before the volume
    prefixed = "Fuse, Taiki Kawakami : Moi, quand je me réincarne en Slime Vol.09"
    spin_off = "Moi, quand je me réincarne en Slime - Trinité T01 à 07 [CBZ] Fr"
    assert of("Moi, quand je me réincarne en Slime", *slime, odd, prefixed, spin_off) == [*slime, odd, prefixed]
    assert of("SPY×FAMILY", "Spy x Family T10 CBZ", "SpyXFamily T11 CBZ") == ["Spy x Family T10 CBZ", "SpyXFamily T11 CBZ"]


def test_other_works_and_editions_stay_out():
    kingdom = ["Kingdom.T01.Hara.Perfect.CBZ", "Kingdom.T02.Hara.Perfect.CBZ"]
    assert of("Kingdom", *kingdom, "Kingdom of Knowledge T01 CBZ", "Kingdom Perfect Edition T01 CBZ", "Kingdom - Intégrale - T01 CBZ") == kingdom


def test_another_name_of_the_work_may_come_with_its_title():
    names = ["Red.Eyes.Sword.Akame.Ga.Kill.[INTEGRALE].FR.[CBZ]-NRC", "Red Eyes Sword Akame ga Kill T01 FR CBZ"]
    releases = [parse_release(item(n)) for n in [*names, "Sword Akame ga Kill T02 FR CBZ"]]
    assert releases_of(releases, "Akame ga KILL!") == []
    assert [r.name for r in releases_of(releases, "Akame ga KILL!", aliases=["Akame ga Kiru!", "Red Eyes Sword"])] == names


def test_usenet_is_ignored_and_the_api_key_never_shown():
    assert parse_release(item("Kingdom T01", protocol="usenet")) is None
    assert "download" not in repr(parse_release(item("Kingdom T01")))


@pytest.mark.parametrize(("name", "expected"), [
    ("Kingdom 12.cbz", (12, 12)), ("Kingdom - T012 (2019) [Digital-1920].cbz", (12, 12)), ("Kingdom 2006.cbz", None),
    ("Kingdom T01-T03.cbz", (1, 3)), ("Kingdom03.cbz", (3, 3)), ("Kingdom Chapitre 12.cbz", None), ("Kingdom Chapitres 1 à 2.cbz", None),
])
def test_file_volumes(name, expected):
    assert file_volumes(name) == expected


def pack_of(*files: str) -> bytes:
    listed = b"".join(b"d6:lengthi3e4:pathl%d:%see" % (len(f.encode()), f.encode()) for f in files)
    return b"d4:infod5:filesl" + listed + b"e4:name6:Zetman12:piece lengthi16384e6:pieces0:ee"


@respx.mock
async def test_a_pack_without_numbers_is_read_to_fill_the_gaps(web):
    web(respx, [item("Zetman.[INTEGRALE].FR.[CBZ]-TEAM", downloadUrl=f"{PROWLARR}/pack"), item("Zetman T02 FR CBZ")], [])
    # Volume 3 is there twice (a spin-off): which file is the right one cannot be told.
    pack = respx.get(f"{PROWLARR}/pack").respond(content=pack_of("Zetman T01.cbz", "Zetman T02.cbz", "Zetman T03.cbz", "Zetman Gaiden T03.cbz", "a.nfo"))
    source = await make_plugin(ProwlarrSource, **CONFIG)
    assert [c.number for c in await source.list_chapters("Zetman")] == ["1", "2"]
    await source.list_chapters("Zetman")
    assert pack.call_count == 1  # the file list is remembered
    assert [e.title for e in (await source.search("Zetman")).entries] == ["Zetman"]


@respx.mock
async def test_a_pack_is_left_alone_when_nothing_is_missing(web):
    web(respx, [item("Zetman.[INTEGRALE].FR.[CBZ]-TEAM", downloadUrl=f"{PROWLARR}/pack"), item("Zetman T01-T02 FR CBZ")], [])
    pack = respx.get(f"{PROWLARR}/pack").respond(content=b"")
    source = await make_plugin(ProwlarrSource, **CONFIG)
    assert [c.number for c in await source.list_chapters("Zetman")] == ["1", "2"] and not pack.called


def bencoded(name: str) -> tuple[bytes, str]:
    info = b"d6:lengthi3e4:name%d:%s12:piece lengthi16384e6:pieces20:%se" % (len(name), name.encode(), b"x" * 20)
    return b"d8:announce3:foo4:info" + info + b"e", hashlib.sha1(info).hexdigest()


def test_torrent_and_magnet_hashes():
    data, expected = bencoded("a")
    assert torrent_hash(data) == expected
    assert magnet_hash(f"magnet:?xt=urn:btih:{expected.upper()}&dn=a") == expected
    for broken in (b"<html>login</html>", b"", data[:40], b"d4:info"):
        with pytest.raises(PluginError):
            torrent_hash(broken)
        with pytest.raises(PluginError):
            torrent_files(broken)
    assert torrent_files(data) == ["a"] and torrent_files(pack_of("é.cbz")) == ["Zetman/é.cbz"]
    with pytest.raises(PluginError):
        magnet_hash("magnet:?dn=a")


class FakeQbit:
    """Just enough of the Web API; a started torrent completes its selected files after a few polls."""

    def __init__(self, folder: Path, files: list[str], *, category: str = "panel", present: bool = False):
        self.folder, self.present, self.category, self.running = folder, present, category, False
        self.files = [{"index": i, "name": n, "size": 3, "progress": 0.0, "priority": 1} for i, n in enumerate(files)]
        self.actions: list[str] = []
        self.finish = True

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v2/")
        form = {k: v[0] for k, v in parse_qs(request.content.decode("latin-1")).items()} if request.method == "POST" else {}
        if path == "auth/login":
            return httpx.Response(200, text="Ok." if form["password"] == "pw" else "Fails.")
        if path == "app/version":
            return httpx.Response(200, text="v5.1.4")
        if path == "app/defaultSavePath":
            return httpx.Response(200, text=str(self.folder))
        if path == "torrents/categories":
            return httpx.Response(200, json={})
        if path == "torrents/info":
            row = {"state": "downloading" if self.running else "stoppedDL", "save_path": str(self.folder), "category": self.category}
            return httpx.Response(200, json=[row] if self.present else [])
        if path == "torrents/files":
            if self.running and self.finish:
                for f in self.files:
                    if f["priority"]:
                        f["progress"] = 1.0
                        (self.folder / f["name"]).parent.mkdir(parents=True, exist_ok=True)
                        (self.folder / f["name"]).write_bytes(b"cbz")
            return httpx.Response(200, json=self.files) if self.present else httpx.Response(404)
        self.actions.append(path.removeprefix("torrents/"))
        if path == "torrents/add":
            self.present = True
            return httpx.Response(200, text="Ok.")
        if path == "torrents/filePrio":
            for index in form["id"].split("|"):
                self.files[int(index)]["priority"] = int(form["priority"])
        if path == "torrents/start":
            self.running = True
        if path == "torrents/stop":
            self.running = False
        if path == "torrents/delete":
            self.present = False
        return httpx.Response(200)

    @property
    def selected(self) -> list[str]:
        return [f["name"] for f in self.files if f["priority"]]


@pytest.fixture
def web(tmp_path, monkeypatch):
    monkeypatch.setattr(plugin, "POLL_SECONDS", 0.01)
    folder = tmp_path / "complete"
    folder.mkdir()

    def mount(router, releases, files, **kwargs) -> FakeQbit:
        router.get(f"{PROWLARR}/api/v1/indexer").respond(json=[{"id": 1, "enable": True, "protocol": "torrent", "language": "fr-FR"}])
        router.get(f"{PROWLARR}/api/v1/search").respond(json=releases)
        router.get(f"{PROWLARR}/api/v1/indexerstatus").respond(json=[])
        router.get(url__startswith=f"{PROWLARR}/1/download").respond(content=bencoded("kingdom")[0])
        qbit = FakeQbit(folder, files, **kwargs)
        router.route(url__startswith=QBIT).mock(side_effect=qbit)
        return qbit

    return mount


async def no_progress(done, total):
    return None


async def download(source, tmp_path, number, title="Kingdom"):
    dest = tmp_path / f"dest-{number}"
    dest.mkdir(exist_ok=True)
    chapter = next(c for c in await source.list_chapters(title) if c.number == str(number))
    return await source.download(title, chapter, dest, no_progress)


@respx.mock
async def test_catalogue_lists_volumes_of_the_exact_title(web):
    web(respx, [
        item("Kingdom T01-T03 FR EPUB", seeders=50), item("Kingdom T03 FR CBZ", seeders=8), item("Kingdom T04 CBZ", seeders=0),
        item("Kingdom.of.Knowledge.T09.FR.CBZ"), item("Kingdom Chapitre 800 FR"),
    ], [])
    source = await make_plugin(ProwlarrSource, **CONFIG)

    page = await source.search("Kingdom")
    assert [e.title for e in page.entries] == ["Kingdom", "Kingdom of Knowledge"]
    work = await source.get_work("Kingdom")
    assert [(c.kind, c.number, c.language, c.format, c.downloadable) for c in work.chapters] == [
        (BookKind.VOLUME, "1", "fr", FileFormat.EPUB, True), (BookKind.VOLUME, "2", "fr", FileFormat.EPUB, True),
        (BookKind.VOLUME, "3", "fr", FileFormat.CBZ, True), (BookKind.VOLUME, "4", "fr", FileFormat.CBZ, False),
    ]
    suggested = await source.suggest(SourceQuery(title="Kingdom", alt_titles=["キングダム", "Royaume"]))
    assert [e.remote_id for e in suggested.entries] == ["Kingdom"]


@respx.mock
async def test_pack_only_downloads_the_wanted_volume_and_keeps_the_torrent(web, tmp_path):
    qbit = web(respx, [item("Kingdom T01-T03 FR CBZ")], ["Kingdom/Kingdom T01.cbz", "Kingdom/Kingdom T02.cbz", "Kingdom/Kingdom T03.cbz"])
    source = await make_plugin(ProwlarrSource, **CONFIG)

    result = await download(source, tmp_path, 2)

    assert result.format == FileFormat.CBZ and result.path.read_bytes() == b"cbz"
    assert qbit.selected == ["Kingdom/Kingdom T02.cbz"]
    assert (qbit.folder / "Kingdom/Kingdom T02.cbz").exists() and "delete" not in qbit.actions

    await download(source, tmp_path, 3)  # same torrent: nothing is added twice
    assert qbit.actions.count("add") == 1 and qbit.selected == ["Kingdom/Kingdom T02.cbz", "Kingdom/Kingdom T03.cbz"]


@respx.mock
async def test_release_without_the_volume_is_removed(web, tmp_path):
    qbit = web(respx, [item("Kingdom T01-T03 FR CBZ")], ["Kingdom T01.cbz", "Kingdom T03.cbz"])
    source = await make_plugin(ProwlarrSource, **CONFIG)
    with pytest.raises(TemporaryError, match="volume 2 not found"):
        await download(source, tmp_path, 2)
    assert not qbit.present


@respx.mock
async def test_cancelling_stops_the_torrent_but_not_someone_elses(web, tmp_path):
    for category, stopped in (("panel", True), ("sonarr", False)):
        qbit = web(respx, [item("Kingdom T01 FR CBZ")], ["Kingdom T01.cbz"], category=category, present=True)
        qbit.running, qbit.finish = True, False
        source = await make_plugin(ProwlarrSource, **CONFIG)
        task = asyncio.create_task(download(source, tmp_path, 1))
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert ("stop" in qbit.actions) is stopped
        respx.reset()


@respx.mock
async def test_configuration_problems_are_explained(web, tmp_path):
    qbit = web(respx, [], [])
    source = await make_plugin(ProwlarrSource, **CONFIG)
    assert (await source.test()).ok
    qbit.folder = tmp_path / "elsewhere"
    assert "mount" in (await source.test()).message

    refused = await make_plugin(ProwlarrSource, **CONFIG | {"client_password": "wrong"})
    with pytest.raises(AuthenticationError):
        await refused.test()
    with pytest.raises(ConfigurationError):
        await make_plugin(ProwlarrSource, **CONFIG | {"url": "prowlarr"})


def test_two_titles_in_one_name():
    names = ["Kimetsu no Yaiba T01 CBZ", "Kimetsu no Yaiba |Demon Slayer| Intégral T01 au T23 [CBZ]Fr", "Demon Slayer T02 CBZ"]
    spin_off = "Kimetsu no Yaiba |Demon Slayer| - Tomioka Giyuu Gaiden Intégral T01 au T02 [CBZ]"
    releases = [parse_release(item(n)) for n in [*names, spin_off]]
    assert [r.name for r in releases_of(releases, "Demon Slayer", "Kimetsu no Yaiba")] == names


@respx.mock
async def test_other_titles_of_a_work_are_searched_too(web):
    web(respx, [], [])
    found = {
        "L'Attaque des Titans": [item("L'Attaque des Titans T01 FR CBZ")],
        "Shingeki no Kyojin": [item("Shingeki no Kyojin T02 [CBZ]"), item("Shingeki no Kyojin - Lost Girls T03 [CBZ]")],
        "Attack on Titan": [item("Attack on Titan (v01-v25) (2012-2018) (Digital) (danke-Empire)"), item("Attack on Titan T04 ENGLISH CBZ")],
    }

    def answer(request):
        if (query := request.url.params["query"]) == "Broken":
            return httpx.Response(500)
        return httpx.Response(200, json=found[query])

    search = respx.get(f"{PROWLARR}/api/v1/search").mock(side_effect=answer)
    source = await make_plugin(ProwlarrSource, **CONFIG)
    title = "L'Attaque des Titans"
    assert [c.number for c in await source.list_chapters(title)] == ["1"]
    source.set_titles(title, [title, "Shingeki no Kyojin", "Attack on Titan"])
    # The English volumes stay out: nothing else of this work is in English on these French indexers.
    assert [(c.number, c.language) for c in await source.list_chapters(title)] == [("1", "fr"), ("2", "fr")]
    calls = search.call_count
    await source.list_chapters(title)
    assert search.call_count == calls == 3
    source.set_titles(title, [title, "Broken"])
    assert [c.number for c in await source.list_chapters(title)] == ["1"]

    page = await source.suggest(SourceQuery(title=title, search_titles=[title, "Shingeki no Kyojin"], alt_titles=["Other"]))
    assert [e.remote_id for e in page.entries] == [title] and "2 releases" in page.entries[0].summary


@respx.mock
async def test_the_french_title_hidden_among_the_other_titles_is_found(web):
    release = item("Sexy Cosplay Doll (01-09+) (Fukuda) (2019) [Digital-2540] (TONER-PapriKa+) [CBZ]")
    web(respx, [], [])
    asked: list[str] = []

    def search(request):
        asked.append(request.url.params["query"])
        return httpx.Response(200, json=[release] if request.url.params["query"] == "Sexy Cosplay Doll" else [])

    respx.get(f"{PROWLARR}/api/v1/search").mock(side_effect=search)
    source = await make_plugin(ProwlarrSource, **CONFIG)
    alts = ["More Than a Doll", "Projekt: Cosplay", "Kisekoi", "Oyuncak Bebek Sevgilim", "Sono Kisekae Ningyou wa Koi wo suru", "Kisekoi 2", "Sexy Cosplay Doll", "その着せ替え人形は恋をする"]
    page = await source.suggest(SourceQuery(title="My Dress-up Darling", search_titles=["My Dress-up Darling", "Sono Bisque Doll wa Koi wo Suru"], alt_titles=alts))
    assert [e.remote_id for e in page.entries] == ["Sexy Cosplay Doll"] and "volumes 1–9" in page.entries[0].summary
    assert asked[:2] == ["My Dress-up Darling", "Sono Bisque Doll wa Koi wo Suru"] or set(asked[:2]) == {"My Dress-up Darling", "Sono Bisque Doll wa Koi wo Suru"}

    nothing = await source.suggest(SourceQuery(title="Unknown", alt_titles=["Other"]))
    assert nothing.entries == []


@respx.mock
async def test_slow_indexers_are_not_waited_for_but_their_answer_is_kept(web, monkeypatch):
    monkeypatch.setattr(plugin, "SUGGEST_SECONDS", 0.1)
    web(respx, [], [])

    async def search(request):
        await asyncio.sleep(0.4)
        return httpx.Response(200, json=[item("Sexy Cosplay Doll T01 CBZ")] if request.url.params["query"] == "Sexy Cosplay Doll" else [])

    respx.get(f"{PROWLARR}/api/v1/search").mock(side_effect=search)
    source = await make_plugin(ProwlarrSource, **CONFIG)
    query = SourceQuery(title="My Dress-up Darling", search_titles=["My Dress-up Darling", "Sono Bisque Doll"], alt_titles=["Sexy Cosplay Doll"])
    with pytest.raises(TemporaryError, match="ask again"):
        await source.suggest(query)
    await asyncio.sleep(1.5)  # they go on in the background
    monkeypatch.setattr(plugin, "SUGGEST_SECONDS", 5.0)
    assert [e.remote_id for e in (await source.suggest(query)).entries] == ["Sexy Cosplay Doll"]


@pytest.mark.parametrize(("name", "expected"), [
    ("Suzuki.Yuto.2026.Sakamoto.Days.C0251.FRENCH.CBZ-Treast.cbz", ("Sakamoto Days", 251, 251, True)),
    ("One.Piece.C1070.2022.FRENCH.HYBRiD.COMiC.iNTERNAL.CBZ.eBook-TONER", ("One Piece", 1070, 1070, True)),
    ("One piece edition originale -  Chapitres 1101 à 1110 (T109)  [CBZ] Fr", ("One piece", 1101, 1110, True)),
    ("Tower Of God Chapitre 0-545  [CBZ] Fr", ("Tower Of God", 0, 545, True)),
    ("Jujutsu.Kaisen.Chapitre.236.PDF.FR-Nawk02", ("Jujutsu Kaisen", 236, 236, True)),
    ("Boruto Chapitre 236 - 2022 [CBZ]", ("Boruto", 236, 236, True)),
    ("Les.Amazones.T01.Chapitre.1.Clarke.Borecki.2012.FR.[CBZ]-Pitoufos", ("Les Amazones", 1, 1, False)),
])
def test_chapter_names(name, expected):
    release = parse_release(item(name))
    assert (release.titles[0], release.first, release.last, release.chapters) == expected


@pytest.mark.parametrize(("name", "expected"), [
    ("One Piece T109 - Chapitre 1101.cbz", (1101, 1101)), ("1101.cbz", (1101, 1101)), ("Sakamoto.Days.C0251.FRENCH.CBZ-Treast.cbz", (251, 251)),
    ("One Piece T109.cbz", None), ("One Piece C1101.5.cbz", None),
])
def test_file_chapters(name, expected):
    assert file_chapters(name) == expected


@respx.mock
async def test_chapters_are_listed_and_downloaded_next_to_volumes(web, tmp_path):
    qbit = web(respx, [item("Kingdom.C0002.FRENCH.CBZ-Treast.cbz")], ["Kingdom.C0002.FRENCH.CBZ-Treast.cbz"])
    source = await make_plugin(ProwlarrSource, **CONFIG)
    (chapter,) = await source.list_chapters("Kingdom")
    assert (chapter.kind, chapter.number, chapter.volume, chapter.remote_id) == (BookKind.CHAPTER, "2", None, "chapter:2:fr")
    assert (await source.download("Kingdom", chapter, tmp_path, no_progress)).path.exists() and qbit.present

    respx.reset()
    web(respx, [item("Kingdom T02 FR CBZ"), item("Kingdom Chapitres 1 à 2 FR CBZ")], ["Kingdom T02.cbz", "Kingdom Chapitre 1.cbz", "Kingdom Chapitre 2.cbz"])
    source = await make_plugin(ProwlarrSource, **CONFIG)
    assert [c.remote_id for c in await source.list_chapters("Kingdom")] == ["volume:2:fr", "chapter:1:fr", "chapter:2:fr"]
    dest = tmp_path / "pack"
    dest.mkdir()
    result = await source.download("Kingdom", (await source.list_chapters("Kingdom"))[2], dest, no_progress)
    assert result.path.name == "Kingdom Chapitre 2.cbz"


@respx.mock
async def test_an_indexer_that_is_down_is_waited_for(web, tmp_path, monkeypatch):
    monkeypatch.setattr(plugin, "OUTAGE_POLL_SECONDS", 0.01)
    monkeypatch.setattr(plugin, "PARTIAL_CACHE_SECONDS", 0)
    web(respx, [item("Kingdom T01 FR CBZ")], ["Kingdom T01.cbz"])
    source = await make_plugin(ProwlarrSource, **CONFIG)
    (chapter,) = await source.list_chapters("Kingdom")
    source._searches.clear()
    down = [{"indexerId": 1, "disabledTill": "2026-12-24T17:28:47Z"}]
    respx.get(f"{PROWLARR}/api/v1/search").mock(side_effect=[*[httpx.Response(200, json=[])] * 2, httpx.Response(200, json=[item("Kingdom T01 FR CBZ")])])
    respx.get(f"{PROWLARR}/api/v1/indexerstatus").mock(side_effect=[*[httpx.Response(200, json=down)] * 4, httpx.Response(200, json=[])])
    assert (await source.download("Kingdom", chapter, tmp_path, no_progress)).path.exists()


@respx.mock
async def test_the_torrent_of_a_pack_is_asked_once_and_a_busy_indexer_is_waited_for(web, tmp_path, monkeypatch):
    monkeypatch.setattr(plugin, "RATE_LIMIT_SECONDS", 0.01)
    web(respx, [item("Kingdom T01-T03 FR CBZ", downloadUrl=f"{PROWLARR}/pack"), item("Kingdom T01-T03 FR PDF")], ["Kingdom T01.cbz", "Kingdom T02.cbz"])
    source = await make_plugin(ProwlarrSource, **CONFIG)
    source.ctx.http.max_retries = 0
    pack = respx.get(f"{PROWLARR}/pack").mock(side_effect=[httpx.Response(429), httpx.Response(200, content=bencoded("pack")[0])])
    await asyncio.gather(download(source, tmp_path, 1), download(source, tmp_path, 2))
    assert pack.call_count == 2
    assert {name for name, _ in source._used} == {"Kingdom T01-T03 FR CBZ"}  # never the PDF


@respx.mock
async def test_a_torrent_is_never_asked_twice_even_after_a_restart(web, tmp_path):
    web(respx, [item("Kingdom T01-T03 FR CBZ", downloadUrl=f"{PROWLARR}/pack")], ["Kingdom T01.cbz", "Kingdom T02.cbz", "Kingdom T03.cbz"])
    pack = respx.get(f"{PROWLARR}/pack").respond(content=pack_of("Kingdom T01.cbz", "Kingdom T02.cbz", "Kingdom T03.cbz"))
    source = await make_plugin(ProwlarrSource, **CONFIG)
    await download(source, tmp_path, 1)
    assert pack.call_count == 1

    source._torrents.clear()  # the in-memory copy is gone (an hour later)
    await download(source, tmp_path, 2)
    assert pack.call_count == 1

    restarted = await make_plugin(ProwlarrSource, **CONFIG)
    restarted.ctx.cache.data = source.ctx.cache.data  # the database cache survives a restart
    await download(restarted, tmp_path, 3)
    assert pack.call_count == 1


@respx.mock
async def test_a_stalled_release_is_replaced_and_the_user_can_choose(web, tmp_path, monkeypatch):
    monkeypatch.setattr(plugin, "SWITCH_SECONDS", 0.05)
    names = ["Kingdom T01 FR CBZ", "Kingdom T01 FR PDF", "Kingdom.[INTEGRALE].FR.[CBZ]"]
    qbit = web(respx, [item(names[0], seeders=2), item(names[1], seeders=1), item(names[2], seeders=90, downloadUrl=f"{PROWLARR}/pack", size=5)], ["Kingdom T01.cbz"])
    respx.get(f"{PROWLARR}/pack").respond(content=pack_of("Kingdom T01.cbz", "Kingdom T02.cbz"))
    source = await make_plugin(ProwlarrSource, **CONFIG)
    chapter = next(c for c in await source.list_chapters("Kingdom") if c.number == "1")

    options = await source.options("Kingdom", chapter)
    assert [(o.name, o.seeders, o.items) for o in options] == [(names[2], 90, 2), (names[0], 2, 1), (names[1], 1, 1)]
    assert options[0].size == 5 and not any(o.current for o in options) and "/" not in options[0].id

    qbit.finish = False
    task = asyncio.create_task(source.download("Kingdom", chapter, tmp_path, no_progress))
    await asyncio.sleep(1)  # the best shared one first, then the others
    assert {name for name, _ in source._used} == set(names)
    assert [o.name for o in await source.options("Kingdom", chapter) if o.current] == [names[1]]
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert (names[1], 1) not in source._used  # interrupted, not bad

    source._used.clear()
    qbit.finish = True
    chosen = chapter.model_copy(update={"release": options[2].id})
    assert (await source.download("Kingdom", chosen, tmp_path, no_progress)).path.exists()
    assert source._used == {(names[1], 1)}


def test_releases_are_ranked_like_radarr_does():
    def rank(name, seeders, size=None, priority=25):
        return parse_release(item(name, seeders=seeders, size=size), priority=priority).rank

    # Order of magnitude, not the exact count: 184 and 41 seeders are alike, so the bigger release wins.
    assert rank("Kingdom T01 FR CBZ", 41, 900 * 2**20) < rank("Kingdom T01 FR CBZ", 184, 100 * 2**20)
    assert rank("Kingdom T01 FR CBZ", 40) < rank("Kingdom T01 FR CBZ", 3)
    assert rank("Kingdom T01 FR CBZ", 1, priority=1) < rank("Kingdom T01 FR CBZ", 500)  # indexer priority first
    assert rank("Kingdom T01 FR CBZ", 90) < rank("Kingdom T01 FR CBR", 90)  # the format outranks everything else
    assert rank("Kingdom T01 FR CBZ", 50) < rank("Kingdom T01-T03 FR CBZ", 50)  # a single volume before a pack


@respx.mock
async def test_other_editions_are_listed_for_a_manual_choice_but_never_taken_alone(web, tmp_path):
    names = ["Kingdom T01 FR CBZ", "Kingdom Black Edition T01 FR CBZ", "Kingdom.En.Couleurs.[INTEGRALE].FR.[CBZ]"]
    web(respx, [item(names[0]), item(names[1], seeders=3), item(names[2], seeders=50, downloadUrl=f"{PROWLARR}/color")], ["Kingdom T01.cbz"])
    respx.get(f"{PROWLARR}/color").respond(content=pack_of("Kingdom T01.cbz", "Kingdom T02.cbz"))
    source = await make_plugin(ProwlarrSource, **CONFIG)
    chapters = await source.list_chapters("Kingdom")
    chapter = next(c for c in chapters if c.number == "1")

    options = await source.options("Kingdom", chapter)
    assert [(o.name, o.reasons) for o in options] == [(names[0], []), (names[2], ["other_edition"]), (names[1], ["other_edition"])]
    assert [c.number for c in chapters] == ["1"]  # the colour pack never adds volumes by itself

    chosen = chapter.model_copy(update={"release": options[1].id})
    assert (await source.download("Kingdom", chosen, tmp_path, no_progress)).path.exists()
    assert source._used == {(names[2], 1)}


@respx.mock
async def test_every_release_of_a_series_is_listed_biggest_first_and_a_volume_is_taken_from_the_chosen_one(web, tmp_path):
    names = ["Kingdom T01 FR CBZ", "Kingdom T02 FR CBZ", "Kingdom T04 FR CBZ", "Kingdom.[INTEGRALE].FR.[CBZ]", "Kingdom T09 FR CBZ", "Kingdom Black Edition T01-T02 FR CBZ"]
    web(respx, [
        item(names[0]), item(names[1]), item(names[2], seeders=0), item(names[3], seeders=7, downloadUrl=f"{PROWLARR}/pack"),
        item(names[4], seeders=3), item(names[5], seeders=4),
    ], ["Kingdom T03.cbz"])
    respx.get(f"{PROWLARR}/pack").respond(content=pack_of("Kingdom T01.cbz", "Kingdom T02.cbz", "Kingdom T03.cbz"))
    source = await make_plugin(ProwlarrSource, **CONFIG)

    options = await source.series_options("Kingdom")
    # Nobody shares volume 4; the other edition comes last, as for a book.
    assert [(o.name, o.numbers, o.language, o.reasons) for o in options] == [
        (names[3], [1, 2, 3], "fr", []), (names[0], [1], "fr", []), (names[1], [2], "fr", []), (names[4], [9], "fr", []),
        (names[5], [1, 2], "fr", ["other_edition"]),
    ]
    assert not any(o.chapters for o in options)

    chapter = RemoteChapter(remote_id="volume:3:fr", kind=BookKind.VOLUME, number="3", volume="3", language="fr", release=options[0].id)
    dest = tmp_path / "dest"
    dest.mkdir()
    assert (await source.download("Kingdom", chapter, dest, no_progress)).path.exists()
    assert source._used == {(names[3], 3)}


@respx.mock
@pytest.mark.parametrize(("name", "seeders", "used"), [
    ("Kingdom T01-T02 FR CBZ", 6, "Kingdom T01-T02 FR CBZ"),  # as good
    ("Kingdom T01-T02 FR CBZ", 2, "Kingdom T01 FR CBZ"), ("Kingdom T01-T02 FR PDF", 90, "Kingdom T01 FR CBZ"),  # worse: wait
])
async def test_another_indexer_is_used_when_one_refuses(web, tmp_path, monkeypatch, name, seeders, used):
    monkeypatch.setattr(plugin, "RATE_LIMIT_SECONDS", 0.05)
    web(respx, [item("Kingdom T01 FR CBZ", downloadUrl=f"{PROWLARR}/busy"), item(name, seeders=seeders, indexer="Other")], ["Kingdom T01.cbz"])
    respx.get(f"{PROWLARR}/busy").mock(side_effect=[httpx.Response(429), httpx.Response(200, content=bencoded("busy")[0])])
    source = await make_plugin(ProwlarrSource, **CONFIG)
    source.ctx.http.max_retries = 0
    await download(source, tmp_path, 1)
    assert source._used == {(used, 1)}


@respx.mock
async def test_two_busy_indexers_are_waited_for(web, tmp_path, monkeypatch):
    monkeypatch.setattr(plugin, "RATE_LIMIT_SECONDS", 0.05)
    web(respx, [item("Kingdom T01 FR CBZ", downloadUrl=f"{PROWLARR}/a"), item("Kingdom T01-T02 FR CBZ", indexer="Other", downloadUrl=f"{PROWLARR}/b")], ["Kingdom T01.cbz"])
    for path in "ab":
        respx.get(f"{PROWLARR}/{path}").mock(side_effect=[httpx.Response(429), httpx.Response(200, content=bencoded(path)[0])])
    source = await make_plugin(ProwlarrSource, **CONFIG)
    source.ctx.http.max_retries = 0
    await download(source, tmp_path, 1)
    assert len(source._used) == 1
