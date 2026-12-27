"""Local import folder as a source.

Every sub-folder of ``path`` is a work; the archives it contains are its
chapters / volumes. A single archive directly in ``path`` is a one-shot work.
"Downloading" copies (or moves) the file into the destination directory.
"""

from __future__ import annotations

import asyncio
import shutil
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from panel.sdk import (
    BookKind,
    CatalogEntry,
    CatalogPage,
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
    TestResult,
)
from panel.sdk.naming import parse_numbers
from panel.sdk.utils import normalize_title, number_sort_key
from pydantic import Field

PAGE_SIZE = 50
SUFFIXES = {".cbz", ".cbr", ".cb7", ".zip", ".rar", ".7z", ".epub", ".pdf"}
CHUNK = 1024 * 1024


class LocalImportConfig(PluginConfig):
    path: str = Field(description="Folder watched for new files (one sub-folder per series)")
    mode: Literal["copy", "move"] = Field("copy", description="Copy files (keep the originals) or move them")
    recursive: bool = Field(True, description="Look for archives in nested folders of a series folder")


class LocalImportSource(Plugin, SourceProvider):
    manifest = PluginManifest(
        id="localimport_source",
        name="Local import folder",
        version="1.0.3",
        description="Imports archives dropped in a local folder (one sub-folder per series), by copying or moving them.",
        author="Panel",
        license="MIT",
        permissions=(Permission.FILESYSTEM_READ, Permission.FILESYSTEM_WRITE),
        icon="folder-input",
        tags=("source", "import", "local"),
    )
    config_model = LocalImportConfig
    supports_download = True
    supports_browse = True
    config: LocalImportConfig

    @property
    def root(self) -> Path:
        return Path(self.config.path).expanduser().resolve()

    def resolve(self, remote_id: str) -> Path:
        relative = PurePosixPath(str(remote_id).replace("\\", "/").lstrip("/"))
        if any(part == ".." for part in relative.parts):
            raise PluginError(f"Path traversal refused: {remote_id!r}")
        root = self.root
        target = (root / Path(*relative.parts)).resolve() if relative.parts else root
        if target != root and root not in target.parents:
            raise PluginError(f"Path escapes the import folder: {remote_id!r}")
        return target

    @property
    def consumes_downloads(self) -> bool:
        return self.config.mode == "move"

    async def test(self) -> TestResult:
        def run() -> TestResult:
            root = self.root
            if not root.is_dir():
                return TestResult(ok=False, message=f"{root} is not a directory")
            count = sum(1 for _ in root.iterdir())
            return TestResult(ok=True, message=f"{root} is readable ({count} entries)")

        return await asyncio.to_thread(run)

    # ------------------------------------------------------------------ #

    def _entries(self) -> list[Path]:
        root = self.root
        if not root.is_dir():
            raise NotFoundError(f"Import folder {root} does not exist")
        return sorted(
            (
                p
                for p in root.iterdir()
                if not p.name.startswith(".") and (p.is_dir() or p.suffix.lower() in SUFFIXES)
            ),
            key=lambda p: p.name.casefold(),
        )

    def _entry(self, path: Path) -> CatalogEntry:
        return CatalogEntry(
            remote_id=path.relative_to(self.root).as_posix(), title=path.stem if path.is_file() else path.name
        )

    async def search(
        self, query: str, *, page: int = 1, filters: dict[str, Any] | None = None
    ) -> CatalogPage:
        needle = normalize_title(query or "")

        def run() -> list[CatalogEntry]:
            return [
                self._entry(p) for p in self._entries() if not needle or needle in normalize_title(p.name)
            ]

        entries = await asyncio.to_thread(run)
        start = (page - 1) * PAGE_SIZE
        return CatalogPage(
            entries=entries[start : start + PAGE_SIZE], page=page, has_next=len(entries) > start + PAGE_SIZE
        )

    async def browse(self, kind=None, *, page: int = 1, filters: dict[str, Any] | None = None) -> CatalogPage:
        """Newest entries first."""

        def run() -> list[CatalogEntry]:
            items = sorted(self._entries(), key=lambda p: p.stat().st_mtime, reverse=True)
            return [self._entry(p) for p in items]

        entries = await asyncio.to_thread(run)
        start = (page - 1) * PAGE_SIZE
        return CatalogPage(
            entries=entries[start : start + PAGE_SIZE], page=page, has_next=len(entries) > start + PAGE_SIZE
        )

    async def get_work(self, remote_id: str) -> RemoteWork:
        target = self.resolve(remote_id)
        chapters = await self.list_chapters(remote_id)  # raises NotFoundError
        title = target.name if await asyncio.to_thread(target.is_dir) else target.stem
        return RemoteWork(remote_id=remote_id, title=title, chapters=chapters)

    async def list_chapters(self, remote_id: str) -> list[RemoteChapter]:
        target = self.resolve(remote_id)

        def run() -> list[RemoteChapter]:
            if not target.exists():
                raise NotFoundError(f"{remote_id!r} not found in the import folder")
            if target.is_file():
                files = [target]
            else:
                iterator = target.rglob("*") if self.config.recursive else target.iterdir()
                files = [
                    p
                    for p in iterator
                    if p.is_file() and p.suffix.lower() in SUFFIXES and not p.name.startswith(".")
                ]
            chapters = [self._chapter(p, single=target.is_file()) for p in files]
            return sorted(
                chapters, key=lambda c: (number_sort_key(c.volume), number_sort_key(c.number), c.remote_id)
            )

        return await asyncio.to_thread(run)

    def _chapter(self, path: Path, *, single: bool) -> RemoteChapter:
        volume, number = parse_numbers(path.name)
        if single and volume is None and number is None:
            kind = BookKind.ONESHOT
        elif volume is not None and number is None:
            kind = BookKind.VOLUME
        else:
            kind = BookKind.CHAPTER
        stat = path.stat()
        return RemoteChapter(
            remote_id=path.relative_to(self.root).as_posix(),
            kind=kind,
            number=number if number is not None else volume,
            volume=volume,
            title=path.stem,
            published_at=datetime.fromtimestamp(stat.st_mtime, tz=UTC),
            format=FileFormat.from_path_suffix(path.suffix),
            quality={"size": stat.st_size},
        )

    async def download(
        self, work_id: str, chapter: RemoteChapter, dest_dir: Path, progress: ProgressCallback
    ) -> DownloadResult:
        source = self.resolve(chapter.remote_id)
        if not await asyncio.to_thread(source.is_file):
            raise NotFoundError(f"{chapter.remote_id!r} not found in the import folder")
        dest_dir = Path(dest_dir)
        await asyncio.to_thread(dest_dir.mkdir, parents=True, exist_ok=True)
        target = dest_dir / source.name
        total = (await asyncio.to_thread(source.stat)).st_size

        if self.config.mode == "move":
            await asyncio.to_thread(shutil.move, source, target)
            await progress(total, total)
        else:
            await self._copy(source, target, total, progress)
        fmt = FileFormat.from_path_suffix(target.suffix)
        if fmt is None:
            raise PluginError(f"Unsupported file type: {target.suffix}")
        return DownloadResult(path=target, format=fmt)

    @staticmethod
    async def _copy(source: Path, target: Path, total: int, progress: ProgressCallback) -> None:
        part = target.with_name(target.name + ".part")
        done = 0
        reader = await asyncio.to_thread(source.open, "rb")
        writer = await asyncio.to_thread(part.open, "wb")
        try:
            while chunk := await asyncio.to_thread(reader.read, CHUNK):
                await asyncio.to_thread(writer.write, chunk)
                done += len(chunk)
                await progress(done, total)
        except BaseException:
            await asyncio.to_thread(writer.close)
            await asyncio.to_thread(part.unlink, missing_ok=True)
            raise
        finally:
            await asyncio.to_thread(reader.close)
        await asyncio.to_thread(writer.close)
        await asyncio.to_thread(shutil.copystat, source, part)
        await asyncio.to_thread(part.replace, target)
