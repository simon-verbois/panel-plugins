"""Prowlarr source: volumes and chapters found on torrent indexers, downloaded by a torrent client.

A *work* is a title. Its *chapters* are the numbered volumes and chapters announced by the releases that carry
exactly that title, whether they are sold one by one or in a pack ("Kingdom T01-T69"). Panel decides
which ones it wants; the best release is looked up again when the download starts, so a dead
torrent is never remembered.

Downloads follow Radarr and Sonarr: the torrent gets a dedicated category (or label), only the
wanted files of a pack are selected, finished files are *copied* and the torrent keeps seeding.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import re
import shutil
import time
from collections import Counter, defaultdict
from collections.abc import Coroutine
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Any, ClassVar, Literal

import httpx
from panel.sdk import (
    BookKind,
    CatalogEntry,
    CatalogPage,
    ConfigurationError,
    DownloadOption,
    DownloadResult,
    FileFormat,
    MediaType,
    NotFoundError,
    Permission,
    Plugin,
    PluginConfig,
    PluginError,
    PluginManifest,
    ProgressCallback,
    RateLimitError,
    RemoteChapter,
    RemoteWork,
    SourceFixture,
    SourceProvider,
    SourceQuery,
    TemporaryError,
    TestResult,
)
from panel.sdk.utils import normalize_title
from pydantic import Field, SecretStr, model_validator

from panel_prowlarr.clients import CLIENTS
from panel_prowlarr.releases import (
    DEFAULT_INDEXER_PRIORITY,
    FORMATS,
    HEALTHY_SEEDERS,
    Release,
    file_chapters,
    file_volumes,
    parse_release,
    related_to,
    releases_of,
)
from panel_prowlarr.torrent import magnet_hash, torrent_files, torrent_hash

BOOKS = 7000  # Newznab "Books" and its sub-categories
CACHE_SECONDS = 900
OTHER_TITLES_CACHE_SECONDS = 6 * 3600  # little comes out under them: spare the indexers
PARTIAL_CACHE_SECONDS = 60  # an indexer was down: ask again soon
OUTAGE_POLL_SECONDS = 300
POLL_SECONDS = 5
MAX_RELEASES_TRIED = 4
MAX_PACKS_READ = 2
#: Titles of a work tried when looking for it, and how many are searched at once.
MAX_TITLES_TRIED = 18
TITLES_AT_ONCE = 6
#: A suggestion must answer before the 25 seconds Panel allows a source.
SUGGEST_SECONDS = 21.0
#: Packs opened to fill the list of a manual choice.
MAX_PACKS_LISTED = 6
TORRENT_CACHE_SECONDS = 3600  # the volumes of a pack are asked one after the other
SWITCH_SECONDS = 3600  # no progress for this long: try another release, if there is one
RATE_LIMIT_SECONDS = 60
RATE_LIMIT_PATIENCE = 1800
PACK_CACHE_SECONDS = 90 * 86400  # a torrent never changes
MAX_STORED_TORRENT_BYTES = 8 * 1024 * 1024
SUFFIXES = {".cbz", ".zip", ".cbr", ".rar", ".cb7", ".7z", ".epub", ".pdf"}
FAILED_STATES = {"error", "missingFiles"}
#: States where no progress is normal: queue, checks, or a pause decided in the client.
WAITING_STATES = {"queuedDL", "pausedDL", "stoppedDL", "checkingDL", "checkingResumeData", "allocating", "moving"}
_REMOTE_RE = re.compile(r"(volume|chapter):(\d{1,4}):([\w-]*)")


class ProwlarrConfig(PluginConfig):
    url: str = Field(description="URL of Prowlarr")
    api_key: SecretStr = Field(description="Prowlarr API key (Settings → General)")
    client: Literal["qbittorrent", "transmission", "deluge", "rtorrent"] = Field("qbittorrent", description="Torrent client")
    client_url: str = Field(description="URL of the torrent client: web interface of qBittorrent, Transmission or Deluge, XML-RPC address of rTorrent")
    client_username: str = Field("", description="User name of the torrent client (not used by Deluge)")
    client_password: SecretStr = Field(SecretStr(""), description="Password of the torrent client")
    category: str = Field("panel", pattern=r"^[A-Za-z0-9_-]+$", description="Category or label of Panel's torrents")
    min_seeders: int = Field(1, ge=0, description="Releases with fewer seeders are not downloaded")
    stalled_hours: int = Field(24, ge=1, description="Give up when a torrent has not progressed for this long")

    @classmethod
    def upgrade(cls, stored: dict[str, Any]) -> dict[str, Any]:
        """Version 1.0 only knew qBittorrent and named these settings after it."""
        renamed = dict(stored)
        for key in ("url", "username", "password"):
            if f"qbittorrent_{key}" in renamed:
                renamed.setdefault(f"client_{key}", renamed.pop(f"qbittorrent_{key}"))
        return renamed

    @model_validator(mode="before")
    @classmethod
    def _upgrade(cls, data: Any) -> Any:
        return cls.upgrade(data) if isinstance(data, dict) else data


class _Stalled(TemporaryError):
    pass


@dataclass
class _Grab:
    torrent: str
    index: int
    name: str
    #: Added by Panel (its category): files may be deselected again.
    managed: bool


class ProwlarrSource(Plugin, SourceProvider):
    manifest = PluginManifest(
        id="prowlarr_source",
        name="Prowlarr",
        version="1.1.3",
        description="Finds volumes and chapters on your Prowlarr torrent indexers and downloads them with qBittorrent, Transmission, Deluge or rTorrent, whose download folder must be mounted at the same path in Panel.",
        author="Panel",
        homepage="https://prowlarr.com",
        license="MIT",
        permissions=(Permission.NETWORK, Permission.FILESYSTEM_READ, Permission.FILESYSTEM_WRITE),
        icon="magnet",
        tags=("source", "torrent"),
    )
    config_model = ProwlarrConfig
    config: ProwlarrConfig
    media_types: ClassVar = frozenset({MediaType.MANGA, MediaType.MANHWA, MediaType.MANHUA, MediaType.COMIC, MediaType.BD})
    supports_download: ClassVar = True
    fixture = SourceFixture(remote_id="One Piece", title="One Piece")
    supports_browse: ClassVar = False
    external_downloads: ClassVar = True
    finds_by_title: ClassVar = True
    supports_options: ClassVar = True

    async def setup(self) -> None:
        for url in (self.config.url, self.config.client_url):
            if not url.startswith(("http://", "https://")):
                raise ConfigurationError("The Prowlarr and torrent client URLs must start with http:// or https://")
        self._client = CLIENTS[self.config.client](
            self.ctx.http, self.config.client_url, self.config.client_username, self.config.client_password.get_secret_value()
        )
        self._languages: set[str] = set()
        #: ``(time, releases, every indexer answered)``
        self._searches: dict[str, tuple[float, list[Release], bool]] = {}
        self._search_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        #: Other titles of each work, by normalised title.
        self._titles: dict[str, list[str]] = {}
        #: Every other name of each work, by normalised title: they only tell which releases are the work.
        self._aliases: dict[str, list[str]] = {}
        self._grab_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()
        #: Files already handed over or given up: asked again, they were not good, so other releases go first.
        self._used: set[tuple[str, int]] = set()
        #: Release being downloaded, by work and remote id.
        self._current: dict[tuple[str, str], str] = {}
        self._torrents: dict[str, tuple[float, tuple[str, bytes | None, str | None]]] = {}
        self._torrent_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        #: When each indexer that refused a torrent (too many requests) may be asked again.
        self._limited: dict[str, float] = {}

    # ------------------------------------------------------------------ #
    # Prowlarr
    # ------------------------------------------------------------------ #

    async def _api(self, path: str, **params: Any) -> Any:
        return await self.ctx.http.get_json(
            f"{self.config.url.rstrip('/')}/api/v1/{path}",
            params=params,
            headers={"X-Api-Key": self.config.api_key.get_secret_value()},
            timeout=60,
        )

    async def _indexers(self) -> list[dict[str, Any]]:
        return [i for i in await self._api("indexer") if i.get("enable") and i.get("protocol") == "torrent"]

    async def _down(self, indexers: set[int]) -> bool:
        """Prowlarr suspends an indexer after failures, and then answers without it as if nothing was wrong."""
        try:
            return any(s.get("indexerId") in indexers and s.get("disabledTill") for s in await self._api("indexerstatus"))
        except (PluginError, httpx.HTTPError, AttributeError):
            return False

    def set_titles(self, remote_id: str, titles: list[str]) -> None:
        self._titles[normalize_title(remote_id)] = titles

    def set_aliases(self, remote_id: str, aliases: list[str]) -> None:
        self._aliases[normalize_title(remote_id)] = aliases

    async def _releases(self, query: str, *, max_age: int = CACHE_SECONDS) -> list[Release]:
        key = normalize_title(query)
        if not key:
            return []
        async with self._search_locks[key]:
            cached = self._searches.get(key)
            if cached and time.monotonic() - cached[0] < (max_age if cached[2] else PARTIAL_CACHE_SECONDS):
                return cached[1]
            indexers = await self._indexers()
            languages = {i["id"]: (i.get("language") or "")[:2].lower() or None for i in indexers}
            self._languages = {language for language in languages.values() if language}
            rows = await self._api("search", query=query, type="search", categories=BOOKS, limit=1000)
            priorities = {i["id"]: int(i.get("priority") or DEFAULT_INDEXER_PRIORITY) for i in indexers}
            releases = [
                r for row in rows
                if (r := parse_release(row, languages.get(row.get("indexerId")), priorities.get(row.get("indexerId"), DEFAULT_INDEXER_PRIORITY)))
            ]
            complete = not await self._down(set(languages))
            now = time.monotonic()
            self._searches = {k: v for k, v in self._searches.items() if now - v[0] < OTHER_TITLES_CACHE_SECONDS}
            self._searches[key] = (now, releases, complete)
            return releases

    async def _releases_of(self, title: str, found: list[Release] | None = None) -> list[Release]:
        """Releases of a work. Packs that do not say what they hold are only opened to fill a gap."""
        found = await self._find(title) if found is None else found
        releases = [r for r in found if not r.unnumbered and not r.related]
        packs = sorted((r for r in found if r.unnumbered and not r.related and r.seeders >= max(1, self.config.min_seeders)), key=lambda r: r.rank)
        for pack in packs[:MAX_PACKS_READ]:
            known = {n for r in releases if not r.chapters for n in r.numbers}
            available = {n for r in releases if not r.chapters and r.seeders >= self.config.min_seeders for n in r.numbers}
            if available and available >= set(range(1, max(known) + 1)):
                break
            if len(listed := await self._pack_volumes(pack)) > 1:
                releases.append(replace(pack, listed=listed))
        return releases

    async def _find(self, title: str, *, loose: bool = False) -> list[Release]:
        """Releases that carry the title of the work, or its English or romanised one.

        ``loose`` adds those that carry it inside a longer title (``Release.related``), for a manual choice.
        """
        aliases = self._aliases.get(normalize_title(title), [])
        rows = {r.guid: r for r in await self._releases(title)}
        found = releases_of(list(rows.values()), title, aliases=aliases)
        others = [t for t in self._titles.get(normalize_title(title), []) if normalize_title(t) != normalize_title(title)]
        if others:
            languages = {r.language for r in found} | {None, *self._languages}
            searches = await asyncio.gather(*(self._releases(t, max_age=OTHER_TITLES_CACHE_SECONDS) for t in others), return_exceptions=True)
            for text, result in zip(others, searches, strict=True):
                if isinstance(result, BaseException):
                    self.ctx.logger.warning("Search of '%s', another title of '%s', failed: %s", text, title, result)
                    continue
                # An English title must not bring English volumes from French indexers.
                rows |= {r.guid: r for r in result if r.guid not in rows and r.language in languages}
            known = {r.guid for r in found}
            found = [r for r in releases_of(list(rows.values()), title, *others, aliases=aliases) if r.guid in known or r.language in languages]
        if not loose:
            return found
        taken = {r.guid for r in found}
        return [*found, *related_to([r for r in rows.values() if r.guid not in taken], title, *others)]

    async def _pack_volumes(self, pack: Release) -> frozenset[int]:
        """Volumes in the file list of a torrent, which is read without being downloaded."""
        key = f"pack:{hashlib.sha1(pack.guid.encode()).hexdigest()}"
        numbers = await self.ctx.cache.get(key)
        if numbers is None:
            try:
                _, content, _ = await self._torrent(pack)
                names = torrent_files(content) if content else []
            except (PluginError, httpx.HTTPError) as exc:
                self.ctx.logger.warning("Could not read the content of %s: %s", pack.name, exc)
                return frozenset()
            numbers = _single_volumes(names)
            await self.ctx.cache.set(key, numbers, ttl_seconds=PACK_CACHE_SECONDS)
        return frozenset(numbers)

    async def test(self) -> TestResult:
        indexers = await self._indexers()
        if not indexers:
            return TestResult(ok=False, message="Prowlarr has no enabled torrent indexer")
        version = await self._client.version()
        folder = await self._client.save_path()
        if not await asyncio.to_thread(Path(folder).is_dir):
            return TestResult(ok=False, message=f"Panel cannot read {folder}: mount the {self._client.name} download folder at the same path")
        return TestResult(ok=True, message=f"{len(indexers)} indexers, {self._client.name} {version}, downloads in {folder}")

    # ------------------------------------------------------------------ #
    # Catalogue
    # ------------------------------------------------------------------ #

    def _entry(self, title: str, releases: list[Release]) -> CatalogEntry:
        numbers = {n for r in releases if not r.chapters for n in r.numbers}
        chapters = {n for r in releases if r.chapters for n in r.numbers}
        languages = {r.language for r in releases}
        return CatalogEntry(
            remote_id=title,
            title=title,
            language=languages.pop() if len(languages) == 1 else None,
            summary=f"{len(releases)} releases" + (f", volumes {min(numbers)}–{max(numbers)}" if numbers else "")  # noqa: RUF001
            + (f", chapters {min(chapters)}–{max(chapters)}" if chapters else ""),  # noqa: RUF001
        )

    async def search(self, query: str, *, page: int = 1, filters: dict[str, Any] | None = None) -> CatalogPage:
        if page > 1:
            return CatalogPage(entries=[], page=page)
        language = (filters or {}).get("language")
        rest = [r for r in await self._releases(query) if language in (None, r.language) or r.language is None]
        spellings = Counter(normalize_title(r.titles[0]) for r in rest)
        entries: list[CatalogEntry] = []
        while rest:  # the most common spelling first: it takes in the names with an author or a dropped accent
            common = max(rest, key=lambda r: (spellings[normalize_title(r.titles[0])], r.seeders)).titles[0]
            # The accented spelling also finds the names that dropped the accents, not the other way round.
            title = max((r.titles[0] for r in rest if r.matches(common)), key=lambda t: (sum(c.isalpha() and not c.isascii() for c in t), not t.isupper()))
            group = releases_of(rest, title)
            entries.append(self._entry(title, group))
            rest = [r for r in rest if r not in group]
        wanted = normalize_title(query)
        entries.sort(key=lambda e: (normalize_title(e.title) != wanted, not normalize_title(e.title).startswith(wanted), e.title))
        return CatalogPage(entries=entries)

    async def suggest(self, query: SourceQuery) -> CatalogPage:
        """Exact titles only; those written in another script are not used by these indexers.

        The title, the English and the romanised ones make one entry. Without them, or when they bring nothing,
        the other titles of the work are tried, a few at a time: the French one is often only among those.
        Indexers are slow: a search still running when time is up goes on to fill the cache, so asking again is quick.
        """
        self.set_aliases(query.title, query.alt_titles)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + SUGGEST_SECONDS
        tried: set[str] = set()
        if len(query.search_titles) > 1:
            self.set_titles(query.title, query.search_titles)
            main = self._background(self._releases_of(query.title))
            await asyncio.wait({main}, timeout=max(0.0, deadline - loop.time()))
            if main.done() and (releases := main.result()):
                return CatalogPage(entries=[self._entry(query.title, releases)])
            tried = {normalize_title(t) for t in query.search_titles}
        titles: dict[str, str] = {}
        for title in [query.title, *query.alt_titles]:
            if (key := normalize_title(title)) and key.isascii() and key not in tried:
                titles.setdefault(key, title)
        gate = asyncio.Semaphore(TITLES_AT_ONCE)

        async def search(title: str) -> list[Release]:
            async with gate:
                return await self._releases_of(title)

        searches = {self._background(search(t)): t for t in list(titles.values())[:MAX_TITLES_TRIED]}
        pending, entries = set(searches), []
        errors: list[BaseException] = []
        while pending and not entries and (left := deadline - loop.time()) > 0:
            done, pending = await asyncio.wait(pending, timeout=left, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                if task.exception() is not None:
                    errors.append(task.exception())  # type: ignore[arg-type]
                elif found := task.result():
                    entries.append(self._entry(searches[task], found))
        if entries:
            for task in pending:  # the others are not needed: the entry of the first title that found something is enough
                task.cancel()
            return CatalogPage(entries=entries)
        if pending:
            raise TemporaryError("The indexers are still searching the other titles of this series: ask again in a minute")
        if errors and len(errors) == len(searches):
            raise errors[0]
        return CatalogPage(entries=[])

    def _background(self, work: Coroutine[Any, Any, Any]) -> asyncio.Task:
        """A task that is not stopped when the one who asked gives up: its answer is cached."""
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        task.add_done_callback(lambda t: t.cancelled() or t.exception())  # an answer nobody waits for is not a warning
        return task

    async def get_work(self, remote_id: str) -> RemoteWork:
        releases = await self._releases_of(remote_id)
        if not releases:
            raise NotFoundError(f"No release of '{remote_id}' on the indexers")
        entry = self._entry(remote_id, releases)
        return RemoteWork(**entry.model_dump(exclude={"summary"}), chapters=self._volumes(releases))

    async def list_chapters(self, remote_id: str) -> list[RemoteChapter]:
        return self._volumes(await self._releases_of(remote_id))

    def _volumes(self, releases: list[Release]) -> list[RemoteChapter]:
        """One entry per volume or chapter and language, described by its best release."""
        best: dict[tuple[bool, int, str], Release] = {}
        for release in sorted(releases, key=lambda r: (r.seeders < self.config.min_seeders, r.rank)):
            for number in release.numbers:
                best.setdefault((release.chapters, number, release.language or ""), release)
        return [
            RemoteChapter(
                remote_id=f"{'chapter' if chapter else 'volume'}:{number}:{language}",
                kind=BookKind.CHAPTER if chapter else BookKind.VOLUME,
                number=str(number),
                volume=None if chapter else str(number),
                language=language or None,
                url=release.info_url,
                format=release.format,
                downloadable=release.seeders >= self.config.min_seeders,
            )
            for (chapter, number, language), release in sorted(best.items())
        ]

    # ------------------------------------------------------------------ #
    # Download
    # ------------------------------------------------------------------ #

    async def download(self, work_id: str, chapter: RemoteChapter, dest_dir: Path, progress: ProgressCallback) -> DownloadResult:
        match = _REMOTE_RE.fullmatch(chapter.remote_id)
        if not match:
            raise NotFoundError("Unknown Prowlarr volume")
        kind, number, language = match.group(1), int(match.group(2)), match.group(3)
        waited = time.monotonic()
        while not (releases := await self._holding(work_id, kind, number, language)):
            # The release was there when the download was asked: wait for its indexer rather than fail.
            if not await self._down({i["id"] for i in await self._indexers()}) or time.monotonic() - waited > self.config.stalled_hours * 3600:
                break
            await asyncio.sleep(OUTAGE_POLL_SECONDS)
        releases.sort(key=lambda r: ((r.guid, number) in self._used, r.rank))
        if chapter.release:
            chosen = [r for r in await self._holding(work_id, kind, number, language, every=True) if _option_id(r) == chapter.release]
            if not chosen:
                self.ctx.logger.warning("The release chosen for %s %s of %s is gone: the best one is used", kind, number, work_id)
            releases = chosen or releases
        problem = "no release with enough seeders"
        tried = 0
        refused: set[str] = set()
        while releases and tried < MAX_RELEASES_TRIED:
            release = releases.pop(0)
            rivals = [i for i, other in enumerate(releases) if _as_good_elsewhere(other, release)]
            patient = not rivals or release.guid in refused
            try:
                grab = await self._grab(release, number, patient=patient)
            except ConfigurationError:
                raise
            except PluginError as exc:
                problem = str(exc)
                if isinstance(exc, RateLimitError) and not patient:
                    # Another indexer has as good: only wait for this one if that fails.
                    refused.add(release.guid)
                    releases.insert(rivals[-1] + 1, release)
                    self.ctx.logger.info("%s refuses downloads for now, trying another indexer for %s %s of %s", release.indexer, kind, number, work_id)
                    continue
                tried += 1
                self.ctx.logger.warning("Release %s skipped: %s", release.name, exc)
                continue
            tried += 1
            last = not releases or tried >= MAX_RELEASES_TRIED
            self.ctx.logger.info("%s %s of %s: %s (%s)", kind.capitalize(), number, work_id, release.name, release.indexer)
            self._used.add((release.guid, number))
            self._current[work_id, chapter.remote_id] = _option_id(release)
            patience = self.config.stalled_hours * 3600
            try:
                source = await self._wait(grab, progress, patience if last else min(patience, SWITCH_SECONDS))
                return await self._collect(source, dest_dir)
            except BaseException as exc:
                # Paused, cancelled, stopped or failed: do not keep downloading behind Panel's back.
                await asyncio.shield(self._release(grab))
                if isinstance(exc, asyncio.CancelledError):
                    self._used.discard((release.guid, number))
                if not isinstance(exc, _Stalled) or last:
                    raise
                problem = str(exc)
                self.ctx.logger.warning("Release %s given up: %s", release.name, exc)
            finally:
                self._current.pop((work_id, chapter.remote_id), None)
        raise TemporaryError(f"{kind.capitalize()} {number} of '{work_id}' is not available: {problem}")

    async def options(self, work_id: str, chapter: RemoteChapter) -> list[DownloadOption]:
        match = _REMOTE_RE.fullmatch(chapter.remote_id)
        if not match:
            raise NotFoundError("Unknown Prowlarr volume")
        current = self._current.get((work_id, chapter.remote_id))
        releases = await self._holding(work_id, match.group(1), int(match.group(2)), match.group(3), every=True)
        return sorted(
            (
                DownloadOption(
                    id=_option_id(r), name=r.name, origin=r.indexer or None, format=r.format, size=r.size, items=len(r.numbers),
                    seeders=r.seeders, url=r.info_url, current=_option_id(r) == current, reasons=_reasons(r, self.config.min_seeders),
                )
                for r in sorted(releases, key=lambda r: r.rank)
            ),
            key=lambda o: bool(o.reasons),
        )

    async def series_options(self, work_id: str) -> list[DownloadOption]:
        """Every shared release of the work, packs and other editions included: the biggest first.

        ``_holding`` finds each of them again for any volume it holds, so a volume can be asked from it.
        """
        everything = await self._find(work_id, loose=True)
        found = await self._releases_of(work_id, everything)
        opened = {r.guid for r in found}
        releases = [*found, *(r for r in everything if r.related and not r.unnumbered)]
        packs = [r for r in everything if r.unnumbered and r.guid not in opened and r.seeders >= 1]
        for pack in sorted(packs, key=lambda r: (r.related, r.rank))[:MAX_PACKS_LISTED]:
            if listed := await self._pack_volumes(pack):
                releases.append(replace(pack, listed=listed))
        return sorted(
            (
                DownloadOption(
                    id=_option_id(r), name=r.name, origin=r.indexer or None, format=r.format, size=r.size, items=len(r.numbers),
                    numbers=sorted(r.numbers), chapters=r.chapters, language=r.language, seeders=r.seeders, url=r.info_url,
                    reasons=_reasons(r, self.config.min_seeders),
                )
                for r in sorted((r for r in releases if r.seeders >= 1), key=lambda r: r.rank)
            ),
            key=lambda o: (bool(o.reasons), -o.items),
        )

    async def _holding(self, work_id: str, kind: str, number: int, language: str, *, every: bool = False) -> list[Release]:
        """Releases with this volume or chapter. ``every`` also takes those with fewer seeders than required,
        and other editions of the work: it is for a person choosing by hand."""
        seeders = 1 if every else self.config.min_seeders
        everything = await self._find(work_id, loose=every)
        found = await self._releases_of(work_id, everything)
        related = [r for r in everything if r.related and not r.unnumbered]
        holding = [
            r for r in [*found, *related]
            if r.chapters == (kind == "chapter") and r.covers(number) and (r.language or "") == language and r.seeders >= seeders
        ]
        if kind == "chapter":
            return holding
        # Packs that do not say what they hold are worth opening when they look better than the rest.
        opened = {r.guid for r in found}
        packs = [r for r in everything if r.unnumbered and r.guid not in opened and (r.language or "") == language and r.seeders >= max(1, seeders)]
        best = min((r.rank for r in holding), default=None)
        for pack in sorted(packs, key=lambda r: (r.related, r.rank))[: MAX_PACKS_LISTED if every else MAX_PACKS_READ]:
            if best and not every and pack.rank > best:
                break
            if number in (listed := await self._pack_volumes(pack)):
                holding.append(replace(pack, listed=listed))
        return holding

    async def _torrent(self, release: Release, *, patient: bool = False) -> tuple[str, bytes | None, str | None]:
        """``_fetch``, once for all the volumes of a pack. ``patient`` waits for an indexer that refuses for a while."""
        started = time.monotonic()
        while True:
            async with self._torrent_locks[release.guid]:
                now = time.monotonic()
                self._torrents = {k: v for k, v in self._torrents.items() if now - v[0] < TORRENT_CACHE_SECONDS}
                if release.guid in self._torrents:
                    return self._torrents[release.guid][1]
                if (stored := await self._stored_torrent(release)) is not None:
                    self._torrents[release.guid] = (time.monotonic(), stored)
                    return stored
                if now >= self._limited.get(release.indexer, 0):
                    try:
                        result = await self._fetch(release.download_url)
                    except RateLimitError as exc:
                        self._limited[release.indexer] = time.monotonic() + max(exc.retry_after or 0, RATE_LIMIT_SECONDS)
                        if not patient or now - started > RATE_LIMIT_PATIENCE:
                            raise
                    else:
                        self._torrents[release.guid] = (time.monotonic(), result)
                        await self._store_torrent(release, result)
                        return result
                elif not patient:
                    raise RateLimitError(f"{release.indexer} refuses downloads for now (too many requests)")
            await asyncio.sleep(max(0.01, self._limited[release.indexer] - time.monotonic()))

    @staticmethod
    def _torrent_key(release: Release) -> str:
        return f"torrent:{hashlib.sha1(release.guid.encode()).hexdigest()}"

    async def _stored_torrent(self, release: Release) -> tuple[str, bytes | None, str | None] | None:
        """The torrent of a release already fetched, kept across restarts: an indexer is never asked for it twice."""
        stored = await self.ctx.cache.get(self._torrent_key(release))
        if not isinstance(stored, dict) or not stored.get("hash"):
            return None
        try:
            content = base64.b64decode(stored["torrent"], validate=True) if stored.get("torrent") else None
        except (ValueError, TypeError):
            return None
        return stored["hash"], content, stored.get("magnet")

    async def _store_torrent(self, release: Release, result: tuple[str, bytes | None, str | None]) -> None:
        torrent, content, magnet = result
        if content is not None and len(content) > MAX_STORED_TORRENT_BYTES:
            return  # too big for the database: the in-memory copy has to do
        value = {"hash": torrent, "torrent": base64.b64encode(content).decode() if content is not None else None, "magnet": magnet}
        await self.ctx.cache.set(self._torrent_key(release), value, ttl_seconds=PACK_CACHE_SECONDS)

    async def _fetch(self, url: str) -> tuple[str, bytes | None, str | None]:
        """``(hash, .torrent, magnet)`` behind a Prowlarr link, which may redirect to a magnet."""
        for _ in range(5):
            if url.startswith("magnet:"):
                return magnet_hash(url), None, url
            response = await self.ctx.http.get(url, follow_redirects=False, timeout=60)
            if not response.is_redirect:
                return torrent_hash(response.content), response.content, None
            location = response.headers["location"]
            url = location if location.startswith("magnet:") else str(response.url.join(location))
        raise PluginError("The indexer link redirects too many times")

    async def _grab(self, release: Release, number: int, *, patient: bool = True) -> _Grab:
        """Have the torrent client download the wanted file of a release, and only that one."""
        torrent, content, magnet = await self._torrent(release, patient=patient)
        async with self._grab_lock:
            info = await self._client.info(torrent)
            added = info is None
            if added:
                await self._client.add(self.config.category, torrent_id=torrent, torrent=content, magnet=magnet)
                # A client without categories (Deluge without its Label plugin) must still know which torrents are Panel's.
                await self.ctx.cache.set(f"added:{torrent}", True, ttl_seconds=PACK_CACHE_SECONDS)
            managed = added or (info or {}).get("category") == self.config.category.lower() or (info or {}).get("category") == self.config.category
            managed = managed or bool(await self.ctx.cache.get(f"added:{torrent}"))
            files = await self._files(torrent)
            chosen = _pick(files, number, chapter=release.chapters)
            if chosen is None:
                if added:
                    await self._client.delete(torrent)
                raise PluginError(f"{'chapter' if release.chapters else 'volume'} {number} not found among its {len(files)} files" if files else "its file list could not be read")
            if added:
                await self._client.set_priority(torrent, [f["index"] for f in files if f["index"] != chosen["index"]], 0)
            if chosen.get("priority") == 0:
                await self._client.set_priority(torrent, [chosen["index"]], 1)
            if managed and chosen.get("progress", 0) < 1:
                await self._client.start(torrent)
            return _Grab(torrent, chosen["index"], chosen["name"], managed)

    async def _files(self, torrent: str) -> list[dict[str, Any]]:
        """The torrent appears shortly after it was added; a magnet first has to find its metadata."""
        for _ in range(30):
            if files := await self._client.files(torrent):
                return files
            await asyncio.sleep(POLL_SECONDS / 5)
        return []

    async def _wait(self, grab: _Grab, progress: ProgressCallback, patience: float) -> Path:
        last_done, last_change = -1, time.monotonic()
        while True:
            info = await self._client.info(grab.torrent)
            file = next((f for f in await self._client.files(grab.torrent) if f["index"] == grab.index), None)
            if info is None or file is None:
                raise TemporaryError(f"The torrent was removed from {self._client.name}")
            state = info.get("state", "")
            if state in FAILED_STATES:
                raise TemporaryError(f"{self._client.name} reports an error on the torrent")
            size, done = int(file["size"]), int(file["size"] * file["progress"])
            await progress(done, size)
            if file["progress"] >= 1 and state != "moving":
                for folder in dict.fromkeys((info.get("save_path"), info.get("download_path"))):
                    path = Path(folder or "/") / file["name"]
                    if folder and await asyncio.to_thread(_is_complete, path, size):
                        return path
                if time.monotonic() - last_change > 60:
                    raise ConfigurationError(
                        f"Panel cannot read {Path(info.get('save_path') or '/') / file['name']}: "
                        f"mount the {self._client.name} download folder at the same path"
                    )
            if done != last_done or state in WAITING_STATES:
                last_done, last_change = done, time.monotonic()
            elif time.monotonic() - last_change > patience:
                raise _Stalled(f"The torrent has not progressed for {max(1, round(patience / 3600))} hours")
            await asyncio.sleep(POLL_SECONDS)

    async def _collect(self, source: Path, dest_dir: Path) -> DownloadResult:
        """Copy, never move: the torrent keeps seeding."""
        fmt = FileFormat.from_path_suffix(source.suffix)
        if fmt is None:
            raise PluginError(f"Unsupported file: {source.name}")
        target = dest_dir / source.name
        try:
            await asyncio.to_thread(shutil.copyfile, source, target)
        except OSError as exc:  # e.g. the client moved it out of its temporary folder meanwhile
            raise TemporaryError(f"Could not copy {source.name}: {exc.strerror}") from exc
        return DownloadResult(path=target, format=fmt)

    async def _release(self, grab: _Grab) -> None:
        """Deselect an unfinished file, and stop the torrent once nothing in it is wanted any more."""
        if not grab.managed:
            return
        try:
            async with asyncio.timeout(15), self._grab_lock:
                files = await self._client.files(grab.torrent)
                if any(f["index"] == grab.index and f["progress"] >= 1 for f in files):
                    return
                await self._client.set_priority(grab.torrent, [grab.index], 0)
                if not any(f["priority"] and f["index"] != grab.index for f in files):
                    await self._client.stop(grab.torrent)
        except (PluginError, TimeoutError) as exc:
            self.ctx.logger.warning("Could not stop the torrent of %s: %s", PurePosixPath(grab.name).name, exc)


def _as_good_elsewhere(other: Release, release: Release) -> bool:
    return other.indexer != release.indexer and other.format == release.format and other.seeders >= HEALTHY_SEEDERS


def _reasons(release: Release, min_seeders: int) -> list[str]:
    return [*(["other_edition"] if release.related else []), *(["few_seeders"] if release.seeders < min_seeders else [])]


def _option_id(release: Release) -> str:
    """Never the guid itself: it may be a link that carries the API key."""
    return hashlib.sha1(release.guid.encode()).hexdigest()


def _is_complete(path: Path, size: int) -> bool:
    return path.is_file() and path.stat().st_size == size


def _single_volumes(names: list[str]) -> list[int]:
    """Volumes held by exactly one file per format: a number found twice belongs to a spin-off or a second edition."""
    seen = Counter(
        (volumes[0], path.suffix.lower())
        for path in map(PurePosixPath, names)
        if path.suffix.lower() in SUFFIXES and (volumes := file_volumes(path.name)) and volumes[0] == volumes[1]
    )
    ambiguous = {number for (number, _), count in seen.items() if count > 1}
    return sorted({number for number, _ in seen} - ambiguous)


def _pick(files: list[dict[str, Any]], number: int, *, chapter: bool = False) -> dict[str, Any] | None:
    """The file holding exactly this volume or chapter, in the preferred format."""
    books = [f for f in files if PurePosixPath(f["name"]).suffix.lower() in SUFFIXES]
    numbers_of = file_chapters if chapter else file_volumes
    matching = [f for f in books if numbers_of(PurePosixPath(f["name"]).name) == (number, number)]
    if not matching and len(books) == 1 and numbers_of(PurePosixPath(books[0]["name"]).name) is None:
        matching = books  # a single, unnumbered file: the release name is all there is

    def rank(f: dict[str, Any]) -> tuple[int, int]:
        fmt = FileFormat.from_path_suffix(PurePosixPath(f["name"]).suffix)
        return (FORMATS.index(fmt) if fmt in FORMATS else len(FORMATS), -int(f["size"]))

    return min(matching, key=rank, default=None)
