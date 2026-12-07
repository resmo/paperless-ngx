"""
Access to the stored document files: originals, archive versions and thumbnails.

They live in ORIGINALS_DIR, ARCHIVE_DIR and THUMBNAIL_DIR. When STORAGES has a
"media" backend, such as an S3 bucket, they live there instead, named by their
path relative to MEDIA_ROOT. Code keeps using Document.source_path and friends
and reads, writes, moves and deletes those paths through this module. Any other
path, such as a file in SCRATCH_DIR or EMPTY_TRASH_DIR, is always a local file.

With PAPERLESS_SHARED_NOTHING, instances share no file system, so files they
hand to each other go through the media storage as well, below transfer_dir()
and shared_dir().
"""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import uuid
from contextlib import contextmanager
from datetime import UTC
from datetime import datetime
from pathlib import Path
from typing import IO
from typing import TYPE_CHECKING

from django.conf import settings
from django.core.files import File
from django.core.files.storage import FileSystemStorage
from django.core.files.storage import storages

from documents.utils import compute_checksum
from documents.utils import copy_basic_file_stats
from documents.utils import copy_file_with_basic_stats

if TYPE_CHECKING:
    from collections.abc import Iterator


def is_remote() -> bool:
    return "media" in settings.STORAGES


def transfer_dir() -> Path:
    """Files handed from one instance to another, such as files to consume."""
    return Path(settings.MEDIA_ROOT) / "transfer"


def shared_dir() -> Path:
    """State all instances share, such as the classifier."""
    return Path(settings.MEDIA_ROOT) / "shared"


def _name(path: Path) -> str | None:
    """The object name of path in the media storage, None for a local file."""
    if not is_remote():
        return None
    path = Path(path).resolve()
    directories = [settings.ORIGINALS_DIR, settings.ARCHIVE_DIR, settings.THUMBNAIL_DIR]
    if settings.SHARED_NOTHING:
        directories += [transfer_dir(), shared_dir(), settings.SHARE_LINK_BUNDLE_DIR]
    for directory in directories:
        if path.is_relative_to(Path(directory).resolve()):
            return path.relative_to(Path(settings.MEDIA_ROOT).resolve()).as_posix()
    return None


@contextmanager
def _errors() -> Iterator[None]:
    """Raise storage backend errors as OSError, like the local file system."""
    try:
        yield
    except OSError:
        raise
    except Exception as e:
        raise OSError(f"Media storage error: {e}") from e


def is_stored(path: Path) -> bool:
    """Whether path is in the media storage rather than a local file."""
    return _name(path) is not None


def exists(path: Path) -> bool:
    name = _name(path)
    if name is None:
        return Path(path).is_file()
    with _errors():
        return storages["media"].exists(name)


def open_file(path: Path) -> IO[bytes]:
    """Open path for reading bytes."""
    name = _name(path)
    if name is None:
        return Path(path).open("rb")
    with _errors():
        return storages["media"].open(name, "rb")


def size(path: Path) -> int:
    name = _name(path)
    if name is None:
        return Path(path).stat().st_size
    with _errors():
        return storages["media"].size(name)


def modified_time(path: Path) -> datetime:
    name = _name(path)
    if name is None:
        return datetime.fromtimestamp(Path(path).stat().st_mtime, tz=UTC)
    with _errors():
        return storages["media"].get_modified_time(name)


def checksum(path: Path) -> str:
    """The SHA-256 checksum of path, like compute_checksum."""
    name = _name(path)
    if name is None:
        return compute_checksum(path)
    sha256 = hashlib.sha256()
    with _errors(), storages["media"].open(name, "rb") as f:
        for chunk in f.chunks():
            sha256.update(chunk)
    return sha256.hexdigest()


