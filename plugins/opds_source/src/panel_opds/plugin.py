"""OPDS catalogue source.

Remote ids:

* ``feed:<url>`` — a navigation / acquisition feed (a series, a shelf...);
* ``entry:<url>`` — a single publication document (OPDS 1 ``type=entry`` or OPDS 2 ``self``);
* ``entry:<feed url>::<entry id>`` — a publication only reachable inside a feed.

Chapters of a feed are its publications (best acquisition format each, following
``next`` pages); chapters of a publication are its acquisition links (one per
format). Only catalogues the user is entitled to download from should be added.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import httpx
from panel.sdk import (
    AuthenticationError,
    BookKind,
    BrowseKind,
    CatalogEntry,
    CatalogPage,
    ConfigurationError,
    DownloadResult,
    FileFormat,
    NotFoundError,
    Permission,
    Plugin,
    PluginConfig,
    PluginError,
    PluginManifest,
    ProgressCallback,
    RemoteChapter,
    RemoteWork,
    SourceProvider,
    TemporaryError,
    TestResult,
    UnsupportedOperation,
)
from panel.sdk.naming import parse_numbers
from pydantic import Field, SecretStr

from panel_opds.feeds import (
    Entry,
    Feed,
    expand_template,
    format_for_mime,
    opensearch_template,
    parse_feed,
)

MAX_PAGES = 50
ACCEPT = "application/opds+json, application/atom+xml;profile=opds-catalog, application/atom+xml;q=0.9, application/json;q=0.8, */*;q=0.5"
BROWSE_RELS = {
    BrowseKind.LATEST: ("http://opds-spec.org/sort/new", "http://opds-spec.org/crawlable"),
    BrowseKind.NEW: ("http://opds-spec.org/sort/new",),
    BrowseKind.POPULAR: ("http://opds-spec.org/sort/popular", "http://opds-spec.org/featured"),
}


class OpdsConfig(PluginConfig):
    url: str = Field(description="URL of the root OPDS catalogue (OPDS 1.2 Atom or OPDS 2.0 JSON)")
    username: str | None = Field(None, description="User name for HTTP basic authentication")
    password: SecretStr | None = Field(None, description="Password for HTTP basic authentication")
    language: str | None = Field(None, description="Language of the catalogue content (BCP-47), if known")


class OpdsSource(Plugin, SourceProvider):
    manifest = PluginManifest(
        id="opds_source",
        name="OPDS catalogue",
        version="1.0.1",
        description="Browse, search and download from OPDS 1.2 / 2.0 catalogues (Komga, Kavita, Calibre-Web, COPS, public libraries...).",
        author="Panel",
        license="MIT",
        permissions=(Permission.NETWORK, Permission.FILESYSTEM_WRITE),
        icon="library",
        tags=("source", "opds"),
    )
    config_model = OpdsConfig
    supports_download = True
    supports_browse = True
    config: OpdsConfig

    async def setup(self) -> None:
        if not self.config.url.startswith(("http://", "https://")):
            raise ConfigurationError("The catalogue URL must start with http:// or https://")

    # ------------------------------------------------------------------ #
    # HTTP
    # ------------------------------------------------------------------ #

    def _auth(self, url: str) -> tuple[str, str] | None:
        """Credentials are only sent to the catalogue's own origin."""
        if not self.config.username:
            return None
        root, target = urlparse(self.config.url), urlparse(url)
        if (root.scheme, root.netloc) != (target.scheme, target.netloc):
            return None
        password = self.config.password.get_secret_value() if self.config.password else ""
        return (self.config.username, password)

    async def _fetch(self, url: str) -> Feed:
        response = await self.ctx.http.get(url, auth=self._auth(url), headers={"Accept": ACCEPT})
        try:
            return parse_feed(str(response.url), response.content, response.headers.get("Content-Type"))
        except Exception as exc:
            raise PluginError(f"{url} is not a valid OPDS feed: {exc}") from exc

    async def _root(self) -> Feed:
        return await self._fetch(self.config.url)

    async def test(self) -> TestResult:
        root = await self._root()
        search = await self._search_template(root)
        return TestResult(
            ok=True,
            message=f"Catalogue '{root.title or self.config.url}' reachable, {len(root.entries)} entries",
            details={"search": bool(search)},
        )

    # ------------------------------------------------------------------ #
    # Catalogue
    # ------------------------------------------------------------------ #

    def _catalog_entry(self, feed: Feed, entry: Entry) -> CatalogEntry:
        return CatalogEntry(
            remote_id=_entry_id(feed, entry),
            title=entry.title or entry.id,
            url=entry.alternate or entry.navigation,
            cover_url=entry.cover,
            language=entry.language or self.config.language,
            authors=entry.authors,
            genres=entry.categories,
            summary=entry.summary,
        )

    async def _page(self, url: str, page: int) -> CatalogPage:
        feed = await self._fetch(url)
        for _ in range(page - 1):
            nxt = feed.link("next")
            if not nxt:
                return CatalogPage(entries=[], page=page, has_next=False)
            feed = await self._fetch(nxt["href"])
        return CatalogPage(
            entries=[self._catalog_entry(feed, e) for e in feed.entries],
            page=page,
            has_next=feed.link("next") is not None,
        )

    async def _search_template(self, root: Feed) -> str | None:
        cache_key = "opds:search-template"
        cached = await self.ctx.cache.get(cache_key)
        if cached is not None:
            return cached or None
        template = None
        link = root.link("search")
        if link:
            href, mime = link["href"], link.get("type") or ""
            if "opensearchdescription" in mime:
                response = await self.ctx.http.get(href, auth=self._auth(href))
                template = opensearch_template(response.content)
                if template:
                    from urllib.parse import urljoin

                    template = urljoin(href, template)
            else:
                template = href
        await self.ctx.cache.set(cache_key, template or "", ttl_seconds=24 * 3600)
        return template

    async def search(
        self, query: str, *, page: int = 1, filters: dict[str, Any] | None = None
    ) -> CatalogPage:
        root = await self._root()
        template = await self._search_template(root)
        if not template:
            # No search support: filter the root catalogue locally.
            needle = query.casefold()
            entries = [self._catalog_entry(root, e) for e in root.entries if needle in e.title.casefold()]
            return CatalogPage(entries=entries if page == 1 else [], page=page, has_next=False)
        url = expand_template(template, {"searchTerms": query, "query": query, "title": query})
        return await self._page(url, page)

    async def browse(
        self, kind: BrowseKind = BrowseKind.LATEST, *, page: int = 1, filters: dict[str, Any] | None = None
    ) -> CatalogPage:
        root = await self._root()
        link = root.link(*BROWSE_RELS.get(kind, ()))
        if link is None:
            if kind == BrowseKind.POPULAR:
                raise UnsupportedOperation("This catalogue has no popular feed")
            return await self._page(self.config.url, page)
        return await self._page(link["href"], page)

    async def resolve_url(self, url: str) -> str | None:
        if not url.startswith(("http://", "https://")):
            return None
        try:
            feed = await self._fetch(url)
        except PluginError:
            return None
        if len(feed.entries) == 1 and not feed.links:
            return f"entry:{url}"
        return f"feed:{url}"

    # ------------------------------------------------------------------ #
    # Works & chapters
    # ------------------------------------------------------------------ #

    async def _locate(self, remote_id: str) -> tuple[Feed, Entry | None]:
        kind, _, rest = remote_id.partition(":")
        if kind == "feed":
            return await self._fetch(rest), None
        if kind != "entry":
            raise NotFoundError(f"Invalid OPDS id {remote_id!r}")
        url, _, entry_id = rest.partition("::")
        feed = await self._fetch(url)
        for _ in range(MAX_PAGES):
            for entry in feed.entries:
                if not entry_id or entry.id == entry_id:
                    return feed, entry
            nxt = feed.link("next")
            if not nxt or not entry_id:
                break
            feed = await self._fetch(nxt["href"])
        raise NotFoundError(f"OPDS entry {remote_id!r} not found")

    async def get_work(self, remote_id: str) -> RemoteWork:
        feed, entry = await self._locate(remote_id)
        if entry is None:
            chapters = await self._feed_chapters(feed)
            authors = list(dict.fromkeys(a for e in feed.entries for a in e.authors))
            cover = next((e.cover for e in feed.entries if e.cover), None)
            return RemoteWork(
                remote_id=remote_id,
                title=feed.title or remote_id,
                url=feed.url,
                authors=authors,
                cover_url=cover,
                chapters=chapters,
                language=self.config.language,
            )
        base = self._catalog_entry(feed, entry)
        return RemoteWork(
            **base.model_dump(exclude={"remote_id"}),
            remote_id=remote_id,
            chapters=self._entry_chapters(entry),
        )

    async def list_chapters(self, remote_id: str) -> list[RemoteChapter]:
        feed, entry = await self._locate(remote_id)
        if entry is None:
            return await self._feed_chapters(feed)
        if entry.acquisitions:
            return self._entry_chapters(entry)
        if entry.navigation:
            return await self._feed_chapters(await self._fetch(entry.navigation))
        return []

    async def _feed_chapters(self, feed: Feed) -> list[RemoteChapter]:
        chapters: list[RemoteChapter] = []
        seen: set[str] = set()
        for _ in range(MAX_PAGES):
            for entry in feed.entries:
                acquisition = entry.best_acquisition()
                if acquisition is None or acquisition.href in seen:
                    continue
                seen.add(acquisition.href)
                chapters.append(self._chapter(entry, acquisition.href, acquisition.mime, acquisition.rel))
            nxt = feed.link("next")
            if not nxt:
                break
            feed = await self._fetch(nxt["href"])
        return chapters

    def _entry_chapters(self, entry: Entry) -> list[RemoteChapter]:
        return [self._chapter(entry, a.href, a.mime, a.rel) for a in entry.acquisitions]

    def _chapter(self, entry: Entry, href: str, mime: str | None, rel: str) -> RemoteChapter:
        volume, number = parse_numbers(entry.title)
        if entry.position:
            number = entry.position
        fmt = format_for_mime(mime)
        kind = BookKind.VOLUME if volume and not number else BookKind.CHAPTER if number else BookKind.BOOK
        downloadable = rel in (
            "http://opds-spec.org/acquisition",
            "http://opds-spec.org/acquisition/open-access",
        )
        return RemoteChapter(
            remote_id=href,
            kind=kind,
            number=number or volume,
            volume=volume,
            title=entry.title,
            language=entry.language or self.config.language,
            published_at=entry.updated,
            url=href,
            downloadable=downloadable,
            scanlator_or_edition=mime,
            format=FileFormat(fmt) if fmt else None,
        )

    # ------------------------------------------------------------------ #
    # Download
    # ------------------------------------------------------------------ #

    async def download(
        self, work_id: str, chapter: RemoteChapter, dest_dir: Path, progress: ProgressCallback
    ) -> DownloadResult:
        url = chapter.url or chapter.remote_id
        dest_dir = Path(dest_dir)
        await asyncio.to_thread(dest_dir.mkdir, parents=True, exist_ok=True)
        part = dest_dir / f".opds-{abs(hash(url))}.part"
        try:
            async with self.ctx.http.stream("GET", url, auth=self._auth(url)) as response:
                _check_status(response)
                mime = response.headers.get("Content-Type")
                fmt = format_for_mime(mime) or (chapter.format.value if chapter.format else None)
                filename = _filename(response, url, chapter, fmt)
                if fmt is None:
                    fmt = (FileFormat.from_path_suffix(Path(filename).suffix) or FileFormat.CBZ).value
                total = (
                    int(response.headers["Content-Length"])
                    if response.headers.get("Content-Length", "").isdigit()
                    else None
                )
                done = 0
                handle = await asyncio.to_thread(part.open, "wb")
                try:
                    async for chunk in response.aiter_bytes(1024 * 256):
                        await asyncio.to_thread(handle.write, chunk)
                        done += len(chunk)
                        await progress(done, total)
                finally:
                    await asyncio.to_thread(handle.close)
        except BaseException:
            await asyncio.to_thread(part.unlink, missing_ok=True)
            raise
        if total is not None and done != total:
            await asyncio.to_thread(part.unlink, missing_ok=True)
            raise TemporaryError(f"Incomplete download of {url}: {done}/{total} bytes")
        target = dest_dir / filename
        await asyncio.to_thread(part.replace, target)
        return DownloadResult(path=target, format=FileFormat(fmt))


