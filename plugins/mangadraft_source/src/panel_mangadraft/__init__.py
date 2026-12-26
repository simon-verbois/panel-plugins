"""MangaDraft (mangadraft.com): French independent manga, BD, webtoons and novels.

Catalogue and release tracking through the JSON endpoints the site itself uses:

* ``/api/search/project?value=`` — search;
* ``/api/project/{id}`` — project details (genres, status, language, reading direction);
* ``/api/project/{id}/categories`` — the table of contents: ``TOME`` / ``ROOT`` volumes
  containing ``CHAPTER`` entries, with publication dates.

Public image chapters can be imported from the web reader.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import urljoin, urlparse

from panel.sdk import (
    BookKind,
    CatalogEntry,
    CatalogPage,
    DownloadResult,
    FileFormat,
    MediaType,
    NotFoundError,
    Permission,
    Plugin,
    PluginManifest,
    ProgressCallback,
    PublicationStatus,
    RemoteChapter,
    RemoteWork,
    SourceProvider,
    TestResult,
    UnsupportedOperation,
)
from panel.sdk.reader import ANONYMOUS, allowed_url, download_images
from panel.sdk.utils import clean_description
from panel.sdk.web import BROWSER_UA, ChallengeSolverConfig, WebSession, find
from pydantic import Field

SITE = "https://www.mangadraft.com"
LANGUAGE_IDS = {1: "en", 2: "es", 3: "fr", 4: "pt", 5: "it", 6: "de"}
TYPES = {
    "manga": MediaType.MANGA,
    "bande dessinée": MediaType.BD,
    "bd": MediaType.BD,
    "comics": MediaType.COMIC,
    "webtoon": MediaType.WEBTOON,
    "roman": MediaType.NOVEL,
    "nolovel": MediaType.NOVEL,
    "novel": MediaType.NOVEL,
}
_PROJECT_URL = re.compile(r"mangadraft\.com/(?:manga|bd|comics|webtoon|nolovel|magazine|novel)/([a-z0-9._-]+)", re.I)


class Config(ChallengeSolverConfig):
    include_mature: bool = Field(False, description="Include projects reserved to adults")


def _status(label: str | None) -> PublicationStatus | None:
    text = (label or "").lower()
    if "termin" in text or "fini" in text:
        return PublicationStatus.ENDED
    if "pause" in text:
        return PublicationStatus.HIATUS
    if "abandon" in text:
        return PublicationStatus.ABANDONED
    if "cours" in text:
        return PublicationStatus.ONGOING
    return None


def _date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def media_type(project: dict[str, Any]) -> MediaType:
    for key in ("project_type", "genres_label", "catalog_type", "type"):
        value = str(project.get(key) or "").lower()
        if value in TYPES:
            return TYPES[value]
    url = str(project.get("url") or "")
    for segment, kind in (("/bd/", MediaType.BD), ("/manga/", MediaType.MANGA), ("/nolovel/", MediaType.NOVEL), ("/webtoon/", MediaType.WEBTOON)):
        if segment in url:
            return kind
    return MediaType.MANGA


def entry(project: dict[str, Any]) -> CatalogEntry:
    return CatalogEntry(
        remote_id=str(project["id"]),
        title=project.get("name") or project.get("slug") or str(project["id"]),
        url=project.get("url"),
        cover_url=project.get("avatar"),
        media_type=media_type(project),
        language=LANGUAGE_IDS.get(project.get("language_id") or project.get("language")),
    )


def _is_public(category: dict[str, Any]) -> bool:
    return (
        category.get("is_free") is True
        and not any(category.get(key) for key in ("is_private", "ad_unlock", "patreon_only", "patreon_tier_id", "video"))
        and all(str(category.get(key, 0)) == "0" for key in ("price", "price_credit"))
    )


def build_chapters(categories: list[dict[str, Any]], language: str | None, project_url: str | None) -> list[RemoteChapter]:
    """Flatten the table of contents into numbered chapters (volumes when there are no chapters)."""
    published = [c for c in categories if c.get("published", 1) and not c.get("is_private")]
    by_parent: dict[Any, list[dict[str, Any]]] = {}
    for category in published:
        by_parent.setdefault(category.get("parent_id"), []).append(category)
    roots = sorted(by_parent.get(None, []), key=lambda c: c.get("order") or 0)
    chapters: list[RemoteChapter] = []
    number = 0
    volume_index = 0
    for root in roots:
        children = sorted(by_parent.get(root["id"], []), key=lambda c: c.get("order") or 0)
        if root.get("type") == "TOME":
            volume_index += 1
        if not children:
            volume_index_value = str(volume_index) if root.get("type") == "TOME" else None
            chapters.append(
                RemoteChapter(
                    remote_id=str(root["id"]),
                    kind=BookKind.VOLUME if root.get("type") == "TOME" else BookKind.CHAPTER,
                    number=volume_index_value or str(len(chapters) + 1),
                    volume=volume_index_value,
                    title=root.get("name"),
                    language=language,
                    published_at=_date(root.get("published_at")),
                    url=project_url,
                    downloadable=_is_public(root),
                    format=FileFormat.IMAGES if _is_public(root) else None,
                    quality={"pages": root.get("nb_pages"), "free": bool(root.get("is_free", True))},
                )
            )
            continue
        for child in children:
            number += 1
            chapters.append(
                RemoteChapter(
                    remote_id=str(child["id"]),
                    kind=BookKind.CHAPTER,
                    number=str(number),
                    volume=str(volume_index) if root.get("type") == "TOME" else None,
                    title=child.get("name"),
                    language=language,
                    published_at=_date(child.get("published_at")),
                    url=project_url,
                    downloadable=_is_public(child),
                    format=FileFormat.IMAGES if _is_public(child) else None,
                    quality={"pages": child.get("nb_pages"), "free": bool(child.get("is_free", True))},
                )
            )
    return chapters


class MangaDraftSource(Plugin, SourceProvider):
    manifest = PluginManifest(
        id="mangadraft_source",
        name="MangaDraft",
        version="1.0.1",
        description="MangaDraft catalogue, release tracking and public image chapters.",
        author="Panel",
        homepage="https://www.mangadraft.com/",
        license="MIT",
        permissions=(Permission.NETWORK, Permission.FILESYSTEM_WRITE),
        tags=("catalogue", "fr", "independent"),
    )
    config_model = Config
    auto_instance = True
    media_types: ClassVar = frozenset({MediaType.MANGA, MediaType.BD, MediaType.COMIC, MediaType.WEBTOON, MediaType.NOVEL})
    languages: ClassVar = frozenset({"fr", "en"})
    supports_download: ClassVar = True
    supports_browse: ClassVar = False

    config: Config

    async def setup(self) -> None:
        self.ctx.http.set_rate_limit(2)
        self.web = WebSession(self.ctx, self.config)

    async def _api(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return await self.ctx.http.get_json(
            f"{SITE}{path}", params=params, headers={"User-Agent": BROWSER_UA, "Accept": "application/json", "X-Requested-With": "XMLHttpRequest"}
        )

    async def test(self) -> TestResult:
        page = await self.search("a")
        return TestResult(ok=True, message=f"{len(page.entries)} projects found")

    async def search(self, query: str, *, page: int = 1, filters: dict[str, Any] | None = None) -> CatalogPage:
        data = await self._api("/api/search/project", {"value": query})
        projects = data.get("data") if isinstance(data, dict) else data
        return CatalogPage(entries=[entry(p) for p in projects or [] if p.get("id")], page=1, has_next=False)

    async def resolve_url(self, url: str) -> str | None:
        if "mangadraft.com" not in urlparse(url).netloc:
            return None
        if not _PROJECT_URL.search(url):
            return None
        page = await self.web.get(url)
        raw = find(r"window\.project = (\{.*?\});\s*\n", page)
        if not raw:
            return None
        return str(json.loads(raw)["id"])

    async def get_work(self, remote_id: str) -> RemoteWork:
        data = await self._api(f"/api/project/{remote_id}", {"with": "genres"})
        project = data.get("data") if isinstance(data, dict) else None
        if not project:
            raise NotFoundError(f"MangaDraft project {remote_id} not found")
        if project.get("min_age", 0) >= 18 and not self.config.include_mature:
            raise NotFoundError("This project is reserved to adults (enable 'include mature' to track it)")
        language = LANGUAGE_IDS.get(project.get("language") if isinstance(project.get("language"), int) else project.get("language_id"))
        base = entry(project)
        return RemoteWork(
            **base.model_dump(exclude={"language", "summary", "genres", "status"}),
            language=language or "fr",
            summary=clean_description(project.get("description")) or None,
            genres=[g.get("name") for g in project.get("genres") or [] if g.get("name")],
            status=_status(project.get("project_status")),
            chapters=await self.list_chapters(remote_id, language=language or "fr", url=project.get("url")),
        )

    async def list_chapters(self, remote_id: str, *, language: str | None = "fr", url: str | None = None) -> list[RemoteChapter]:
        data = await self._api(f"/api/project/{remote_id}/categories")
        categories = data.get("data") if isinstance(data, dict) else data
        return build_chapters(categories or [], language, url)

    async def download(self, work_id: str, chapter: RemoteChapter, dest_dir: Path, progress: ProgressCallback) -> DownloadResult:
        if not work_id.isdecimal() or not chapter.remote_id.isdecimal():
            raise UnsupportedOperation("Invalid MangaDraft project or chapter")
        project = await self.get_work(work_id)
        current = next((item for item in project.chapters if item.remote_id == chapter.remote_id), None)
        if not current or not current.downloadable or not project.url or not allowed_url(project.url, ("mangadraft.com",)):
            raise UnsupportedOperation("The MangaDraft chapter is unavailable in the public reader")
        response = await self.ctx.http.get(project.url, headers=ANONYMOUS, follow_redirects=False)
        hrefs = re.findall(r'<a\b[^>]*\bhref=["\']([^"\']+)["\']', response.text, flags=re.I)
        reader = next((
            urljoin(project.url, href) for href in hrefs
            if re.search(rf"(?:^|/)c\.{current.remote_id}/?$", urlparse(href).path)
        ), None)
        if response.status_code != 200 or not reader or not allowed_url(reader, ("mangadraft.com",)):
            raise UnsupportedOperation("MangaDraft did not expose a public reader link for the chapter")
        response = await self.ctx.http.get(reader, headers=ANONYMOUS, follow_redirects=False)
        location = urljoin(reader, response.headers.get("location", ""))
        first_page = urlparse(location).path.rstrip("/").rsplit("/", 1)[-1]
        if not response.is_redirect or not allowed_url(location, ("mangadraft.com",)) or not first_page.isdecimal():
            raise UnsupportedOperation("MangaDraft did not return the chapter's first page")
        response = await self.ctx.http.get(
            f"{SITE}/api/reader/listPages", params={"first_page": first_page, "grouped_by_category": "true"},
            headers={**ANONYMOUS, "Accept": "application/json"}, follow_redirects=False,
        )
        if response.status_code != 200 or "json" not in response.headers.get("content-type", ""):
            raise UnsupportedOperation("The MangaDraft reader refused access")
        data = response.json()
        groups = data.values() if isinstance(data, dict) else ()
        pages = next((
            group for group in groups
            if isinstance(group, list) and all(isinstance(page, dict) for page in group)
            and any(str(page.get("id")) == first_page for page in group)
        ), [])
        urls = [str(p.get("url") or "") for p in sorted(pages, key=lambda p: int(p.get("number") or 0))]
        return await download_images(self.ctx.http, urls, ("mangadraft.com",), dest_dir, progress)
