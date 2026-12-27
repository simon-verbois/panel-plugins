"""MangaDex as a source: the chapters its groups publish, listed and downloaded through the public API.

* Chapters come from ``/manga/{id}/feed`` in the configured languages. Chapters that only link to an official
  site (``externalUrl``), have no page, or are not out yet are left out.
* Several groups may publish the same chapter: one is kept, the one with the most pages, then the latest.
* Pages come from MangaDex@Home (``/at-home/server/{chapter}``), on the standard HTTPS port, in the order given.
* A series that already carries a MangaDex identifier from its metadata is found by that identifier.
"""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Any, ClassVar

from panel.sdk import (
    BookKind,
    BrowseKind,
    CatalogEntry,
    CatalogPage,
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
    PublicationStatus,
    RemoteChapter,
    RemoteWork,
    SourceFixture,
    SourceProvider,
    SourceQuery,
    TestResult,
    UnsupportedOperation,
)
from panel.sdk.reader import download_images
from panel.sdk.utils import clean_description, unique
from pydantic import Field

API_URL = "https://api.mangadex.org"
COVER_URL = "https://uploads.mangadex.org/covers"
SITE_URL = "https://mangadex.org/title"
IMAGE_DOMAINS = ("mangadex.network", "mangadex.org")
UUID_RE = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
PAGE_SIZE = 500
#: The API refuses to look past this many results of a collection.
MAX_RESULTS = 10_000
SEARCH_RESULTS = 25
SEARCH_CACHE_SECONDS = 3600
ADULT_RATINGS = ("erotica", "pornographic")

STATUS_MAP = {
    "ongoing": PublicationStatus.ONGOING,
    "completed": PublicationStatus.ENDED,
    "cancelled": PublicationStatus.ABANDONED,
    "hiatus": PublicationStatus.HIATUS,
}
LANGUAGE_MEDIA = {"ja": MediaType.MANGA, "ko": MediaType.MANHWA, "zh": MediaType.MANHUA, "zh-hk": MediaType.MANHUA, "en": MediaType.COMIC}
ORDERS = {
    BrowseKind.LATEST: "order[latestUploadedChapter]",
    BrowseKind.POPULAR: "order[followedCount]",
    BrowseKind.NEW: "order[createdAt]",
}


class MangaDexSourceConfig(PluginConfig):
    languages: list[str] = Field(
        ["fr", "en"],
        description="Languages of the chapters to list, as MangaDex writes them (fr, en, es-la, pt-br...). "
        "Panel then keeps those of the languages wanted for each series.",
    )
    allow_adult: bool = Field(False, description="Include erotica and pornographic works and chapters.")
    data_saver: bool = Field(False, description="Download the compressed images: smaller files, lower quality.")


def _ratings(allow_adult: bool) -> list[str]:
    return ["safe", "suggestive", *(ADULT_RATINGS if allow_adult else ())]


def _media_type(attributes: dict[str, Any]) -> MediaType:
    language = (attributes.get("originalLanguage") or "").lower()
    return LANGUAGE_MEDIA.get(language, LANGUAGE_MEDIA.get(language.split("-", 1)[0], MediaType.MANGA))


def _titles(attributes: dict[str, Any]) -> list[str]:
    """The main title, then every other one in any language (romanised ones included)."""
    values = list((attributes.get("title") or {}).values())
    for entry in attributes.get("altTitles") or []:
        values.extend(entry.values())
    return unique(values)


def _title(attributes: dict[str, Any]) -> str:
    main = attributes.get("title") or {}
    return main.get("en") or next(iter(main.values()), "") or next((v for e in attributes.get("altTitles") or [] for v in e.values()), "")


