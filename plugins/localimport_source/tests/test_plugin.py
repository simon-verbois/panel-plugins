"""Local import: catalogue, copy and move."""

import pytest
from fake_context import make_plugin
from panel.sdk import BookKind, FileFormat, NotFoundError, PluginError
from panel_localimport import LocalImportSource


class Progress:
    def __init__(self):
        self.calls = []

    async def __call__(self, done, total):
        self.calls.append((done, total))


@pytest.fixture
def inbox(tmp_path):
    root = tmp_path / "inbox"
    (root / "Frieren" / "extras").mkdir(parents=True)
    (root / "Frieren" / "Frieren v02.cbz").write_bytes(b"2" * 3000)
    (root / "Frieren" / "Frieren v01.cbz").write_bytes(b"1" * 10)
    (root / "Frieren" / "extras" / "Frieren c10.5.cbz").write_bytes(b"x")
    (root / "Frieren" / "cover.jpg").write_bytes(b"x")
    (root / "Oneshot.epub").write_bytes(b"epub")
    return root


async def test_localimport_catalog(inbox, tmp_path):
    source = make_plugin(LocalImportSource, tmp_path, path=str(inbox))
    page = await source.search("frier")
    assert [e.remote_id for e in page.entries] == ["Frieren"]
    assert len((await source.search("")).entries) == 2
    work = await source.get_work("Frieren")
    assert work.title == "Frieren"
    assert [(c.volume, c.number, c.kind) for c in work.chapters] == [
        ("1", "1", BookKind.VOLUME),
        ("2", "2", BookKind.VOLUME),
        (None, "10.5", BookKind.CHAPTER),
    ]
    assert work.chapters[0].format == FileFormat.CBZ
    oneshot = await source.list_chapters("Oneshot.epub")
    assert oneshot[0].kind == BookKind.ONESHOT and oneshot[0].format == FileFormat.EPUB
    with pytest.raises(PluginError):
        await source.list_chapters("../")
    with pytest.raises(NotFoundError):
        await source.get_work("Missing")


async def test_localimport_copy_and_move(inbox, tmp_path):
    copy = make_plugin(LocalImportSource, tmp_path, path=str(inbox))
    assert copy.consumes_downloads is False
    chapters = await copy.list_chapters("Frieren")
    progress = Progress()
    result = await copy.download("Frieren", chapters[1], tmp_path / "dest", progress)
    assert result.path.read_bytes() == b"2" * 3000 and result.format == FileFormat.CBZ
    assert progress.calls[-1] == (3000, 3000)
    assert (inbox / "Frieren" / "Frieren v02.cbz").exists()

    move = make_plugin(LocalImportSource, tmp_path, path=str(inbox), mode="move")
    assert move.consumes_downloads is True
    result = await move.download("Frieren", chapters[0], tmp_path / "dest", Progress())
    assert result.path.exists() and not (inbox / "Frieren" / "Frieren v01.cbz").exists()