def _entry_id(feed: Feed, entry: Entry) -> str:
    if entry.acquisitions:
        if entry.alternate:
            return f"entry:{entry.alternate}"
        return f"entry:{feed.url}::{entry.id}"
    if entry.navigation:
        return f"feed:{entry.navigation}"
    return f"entry:{feed.url}::{entry.id}"


def _check_status(response: httpx.Response) -> None:
    code = response.status_code
    if code < 400:
        return
    message = f"HTTP {code} from GET {response.request.url}"
    if code in (401, 403):
        raise AuthenticationError(message, status_code=code)
    if code == 404:
        raise NotFoundError(message, status_code=code)
    if code == 429 or code >= 500:
        raise TemporaryError(message, status_code=code)
    raise PluginError(message, status_code=code)


def _safe_name(name: str) -> str:
    name = re.sub(r"[\x00-\x1f/\\:*?\"<>|]+", "_", name).strip(" .")
    return name[:200] or "download"


def _filename(response: httpx.Response, url: str, chapter: RemoteChapter, fmt: str | None) -> str:
    disposition = response.headers.get("Content-Disposition", "")
    name = None
    if match := re.search(r"filename\*=(?:UTF-8'')?([^;]+)", disposition, re.IGNORECASE):
        name = unquote(match.group(1).strip().strip('"'))
    elif match := re.search(r'filename="?([^";]+)"?', disposition, re.IGNORECASE):
        name = match.group(1).strip()
    if not name:
        candidate = unquote(urlparse(url).path.rsplit("/", 1)[-1])
        name = candidate if "." in candidate else (chapter.title or "download")
    name = _safe_name(Path(name).name)
    if fmt and FileFormat.from_path_suffix(Path(name).suffix) is None:
        name = f"{name}.{fmt}"
    return name