@contextmanager
def local_copy(path: Path) -> Iterator[Path]:
    """
    A local file with the content of path, for tools that need one: path itself
    when it is local, else a temporary download with the same file name and
    modification time.
    """
    name = _name(path)
    if name is None:
        yield Path(path)
        return
    settings.SCRATCH_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=settings.SCRATCH_DIR) as tmp_dir:
        local = Path(tmp_dir) / Path(path).name
        with (
            _errors(),
            storages["media"].open(name, "rb") as src,
            local.open("wb") as dst,
        ):
            shutil.copyfileobj(src, dst)
        mtime = modified_time(path).timestamp()
        os.utime(local, (mtime, mtime))
        yield local


def copy(source: Path, path: Path) -> None:
    """Copy source to path, replacing any file there. Either may be stored."""
    name = _name(path)
    if name is None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        if _name(source) is None:
            # Not shutil.copy: the mode of a scratch file is not wanted here
            shutil.copyfile(source, path)
            copy_basic_file_stats(source, path)
        else:
            with open_file(source) as src, path.open("wb") as dst:
                shutil.copyfileobj(src, dst)
        return
    storage = storages["media"]
    with open_file(source) as src, _errors():
        saved = storage.save(name, File(src, name))
        if saved != name:
            storage.delete(saved)
            msg = f"Media storage saved {name} as {saved}, it must overwrite files"
            raise OSError(msg)


def move(source: Path, path: Path) -> None:
    """Move source to path, replacing any file there. Either may be stored."""
    if _name(source) is None and _name(path) is None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        shutil.move(source, path, copy_function=copy_file_with_basic_stats)
        return
    # shortcut: a rename within the storage downloads and uploads the file,
    # use a server side copy if renaming large files gets too slow.
    copy(source, path)
    delete(source)


def hand_over(path: Path) -> str:
    """
    Move the local file path into the media storage, so another instance can
    take it over, and return the name to take it over by. Not a path: paths
    differ between instances.
    """
    name = f"{uuid.uuid4().hex}/{Path(path).name}"
    move(path, transfer_dir() / name)
    return name


@contextmanager
def taken_over(name: str, mtime: float) -> Iterator[Path]:
    """
    A local copy of the file handed over by name, with modification time mtime.
    Like a local file, the stored one is deleted when the block deletes the
    copy, for example after consuming it.
    """
    stored = transfer_dir() / name
    with local_copy(stored) as local:
        os.utime(local, (mtime, mtime))
        try:
            yield local
        finally:
            if not local.exists():
                delete(stored)


def delete(path: Path) -> None:
    """Delete path, if it exists."""
    name = _name(path)
    if name is None:
        Path(path).unlink(missing_ok=True)
        return
    with _errors():
        storages["media"].delete(name)


def iter_files(directory: Path) -> Iterator[Path]:
    """The paths of all files below directory."""
    prefix = _name(directory)
    if prefix is None:
        yield from (p for p in Path(directory).resolve().glob("**/*") if p.is_file())
        return
    media_root = Path(settings.MEDIA_ROOT).resolve()
    storage = storages["media"]

    def walk(prefix: str) -> Iterator[Path]:
        try:
            with _errors():
                dirs, files = storage.listdir(prefix)
        except FileNotFoundError:
            return
        for file in files:
            yield media_root / prefix / file
        for sub_dir in dirs:
            yield from walk(f"{prefix}/{sub_dir}")

    yield from walk(prefix)


class SharedFileSystemStorage(FileSystemStorage):
    """
    The default storage, used for the application logo, when instances share
    no file system: files are kept in the media storage too, and fetched from
    there by an instance that does not have them yet.
    """

    def _stored(self, name: str) -> Path:
        return shared_dir() / name

    def _save(self, name, content):
        name = super()._save(name, content)
        copy(Path(super().path(name)), self._stored(name))
        return name

    def path(self, name):
        path = Path(super().path(name))
        if not path.is_file() and exists(self._stored(name)):
            copy(self._stored(name), path)
        return str(path)

    def exists(self, name):
        return super().exists(name) or exists(self._stored(name))

    def delete(self, name):
        super().delete(name)
        delete(self._stored(name))
