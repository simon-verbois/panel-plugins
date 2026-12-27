"""MangaDot's anonymous catalogue and reader."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime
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
    SourceFixture,
    SourceProvider,
    TestResult,
    UnsupportedOperation,
)
from panel.sdk.reader import allowed_url, download_images, public_request
from panel.sdk.utils import clean_description, format_number, unique

SITE = "https://mangadot.net"
DOMAINS = ("mangadot.net",)
WORK_PATH = re.compile(r"/manga/([0-9]+)/?")
RELEASE_ID = re.compile(r"(chapter|upload|volume):([0-9]+)")
STATUS = {"Ongoing": PublicationStatus.ONGOING, "Completed": PublicationStatus.ENDED, "Hiatus": PublicationStatus.HIATUS}
BROWSE_SECTIONS = {BrowseKind.LATEST: "latest-updates", BrowseKind.POPULAR: "most-tracked", BrowseKind.NEW: "recently-added"}
MEDIA = {"JP": MediaType.MANGA, "KR": MediaType.MANHWA, "CN": MediaType.MANHUA, "TW": MediaType.MANHUA}


def identifier(value: Any) -> str | None:
    candidate = str(value)
    return candidate if re.fullmatch(r"[0-9]+", candidate) else None


def image_url(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        try:
            url = urljoin(SITE + "/", value)
            return url if allowed_url(url, DOMAINS) else None
        except ValueError:
            pass
    return None


def entry(row: dict[str, Any]) -> CatalogEntry | None:
    work_id = identifier(row.get("id"))
    title = row.get("title")
    if not work_id or not isinstance(title, str) or not title.strip():
        return None
    return CatalogEntry(
        remote_id=work_id, title=title, url=f"{SITE}/manga/{work_id}",
        alt_titles=unique([row.get("title_romanized"), row.get("title_native")]),
        cover_url=image_url(row.get("photo")),
        media_type=MEDIA.get(row.get("country_of_origin")),
        status=STATUS.get(row.get("status")),
        summary=clean_description(row.get("description")) or None,
    )


def field_indices(table: list, index: int) -> dict[str, int]:
    return {table[int(key[1:])]: value for key, value in table[index].items()}


def record(table: list, index: int) -> dict:
    return {key: table[value] if value >= 0 else None for key, value in field_indices(table, index).items()}


def route_record(table: list, *path: str) -> dict[str, int]:
    index = 0
    for name in path:
        index = field_indices(table, index)[name]
    return field_indices(table, index)


def work_details(table: list) -> dict:
    try:
        index = route_record(table, "pages/MangaDetailPage", "data", "mangaData")["manga"]
        return record(table, index)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
        raise PluginError("MangaDot returned invalid series details") from exc


def reader_url(kind: str, release_id: str) -> str:
    query = {"chapter": "", "upload": "?source=user", "volume": "?source=user&mode=volume"}
    return f"{SITE}/chapter/{release_id}{query[kind]}"


def release(row: dict[str, Any], *, volume: bool) -> RemoteChapter | None:
    release_id = identifier(row.get("id"))
    if release_id is None:
        return None
    volume_number = row.get("volume_number")
    number = volume_number if volume else row.get("chapter_number")
    if volume and number is None:
        return None
    kind = "volume" if volume else "upload" if row.get("source") == "user" or row.get("uploader_username") else "chapter"
    date = row.get("date_added")
    try:
        published_at = datetime.fromisoformat(date) if date else None
    except (TypeError, ValueError):
        published_at = None
    pages = row.get("page_count")
    return RemoteChapter(
        remote_id=f"{kind}:{release_id}",
        kind=BookKind.VOLUME if volume else BookKind.CHAPTER,
        number=format_number(str(number)) if number is not None else None,
        volume=format_number(str(volume_number)) if volume_number is not None else None,
        title=row.get("chapter_title") or None,
        language=row.get("language") or None,
        published_at=published_at,
        url=reader_url(kind, release_id),
        downloadable=pages != 0,
        scanlator_or_edition=row.get("group_name") or row.get("scanlator_name"),
        format=FileFormat.IMAGES,
        quality={"pages": pages} if isinstance(pages, int) and pages > 0 else {},
    )


class MangaDotSource(Plugin, SourceProvider):
    manifest = PluginManifest(
        id="mangadot_source", name="MangaDot", version="1.0.0",
        description="MangaDot catalogue, chapters and standalone volumes.",
        author="Panel", homepage=SITE, license="MIT", icon="book-open",
        permissions=(Permission.NETWORK, Permission.FILESYSTEM_WRITE), tags=("catalogue",),
    )
    auto_instance = True
    supports_download: ClassVar = True
    fixture = SourceFixture(remote_id="123", title="Witch Hat Atelier", language="en")
    media_types: ClassVar = frozenset(MEDIA.values())
    image_referer: ClassVar = SITE + "/"
    image_hosts: ClassVar = DOMAINS

    async def setup(self) -> None:
        self.ctx.http.set_rate_limit(2)

    async def _json(
        self, path: str, expected: type, *, params: dict | None = None, referer: str = SITE + "/",
    ) -> Any:
        response = await public_request(self.ctx, SITE + path, params=params, headers={
            "Accept": "application/json",
            "Referer": referer,
        })
        try:
            data = response.json()
        except ValueError as exc:
            raise PluginError("MangaDot returned invalid public catalogue or reader data") from exc
        if not isinstance(data, expected):
            raise PluginError("MangaDot returned unexpected public catalogue or reader data")
        return data

    async def test(self) -> TestResult:
        data = await self._json("/api/manga/section", dict, params={"id": "latest_updates", "adult": "0", "limit": 1})
        return TestResult(ok=bool(data.get("items")), message="MangaDot public catalogue")

    async def search(self, query: str, *, page: int = 1, filters: dict[str, Any] | None = None) -> CatalogPage:
        page = max(1, page)
        params: dict[str, Any] = {"search": query.strip(), "limit": 28, "adult": "0"}
        seen_cursors: set[str] = set()
        for current in range(1, page + 1):
            data = await self._json("/api/search", dict, params=params, referer=SITE + "/search")
            rows = data.get("manga_list")
            if not isinstance(rows, list):
                raise PluginError("MangaDot search returned no result list")
            pagination = data.get("pagination") or {}
            cursor = pagination.get("next_cursor")
            has_next = isinstance(cursor, str) and bool(cursor) and cursor not in seen_cursors
            if current == page:
                entries = [item for row in rows if isinstance(row, dict) and (item := entry(row))]
                return CatalogPage(entries=entries, page=page, has_next=has_next)
            if not has_next:
                break
            seen_cursors.add(cursor)
            params["cursor"] = cursor
        return CatalogPage(entries=[], page=page)

    async def browse(
        self, kind: BrowseKind = BrowseKind.LATEST, *, page: int = 1, filters: dict[str, Any] | None = None,
    ) -> CatalogPage:
        page = max(1, page)
        path = f"/view-all/{BROWSE_SECTIONS[kind]}"
        table = await self._json(
            f"{path}.data", list,
            params={"page": page, "adult": "0", "_routes": "pages/ViewAllPage"},
            referer=SITE + path,
        )
        try:
            listing = route_record(table, "pages/ViewAllPage", "data", "data")
            entries = [item for index in table[listing["manga_list"]] if (item := entry(record(table, index)))]
            pagination = record(table, listing["pagination"])
            return CatalogPage(entries=entries, page=page, has_next=page < pagination["total_pages"])
        except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
            raise PluginError("MangaDot returned an invalid catalogue listing") from exc

    async def resolve_url(self, url: str) -> str | None:
        if allowed_url(url, DOMAINS) and (match := WORK_PATH.fullmatch(urlsplit(url).path)):
            return match[1]
        return None

    async def get_work(self, remote_id: str) -> RemoteWork:
        if not identifier(remote_id):
            raise NotFoundError("Invalid MangaDot series ID")
        table = await self._json(
            f"/manga/{remote_id}.data", list, params={"_routes": "pages/MangaDetailPage"},
            referer=f"{SITE}/manga/{remote_id}",
        )
        item = entry(work_details(table))
        if item is None or item.remote_id != remote_id:
            raise NotFoundError("MangaDot series was not found")
        return RemoteWork(**item.model_dump(), chapters=await self.list_chapters(remote_id))

    async def list_chapters(self, remote_id: str) -> list[RemoteChapter]:
        if not identifier(remote_id):
            raise NotFoundError("Invalid MangaDot series ID")
        path = f"/api/manga/{remote_id}"
        referer = f"{SITE}/manga/{remote_id}"
        chapters, volumes = await asyncio.gather(
            self._json(f"{path}/chapters/list", list, referer=referer),
            self._json(f"{path}/volumes", list, referer=referer),
        )
        return [
            item
            for rows, volume in ((chapters, False), (volumes, True))
            for row in rows
            if isinstance(row, dict) and (item := release(row, volume=volume))
        ]

    async def download(self, work_id: str, chapter: RemoteChapter, dest_dir: Path, progress: ProgressCallback) -> DownloadResult:
        match = RELEASE_ID.fullmatch(chapter.remote_id)
        if not match or not identifier(work_id) or not chapter.downloadable:
            raise UnsupportedOperation("Invalid or unavailable MangaDot release")
        kind, release_id = match.groups()
        referer = reader_url(kind, release_id)
        endpoint = "chapters" if kind == "chapter" else "uploads"
        data = await self._json(f"/api/{endpoint}/{release_id}/images", dict, referer=referer)
        manga, reading = data.get("manga"), data.get("chapter")
        if (
            not isinstance(manga, dict) or identifier(manga.get("id")) != work_id
            or not isinstance(reading, dict) or identifier(reading.get("id")) != release_id
        ):
            raise UnsupportedOperation("MangaDot returned a different release")
        images = data.get("images")
        if not isinstance(images, list) or not images:
            raise UnsupportedOperation("MangaDot returned no public pages")
        urls = []
        for image in images:
            url = image_url(image.get("url")) if isinstance(image, dict) else None
            if not url:
                raise UnsupportedOperation("MangaDot returned an invalid reader page")
            urls.append(url)
        return await download_images(self.ctx, urls, DOMAINS, dest_dir, progress, referer=referer)
