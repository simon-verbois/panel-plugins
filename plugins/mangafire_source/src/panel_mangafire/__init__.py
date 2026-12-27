"""MangaFire's public catalogue, chapter lists and image reader.

The plugin calls the API of the site. The site's own JavaScript, run by Panel without any permission, signs each request and
decrypts each answer (see ``signer.py``).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar, Literal
from urllib.parse import urlsplit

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
    PluginError,
    PluginManifest,
    ProgressCallback,
    PublicationStatus,
    RemoteChapter,
    RemoteWork,
    SourceFixture,
    SourceProvider,
    TestResult,
    UnsupportedOperation,
)
from panel.sdk.plugin import PluginConfig
from panel.sdk.reader import allowed_url, download_images
from panel.sdk.utils import base_language, clean_description, format_number, unique
from panel.sdk.web import html_text
from pydantic import Field

from panel_mangafire.signer import SiteApi

SITE = "https://mangafire.to"
CACHE_SECONDS = 600
_IMAGE_HOST = re.compile(r"[a-z0-9-]+\.mfcdn\d*\.xyz")
_WORK = re.compile(r"/title/([a-z0-9]+)(?:-[^/]*)?(?:/.*)?")
_CHAPTER = re.compile(r"/title/([a-z0-9]+)(?:-[^/]*)?/chapter/([a-z0-9]+)/?")
_ID = re.compile(r"[a-z0-9]{1,40}")
_SORTS = {BrowseKind.LATEST: "chapter_updated_at", BrowseKind.POPULAR: "follows_total", BrowseKind.NEW: "created_at"}
_TYPES = {"manga": MediaType.MANGA, "manhwa": MediaType.MANHWA, "manhua": MediaType.MANHUA, "comic": MediaType.COMIC}
_NUMBER = re.compile(r"\d+(\.\d+)?")
_STATUSES = {
    "releasing": PublicationStatus.ONGOING,
    "finished": PublicationStatus.ENDED,
    "on hiatus": PublicationStatus.HIATUS,
    "discontinued": PublicationStatus.ABANDONED,
}
#: The site's language filter, by the code Panel uses.
Language = Literal["en", "fr", "es", "es-la", "pt-br", "ja"]
_LANGUAGES: dict[str, str] = {
    "en": "English", "fr": "French", "es": "Spanish", "es-la": "Spanish (LATAM)", "pt-br": "Portuguese (Br)", "ja": "Japanese",
}
_PAGE_SIZE = 30
_CHAPTERS_PER_PAGE = 200


def _match(pattern: re.Pattern[str], url: str) -> re.Match[str] | None:
    if url.startswith("/"):
        return pattern.fullmatch(url)
    if not allowed_url(url, ("mangafire.to",)):
        return None
    return pattern.fullmatch(urlsplit(url).path)


def _cover(item: dict[str, Any]) -> str | None:
    value = (item.get("poster") or {}).get("large")
    return value if isinstance(value, str) and allowed_url(value, ("mfcdn.nl",)) else None


def _number(value: Any) -> str | None:
    return format_number(str(value)) if isinstance(value, (int, float, str)) and _NUMBER.fullmatch(str(value)) else None


def _entry(item: dict[str, Any]) -> CatalogEntry | None:
    work_id, title = str(item.get("id") or ""), item.get("title")
    if not _ID.fullmatch(work_id) or not title:
        return None
    return CatalogEntry(
        remote_id=work_id, title=title, url=f"{SITE}/title/{work_id}", cover_url=_cover(item),
        media_type=_TYPES.get(item.get("type") or ""),
    )


def _chapters(rows: list[dict[str, Any]], work_id: str) -> list[RemoteChapter]:
    chapters: dict[tuple[str, str], RemoteChapter] = {}
    for row in rows:
        chapter_id, number = str(row.get("id") or ""), _number(row.get("number"))
        language = row.get("language")
        if not _ID.fullmatch(chapter_id) or number is None or language not in _LANGUAGES:
            continue
        # Several versions of a chapter may be listed: the official one, else the first.
        if (language, number) in chapters and row.get("type") != "official":
            continue
        published = row.get("created_at")
        chapters[language, number] = RemoteChapter(
            remote_id=chapter_id, kind=BookKind.CHAPTER, number=number, title=row.get("name") or None,
            volume=_number(row["volume"]) if row.get("volume") else None, language=language,
            published_at=datetime.fromtimestamp(published, UTC) if isinstance(published, int) else None,
            url=f"{SITE}/title/{work_id}/chapter/{chapter_id}", downloadable=True, format=FileFormat.IMAGES,
        )
    return list(chapters.values())


class MangaFireConfig(PluginConfig):
    languages: list[Language] = Field(
        ["fr", "en"],
        description="Languages of the chapters to list. Panel then keeps those of the languages wanted for each series.",
    )


class MangaFireSource(Plugin, SourceProvider):
    manifest = PluginManifest(
        id="mangafire_source", name="MangaFire", version="1.1.1", author="Panel", homepage=SITE, license="MIT",
        description="MangaFire catalogue, chapter tracking in several languages and imports from its public reader.",
        permissions=(Permission.NETWORK, Permission.FILESYSTEM_WRITE), tags=("catalogue", "en", "fr"),
    )
    config_model = MangaFireConfig
    config: MangaFireConfig
    auto_instance = True
    supports_download: ClassVar = True
    fixture = SourceFixture(remote_id="0w5k", title="Chainsaw Man")
    media_types: ClassVar = frozenset({*_TYPES.values(), MediaType.WEBTOON})
    languages: ClassVar = frozenset(_LANGUAGES)

    async def setup(self) -> None:
        self.ctx.http.set_rate_limit(4)
        self.api = SiteApi(self.ctx, SITE)

    async def teardown(self) -> None:
        await self.api.close()

    async def _catalogue(self, params: dict[str, Any], page: int, filters: dict[str, Any] | None) -> CatalogPage:
        page = max(1, page)
        if (language := base_language((filters or {}).get("language"))) and language not in {base_language(v) for v in self.config.languages}:
            return CatalogPage(entries=[], page=page)
        data = await self.api.get("/titles", {**params, "page": page, "limit": _PAGE_SIZE})
        entries = [entry for item in data["data"] if (entry := _entry(item))]
        return CatalogPage(entries=entries, page=page, has_next=bool(data["meta"].get("has_more")))

    async def test(self) -> TestResult:
        page = await self.browse()
        return TestResult(ok=bool(page.entries), message=f"{len(page.entries)} titles found")

    async def search(self, query: str, *, page: int = 1, filters: dict[str, Any] | None = None) -> CatalogPage:
        if not query.strip():
            return CatalogPage(entries=[], page=page)
        return await self._catalogue({"keyword": query.strip(), "order": {"relevance": "desc"}}, page, filters)

    async def browse(
        self, kind: BrowseKind = BrowseKind.LATEST, *, page: int = 1, filters: dict[str, Any] | None = None
    ) -> CatalogPage:
        return await self._catalogue({"order": {_SORTS[kind]: "desc"}}, page, filters)

    async def resolve_url(self, url: str) -> str | None:
        return match[1] if url.startswith("https://") and (match := _match(_WORK, url)) else None

    async def get_work(self, remote_id: str) -> RemoteWork:
        if not _ID.fullmatch(remote_id):
            raise NotFoundError("Invalid MangaFire series ID")
        languages = list(dict.fromkeys(self.config.languages))
        key = f"work:v2:{remote_id}:{','.join(languages)}"
        if (cached := await self.ctx.cache.get(key)) is not None:
            return RemoteWork.model_validate(cached)
        item = (await self.api.get(f"/titles/{remote_id}"))["data"]
        entry = _entry(item)
        if entry is None:
            raise PluginError("MangaFire did not describe this series.")
        rows: list[dict[str, Any]] = []
        for language in languages:
            if language not in (item.get("languages") or []):
                continue
            for page in range(1, 100):
                data = await self.api.get(f"/titles/{remote_id}/chapters", {"language": language, "page": page, "limit": _CHAPTERS_PER_PAGE})
                rows += data["data"]
                if not data["meta"].get("has_more"):
                    break
            else:
                raise PluginError("MangaFire lists too many chapters for this series.")
        work = RemoteWork(
            **entry.model_dump(exclude={"alt_titles", "authors", "genres", "summary", "status"}),
            alt_titles=unique(title.strip() for title in item.get("alt_titles") or [] if title.strip()),
            authors=unique(person["name"] for person in [*(item.get("authors") or []), *(item.get("artists") or [])]),
            genres=unique(genre["name"] for genre in [*(item.get("genres") or []), *(item.get("demographics") or [])]),
            summary=clean_description(html_text(item.get("synopsis_html"))) or None,
            status=_STATUSES.get(str(item.get("status") or "").replace("_", " ")),
            chapters=_chapters(rows, remote_id),
        )
        await self.ctx.cache.set(key, work.model_dump(mode="json"), ttl_seconds=CACHE_SECONDS)
        return work

    async def list_chapters(self, remote_id: str) -> list[RemoteChapter]:
        return (await self.get_work(remote_id)).chapters

    async def download(
        self, work_id: str, chapter: RemoteChapter, dest_dir: Path, progress: ProgressCallback
    ) -> DownloadResult:
        if not _ID.fullmatch(work_id) or not _ID.fullmatch(chapter.remote_id):
            raise UnsupportedOperation("Invalid MangaFire chapter")
        data = (await self.api.get(f"/chapters/{chapter.remote_id}"))["data"]
        urls = [page.get("url") or "" for page in (data.get("pages") or {}).get("items") or []]
        if not urls or any(not _IMAGE_HOST.fullmatch(urlsplit(url).hostname or "") for url in urls):
            raise PluginError("MangaFire did not list the pages of this chapter.")
        hosts = tuple({urlsplit(url).hostname or "" for url in urls})
        return await download_images(self.ctx, urls, hosts, dest_dir, progress, referer=f"{SITE}/")
