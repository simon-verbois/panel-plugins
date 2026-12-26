"""Atsumaru's public comic catalogue, chapter feeds and image reader."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import urljoin, urlsplit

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
    SourceProvider,
    SourceQuery,
    TestResult,
    UnsupportedOperation,
)
from panel.sdk.reader import ANONYMOUS, allowed_url, download_images
from panel.sdk.utils import base_language, clean_description, format_number, unique
from panel.sdk.web import ChallengeSolverConfig, WebSession, solved_json
from pydantic import Field, field_validator

SITE = "https://atsu.moe"
CDN = "https://cdn.atsu.moe"
_ID = re.compile(r"[a-zA-Z0-9_-]{1,80}")
_WORK_PATH = re.compile(r"/(?:manga/([^/]+)|read/([^/]+)/[^/]+)/?")
_VOLUME_TITLE = re.compile(r"(?:vol\.?|volume)\s+(\d+(?:\.\d+)?)(?:\s*[:–—-].*)?", re.I)
_PAGE_SIZE = 25
_BROWSE = {BrowseKind.LATEST: "hotUpdates", BrowseKind.POPULAR: "popular", BrowseKind.NEW: "recentlyAdded"}
_TYPES = {"Manga": MediaType.MANGA, "Manhwa": MediaType.MANHWA, "Manhua": MediaType.MANHUA, "OEL": MediaType.COMIC}
_STATUSES = {
    "Ongoing": PublicationStatus.ONGOING,
    "Completed": PublicationStatus.ENDED,
    "Hiatus": PublicationStatus.HIATUS,
    "Cancelled": PublicationStatus.ABANDONED,
}
_XKCD = "_cdV"  # Randall Munroe, CC BY-NC 2.5. https://xkcd.com/license.html
_XKCD_CREDIT = "xkcd by Randall Munroe (https://xkcd.com/), CC BY-NC 2.5 (https://xkcd.com/license.html)."


def _work_id(value: str) -> str | None:
    if not allowed_url(value, ("atsu.moe",)):
        return None
    parts = urlsplit(value)
    if parts.hostname != "atsu.moe" or not (match := _WORK_PATH.fullmatch(parts.path)):
        return None
    identifier = match[1] or match[2]
    return identifier if _ID.fullmatch(identifier) else None


class AtsumaruConfig(ChallengeSolverConfig):
    """Keep downloads scoped to works the library can acquire."""

    authorized_works: list[str] = Field(
        default_factory=lambda: [_XKCD],
        description="Atsumaru series IDs or links for works you have permission to download. "
        "The default is xkcd for noncommercial use with attribution.",
    )

    @field_validator("authorized_works")
    @classmethod
    def normalize_work_ids(cls, values: list[str]) -> list[str]:
        """Store canonical IDs for pasted series or reader links."""
        ids = []
        for value in values:
            value = value.strip()
            identifier = _work_id(value) or value
            if not _ID.fullmatch(identifier):
                raise ValueError(f"Invalid Atsumaru series ID or link: {value}")
            ids.append(identifier)
        return list(dict.fromkeys(ids))


def _image_url(value: Any, *, pages: bool = False) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        url = urljoin(CDN + "/", value)
    except ValueError:
        return None
    if not allowed_url(url, ("cdn.atsu.moe",)) or urlsplit(url).hostname != "cdn.atsu.moe":
        return None
    if pages and not urlsplit(url).path.startswith("/static/pages/"):
        return None
    return url


def _names(values: list[Any]) -> list[str]:
    return unique(value.get("name") if isinstance(value, dict) else value for value in values)


def _entry(item: dict[str, Any]) -> CatalogEntry | None:
    identifier, title = item.get("id"), item.get("englishTitle") or item.get("title")
    if not isinstance(identifier, str) or not _ID.fullmatch(identifier) or not title or item.get("medium") != "Comic":
        return None
    poster = item.get("poster")
    if isinstance(poster, dict):
        poster = poster.get("mediumImage") or poster.get("image")
    summary = clean_description(item.get("synopsis")) or None
    authors = _names(item.get("authors") or [])
    if identifier == _XKCD:
        authors = unique(["Randall Munroe", *authors])
        summary = " ".join(part for part in (_XKCD_CREDIT, summary) if part)
    return CatalogEntry(
        remote_id=identifier, title=title, url=f"{SITE}/manga/{identifier}",
        alt_titles=unique([item.get("title"), *(item.get("otherNames") or [])]),
        media_type=_TYPES.get(item.get("type"), MediaType.COMIC), language="en",
        authors=authors, genres=_names(item.get("genres") or []),
        status=_STATUSES.get(item.get("status")), summary=summary,
        cover_url=_image_url(item.get("posterMedium") or item.get("mediumImage") or poster or item.get("image")),
    )


def _volume_ranges(items: list[dict[str, Any]]) -> list[tuple[str, float, float]]:
    ranges = []
    for item in items:
        first, last, number = item.get("firstChapter"), item.get("lastChapter"), item.get("number")
        # A partial boundary only identifies the chapter explicitly assigned to this volume.
        first = first if first is not None else last
        last = last if last is not None else first
        if all(isinstance(value, (int, float)) for value in (number, first, last)) and first <= last:
            ranges.append((format_number(str(number)), first, int(last) + 1))
    return ranges


def _release(
    item: dict[str, Any], work_id: str, groups: dict[str, str], volumes: list[tuple[str, float, float]], *, authorized: bool,
) -> RemoteChapter | None:
    identifier, number = item.get("id"), item.get("number")
    if not isinstance(identifier, str) or not _ID.fullmatch(identifier) or not isinstance(number, (int, float)):
        return None
    title = item.get("title") or None
    is_volume = _VOLUME_TITLE.fullmatch(title.strip()) if title else None
    chapter_number = format_number(str(number))
    matching = {volume for volume, first, end in volumes if first <= number < end}
    volume_number = format_number(is_volume[1]) if is_volume else next(iter(matching)) if len(matching) == 1 else None
    created = item.get("createdAt")
    page_count = item.get("pageCount")
    downloadable = authorized and not (item.get("locked") or item.get("isLocked")) and isinstance(page_count, int) and page_count > 0
    return RemoteChapter(
        remote_id=identifier, title=title, kind=BookKind.VOLUME if is_volume else BookKind.CHAPTER,
        number=volume_number if is_volume else chapter_number, volume=volume_number, language="en",
        url=f"{SITE}/read/{work_id}/{identifier}", downloadable=downloadable,
        published_at=datetime.fromtimestamp(created / 1000, UTC) if isinstance(created, (int, float)) else None,
        format=FileFormat.IMAGES if downloadable else None,
        scanlator_or_edition=groups.get(item.get("scanlationMangaId")),
        quality={"pages": page_count} if downloadable else {},
    )


class AtsumaruSource(Plugin, SourceProvider):
    """List English comic releases and import eligible public reader pages."""

    manifest = PluginManifest(
        id="atsumaru_source", name="Atsumaru", version="1.0.1", author="Panel", homepage=SITE, license="MIT",
        description="English comic catalogue, chapter and volume tracking, and imports for authorized works.",
        permissions=(Permission.NETWORK, Permission.FILESYSTEM_WRITE), tags=("catalogue", "en"),
    )
    config_model = AtsumaruConfig
    config: AtsumaruConfig
    auto_instance = True
    supports_download: ClassVar = True
    media_types: ClassVar = frozenset({*_TYPES.values(), MediaType.WEBTOON})
    languages: ClassVar = frozenset({"en"})

    async def setup(self) -> None:
        """Pace anonymous requests across source instances."""
        self.ctx.http.set_rate_limit(2)
        self.web = WebSession(self.ctx, self.config)

    async def _get(self, path: str, params: dict[str, str | int]) -> dict[str, Any]:
        headers = {**ANONYMOUS, **await self.web.clearance_headers()}
        response = await self.ctx.http.get(SITE + path, params=params, headers=headers, follow_redirects=False, raise_for_status=False)
        try:
            if self.web.blocked(response.status_code, response.text):
                # Cloudflare challenge: FlareSolverr (when configured) loads the API URL in a browser.
                data = solved_json(await self.web.solve(SITE + path, params=params))
            else:
                data = response.json() if response.is_success else None
        except ValueError as exc:
            raise PluginError("Atsumaru returned invalid catalogue or reader data.") from exc
        if not isinstance(data, dict):
            raise PluginError("Atsumaru did not return public catalogue or reader data.", status_code=response.status_code)
        return data

    async def test(self) -> TestResult:
        """Check that the public comic catalogue is available."""
        page = await self.browse()
        return TestResult(ok=bool(page.entries), message=f"{len(page.entries)} comics found")

    async def search(self, query: str, *, page: int = 1, filters: dict[str, Any] | None = None) -> CatalogPage:
        """Search the public comic index by title, alias or author."""
        page = max(1, page)
        if not query.strip() or base_language((filters or {}).get("language")) not in (None, "en"):
            return CatalogPage(entries=[], page=page)
        data = await self._get("/collections/manga/documents/search", {
            "q": query.strip(), "query_by": "title,otherNames,authors", "filter_by": "medium:=Comic",
            "page": page, "per_page": _PAGE_SIZE,
        })
        entries = [entry for hit in data["hits"] if (entry := _entry(hit["document"]))]
        return CatalogPage(entries=entries, page=page, has_next=page * _PAGE_SIZE < data["found"])

    async def suggest(self, query: SourceQuery) -> CatalogPage:
        """Suggest titles eligible for acquisition by this instance."""
        result = await self.search(query.title, filters={"language": query.language} if query.language else None)
        return CatalogPage(entries=[entry for entry in result.entries if entry.remote_id in self.config.authorized_works])

    async def browse(
        self, kind: BrowseKind = BrowseKind.LATEST, *, page: int = 1, filters: dict[str, Any] | None = None
    ) -> CatalogPage:
        """Browse public updates, popular comics or recently added titles."""
        page = max(1, page)
        if base_language((filters or {}).get("language")) not in (None, "en"):
            return CatalogPage(entries=[], page=page)
        data = await self._get(f"/api/home2/{_BROWSE[kind]}", {
            "mediums": "Comic", "offset": (page - 1) * _PAGE_SIZE, "limit": _PAGE_SIZE,
        })
        entries = [entry for item in data["items"] if (entry := _entry(item))]
        return CatalogPage(entries=entries, page=page, has_next=len(data["items"]) == _PAGE_SIZE)

    async def resolve_url(self, url: str) -> str | None:
        """Resolve public series and reader links to a comic ID."""
        return _work_id(url)

    async def get_work(self, remote_id: str) -> RemoteWork:
        """Fetch all public releases and attach the published volume ranges."""
        if not _ID.fullmatch(remote_id):
            raise NotFoundError("Invalid Atsumaru series ID")
        authorized = remote_id in self.config.authorized_works
        key = f"work:v1:{remote_id}:{authorized}"
        if (cached := await self.ctx.cache.get(key)) is not None:
            return RemoteWork.model_validate(cached)
        data = (await self._get("/api/manga/page", {"id": remote_id})).get("mangaPage")
        if not isinstance(data, dict) or data.get("id") != remote_id or not (entry := _entry(data)):
            raise NotFoundError("Atsumaru comic not found")
        chapters = data.get("chapters") or []
        if data.get("hasMoreChapters"):
            chapters = (await self._get("/api/manga/allChapters", {"mangaId": remote_id}))["chapters"]
        volumes = []
        if data.get("hasVolumes"):
            volumes = _volume_ranges((await self._get("/api/volumes", {"mangaId": remote_id}))["volumes"])
        groups = {item["id"]: item["name"] for item in data.get("scanlators") or []}
        locked_ids = {item.get("id") if isinstance(item, dict) else item for item in data.get("lockedChapters") or []}
        releases = {
            release.remote_id: release for item in chapters
            if item.get("id") not in locked_ids and (release := _release(item, remote_id, groups, volumes, authorized=authorized))
        }
        work = RemoteWork(**entry.model_dump(), chapters=list(releases.values()))
        await self.ctx.cache.set(key, work.model_dump(mode="json"), ttl_seconds=300)
        return work

    async def list_chapters(self, remote_id: str) -> list[RemoteChapter]:
        """Return individual chapters and any complete volumes listed by the source."""
        return (await self.get_work(remote_id)).chapters

    async def download(
        self, work_id: str, chapter: RemoteChapter, dest_dir: Path, progress: ProgressCallback,
    ) -> DownloadResult:
        """Download a complete ordered image release from the public reader."""
        if work_id not in self.config.authorized_works:
            raise UnsupportedOperation("This work is outside this Atsumaru instance's authorized downloads.")
        release = next((item for item in await self.list_chapters(work_id) if item.remote_id == chapter.remote_id), None)
        if release is None or not release.downloadable:
            raise UnsupportedOperation("Atsumaru did not list this release as a public comic.")
        data = (await self._get("/api/read/chapter", {"mangaId": work_id, "chapterId": release.remote_id})).get("readChapter")
        if not isinstance(data, dict) or data.get("id") != release.remote_id or data.get("locked") or data.get("isLocked"):
            raise UnsupportedOperation("Atsumaru did not return the requested public reader.")
        pages = data.get("pages")
        if not isinstance(pages, list) or not pages or len(pages) != release.quality["pages"]:
            raise UnsupportedOperation("Atsumaru did not return a complete page list.")
        numbered: dict[int, str] = {}
        for page in pages:
            index = page.get("number") if isinstance(page, dict) else None
            if not isinstance(index, int) or index in numbered or not (url := _image_url(page.get("image"), pages=True)):
                raise UnsupportedOperation("Atsumaru returned an invalid reader page.")
            numbered[index] = url
        indices = sorted(numbered)
        if indices[0] not in (0, 1) or indices[-1] - indices[0] != len(indices) - 1:
            raise UnsupportedOperation("Atsumaru returned a page list with missing pages.")
        return await download_images(
            self.ctx.http, [numbered[index] for index in indices], ("cdn.atsu.moe",), dest_dir, progress,
            redirect_allowed=lambda url: _image_url(url, pages=True) is not None,
        )