def _date(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


def parse_chapters(items: list[dict[str, Any]]) -> list[RemoteChapter]:
    """One chapter per language and number, the most complete version of each."""
    best: dict[tuple[str, str], dict[str, Any]] = {}
    for item in items:
        attributes = item.get("attributes") or {}
        number = (attributes.get("chapter") or "").strip()
        language = (attributes.get("translatedLanguage") or "").lower()
        if not item.get("id") or not number or not language or attributes.get("externalUrl") or not attributes.get("pages"):
            continue
        key = (language, number)
        kept = best.get(key)
        rank = (attributes.get("pages") or 0, attributes.get("publishAt") or "")
        if kept is None or rank > ((kept["attributes"].get("pages") or 0), kept["attributes"].get("publishAt") or ""):
            best[key] = item

    def order(key: tuple[str, str]) -> tuple[str, float, str]:
        try:
            return key[0], float(key[1]), key[1]
        except ValueError:
            return key[0], 1e9, key[1]

    chapters: list[RemoteChapter] = []
    for key in sorted(best, key=order):
        item = best[key]
        attributes = item["attributes"]
        group = next(((r.get("attributes") or {}).get("name") for r in item.get("relationships") or [] if r.get("type") == "scanlation_group"), None)
        chapters.append(
            RemoteChapter(
                remote_id=item["id"],
                kind=BookKind.CHAPTER,
                number=key[1],
                volume=(attributes.get("volume") or None),
                title=attributes.get("title") or None,
                language=key[0],
                published_at=_date(attributes.get("publishAt")),
                url=f"https://mangadex.org/chapter/{item['id']}",
                scanlator_or_edition=group,
                format=FileFormat.IMAGES,
                quality={"pages": attributes.get("pages")},
            )
        )
    return chapters


class MangaDexSource(Plugin, SourceProvider):
    manifest = PluginManifest(
        id="mangadex_source",
        name="MangaDex",
        version="1.0.5",
        description="Chapters published on MangaDex: listing, tracking and downloads through its public API.",
        author="Panel",
        homepage="https://mangadex.org",
        license="MIT",
        permissions=(Permission.NETWORK, Permission.FILESYSTEM_WRITE),
        official=True,
        tags=("catalogue", "manga"),
    )
    config_model = MangaDexSourceConfig
    auto_instance = True
    default_priority = 60
    media_types: ClassVar = frozenset({MediaType.MANGA, MediaType.MANHWA, MediaType.MANHUA, MediaType.WEBTOON, MediaType.COMIC})
    supports_download: ClassVar = True
    fixture = SourceFixture(remote_id="a77742b1-befd-49a4-bff5-1ad4e6b0ef7b", title="Chainsaw Man")

    config: MangaDexSourceConfig

    async def setup(self) -> None:
        # MangaDex allows about 5 requests a second per address.
        self.ctx.http.set_rate_limit(4)

    async def _get(self, path: str, params: Any = None) -> dict[str, Any]:
        payload = await self.ctx.http.get_json(f"{API_URL}{path}", params=params)
        if not isinstance(payload, dict):
            raise PluginError("MangaDex returned an invalid payload")
        if payload.get("result") == "error":
            errors = payload.get("errors") or []
            if any(e.get("status") == 404 for e in errors):
                raise NotFoundError("MangaDex does not know this work")
            raise PluginError("MangaDex error: " + "; ".join(str(e.get("detail") or e.get("title")) for e in errors))
        return payload

    # ------------------------------------------------------------------ #
    # Catalogue
    # ------------------------------------------------------------------ #

    def _entry(self, item: dict[str, Any], *, language: str | None = None) -> CatalogEntry:
        attributes = item.get("attributes") or {}
        authors: list[str] = []
        cover = None
        for relation in item.get("relationships") or []:
            relation_attributes = relation.get("attributes") or {}
            if relation.get("type") in ("author", "artist") and relation_attributes.get("name"):
                authors.append(relation_attributes["name"])
            elif relation.get("type") == "cover_art" and relation_attributes.get("fileName"):
                cover = f"{COVER_URL}/{item['id']}/{relation_attributes['fileName']}.256.jpg"
        descriptions = attributes.get("description") or {}
        title = _title(attributes)
        return CatalogEntry(
            remote_id=item["id"],
            title=title,
            alt_titles=[t for t in _titles(attributes) if t != title],
            url=f"{SITE_URL}/{item['id']}",
            cover_url=cover,
            media_type=_media_type(attributes),
            language=language,
            authors=unique(authors),
            status=STATUS_MAP.get(attributes.get("status") or ""),
            summary=clean_description(descriptions.get("en") or next(iter(descriptions.values()), "")) or None,
        )

    async def _works(self, params: list[tuple[str, str]], *, language: str | None = None) -> list[CatalogEntry]:
        base = [
            ("limit", str(SEARCH_RESULTS)), ("includes[]", "author"), ("includes[]", "artist"), ("includes[]", "cover_art"),
            *(("contentRating[]", r) for r in _ratings(self.config.allow_adult)),
        ]  # fmt: skip
        items = (await self._get("/manga", [*base, *params])).get("data") or []
        return [self._entry(item, language=language) for item in items if item.get("id")]

    async def _cached_works(self, key: str, params: list[tuple[str, str]], *, language: str | None = None) -> list[CatalogEntry]:
        cached = await self.ctx.cache.get(key)
        if cached is not None:
            return [CatalogEntry.model_validate(e) for e in cached]
        entries = await self._works(params, language=language)
        await self.ctx.cache.set(key, [e.model_dump(mode="json") for e in entries], ttl_seconds=SEARCH_CACHE_SECONDS)
        return entries

    async def search(self, query: str, *, page: int = 1, filters: dict[str, Any] | None = None) -> CatalogPage:
        language = (filters or {}).get("language")
        params = [("title", query), ("order[relevance]", "desc"), ("offset", str((page - 1) * SEARCH_RESULTS))]
        if language:
            params.append(("availableTranslatedLanguage[]", language))
        entries = await self._cached_works(f"search:v1:{int(self.config.allow_adult)}:{language}:{page}:{query.casefold()}", params, language=language)
        return CatalogPage(entries=entries, page=page, has_next=len(entries) == SEARCH_RESULTS)

    async def browse(self, kind: BrowseKind = BrowseKind.LATEST, *, page: int = 1, filters: dict[str, Any] | None = None) -> CatalogPage:
        language = (filters or {}).get("language")
        params = [(ORDERS.get(kind, ORDERS[BrowseKind.LATEST]), "desc"), ("offset", str((page - 1) * SEARCH_RESULTS))]
        if language:
            params.append(("availableTranslatedLanguage[]", language))
        entries = await self._works(params, language=language)
        return CatalogPage(entries=entries, page=page, has_next=len(entries) == SEARCH_RESULTS)

    async def suggest(self, query: SourceQuery) -> CatalogPage:
        """The work the series' metadata already points at, else the works that carry its titles."""
        if (known := (query.external_ids.get("mangadex_metadata") or query.external_ids.get("mangadex"))) and re.fullmatch(UUID_RE, known):
            item = (await self._get(f"/manga/{known}", [("includes[]", v) for v in ("author", "artist", "cover_art")])).get("data")
            if item and item.get("id"):
                entry = self._entry(item)
                # The series was matched to this very work: whatever its title is, it is known under the series' own.
                entry.alt_titles = unique([*entry.alt_titles, query.title, *query.alt_titles])
                return CatalogPage(entries=[entry])
        entries: dict[str, CatalogEntry] = {}
        for title in unique([query.title, *query.search_titles])[:4]:
            for entry in (await self.search(title)).entries:
                entries.setdefault(entry.remote_id, entry)
        return CatalogPage(entries=list(entries.values()))

    async def resolve_url(self, url: str) -> str | None:
        match = re.search(rf"mangadex\.org/(?:title|manga)/({UUID_RE})", url, re.IGNORECASE)
        return match.group(1).lower() if match else None

    async def get_work(self, remote_id: str) -> RemoteWork:
        self._check(remote_id)
        item = (await self._get(f"/manga/{remote_id}", [("includes[]", v) for v in ("author", "artist", "cover_art")])).get("data")
        if not item:
            raise NotFoundError("MangaDex does not know this work")
        entry = self._entry(item)
        return RemoteWork(**entry.model_dump(), chapters=await self.list_chapters(remote_id))

    @staticmethod
    def _check(remote_id: str) -> None:
        if not re.fullmatch(UUID_RE, remote_id):
            raise NotFoundError(f"Invalid MangaDex id: {remote_id!r}")

    # ------------------------------------------------------------------ #
    # Chapters
    # ------------------------------------------------------------------ #

    async def list_chapters(self, remote_id: str) -> list[RemoteChapter]:
        self._check(remote_id)
        languages = [lang.strip().lower() for lang in self.config.languages if lang.strip()]
        params: list[tuple[str, str]] = [
            ("limit", str(PAGE_SIZE)), ("order[chapter]", "asc"), ("includes[]", "scanlation_group"),
            ("includeExternalUrl", "0"), ("includeEmptyPages", "0"), ("includeFuturePublishAt", "0"),
            *(("translatedLanguage[]", lang) for lang in languages),
            *(("contentRating[]", r) for r in _ratings(self.config.allow_adult)),
        ]  # fmt: skip
        items: list[dict[str, Any]] = []
        total = 0
        while True:
            payload = await self._get(f"/manga/{remote_id}/feed", [*params, ("offset", str(len(items)))])
            batch = payload.get("data") or []
            items += batch
            total = int(payload.get("total") or 0)
            if not batch or len(items) >= min(total, MAX_RESULTS):
                break
        return parse_chapters(items)

    # ------------------------------------------------------------------ #
    # Download
    # ------------------------------------------------------------------ #

    async def download(self, work_id: str, chapter: RemoteChapter, dest_dir: Path, progress: ProgressCallback) -> DownloadResult:
        if not re.fullmatch(UUID_RE, chapter.remote_id):
            raise UnsupportedOperation("Invalid MangaDex chapter")
        server = await self._get(f"/at-home/server/{chapter.remote_id}", [("forcePort443", "true")])
        base = str(server.get("baseUrl") or "").rstrip("/")
        files = server.get("chapter") or {}
        names = files.get("dataSaver" if self.config.data_saver else "data") or []
        if not base or not files.get("hash") or not names:
            raise UnsupportedOperation("MangaDex did not return the pages of this chapter")
        folder = "data-saver" if self.config.data_saver else "data"
        urls = [f"{base}/{folder}/{files['hash']}/{name}" for name in names]
        return await download_images(self.ctx, urls, IMAGE_DOMAINS, dest_dir, progress, api=True)

    async def test(self) -> TestResult:
        try:
            payload = await self._get("/manga", [("limit", "1")])
        except PluginError as exc:
            return TestResult(ok=False, message=str(exc))
        return TestResult(ok=True, message="MangaDex reachable", details={"total": payload.get("total")})
