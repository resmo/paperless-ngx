"""
The search index when instances share no file system (PAPERLESS_SHARED_NOTHING).

Every instance keeps a local copy of the index, the media storage holds the
latest one. A writer holds the shared index lock, pulls the latest copy, writes
and pushes it back, then counts up the version in Redis. Readers pull when that
version differs from the one of their copy.

Tantivy never changes a segment file once written, so only new segment files
and the few files written in place (meta.json and the dot files) are copied.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from django.conf import settings
from filelock import Timeout

from documents import media_storage
from documents import shared_lock

if TYPE_CHECKING:
    from pathlib import Path

logger = logging.getLogger("paperless.search")

LOCK = "search-index"

# The version of the local copy
_VERSION_FILE = ".replica-version"
# Local to each instance, never copied
_LOCAL_FILES = {
    ".tantivy-meta.lock",
    ".tantivy-writer.lock",
    ".tantivy.lock",
    _VERSION_FILE,
}
_DOWNLOAD_SUFFIX = ".download"


def _stored_dir() -> Path:
    return media_storage.shared_dir() / "index"


def _version_key() -> str:
    return f"{settings._REDIS_KEY_PREFIX}paperless:search-index-version"


def _stored_version() -> int:
    value = shared_lock.redis_client().get(_version_key())
    return int(value) if value is not None else 0


def _local_version(index_dir: Path) -> int | None:
    try:
        return int((index_dir / _VERSION_FILE).read_text())
    except (FileNotFoundError, ValueError):
        return None


def _in_order(names: set[str]) -> list[str]:
    """Segment files first, then the files naming them, meta.json last."""
    return sorted(names, key=lambda n: (n == "meta.json", n.startswith(".")))


def _changes(name: str) -> bool:
    """Whether Tantivy or paperless write the file in place."""
    return name == "meta.json" or name.startswith(".")


def _local_files(index_dir: Path) -> dict[str, Path]:
    return {
        path.name: path
        for path in index_dir.iterdir()
        if path.is_file()
        and path.name not in _LOCAL_FILES
        and not path.name.endswith(_DOWNLOAD_SUFFIX)
    }


def pull(index_dir: Path) -> bool:
    """
    Make the local copy the stored one, if it is older. The caller holds LOCK.
    Returns whether the local copy changed.
    """
    version = _stored_version()
    if version == _local_version(index_dir):
        return False
    stored = {path.name: path for path in media_storage.iter_files(_stored_dir())}
    index_dir.mkdir(parents=True, exist_ok=True)
    if "meta.json" not in stored:
        # Nothing stored yet, the next write stores the local copy
        (index_dir / _VERSION_FILE).write_text(str(version))
        return False
    local = _local_files(index_dir)
    for name in _in_order(set(stored)):
        if name in local and not _changes(name):
            continue
        # Replaced at once, local readers may be opening the file
        download = index_dir / f"{name}{_DOWNLOAD_SUFFIX}"
        media_storage.copy(stored[name], download)
        download.replace(index_dir / name)
    for name in local.keys() - stored.keys():
        local[name].unlink()
    (index_dir / _VERSION_FILE).write_text(str(version))
    return True


def push(index_dir: Path) -> None:
    """Store the local copy as the latest one. The caller holds LOCK."""
    stored = {path.name for path in media_storage.iter_files(_stored_dir())}
    local = _local_files(index_dir)
    for name in _in_order(set(local)):
        if name in stored and not _changes(name):
            continue
        media_storage.copy(local[name], _stored_dir() / name)
    for name in stored - local.keys():
        media_storage.delete(_stored_dir() / name)
    version = shared_lock.redis_client().incr(_version_key())
    (index_dir / _VERSION_FILE).write_text(str(version))


def forget(index_dir: Path) -> None:
    """Have the next pull replace the local copy, for example after a failed push."""
    (index_dir / _VERSION_FILE).unlink(missing_ok=True)


def refresh(index_dir: Path, timeout: float = 5) -> bool:
    """
    Pull a newer stored copy, if there is one. Waits up to timeout seconds for
    a writer to finish, else keeps the local copy for now. Returns whether the
    local copy changed.
    """
    if _stored_version() == _local_version(index_dir):
        return False
    try:
        with shared_lock.shared_lock(LOCK, timeout):
            return pull(index_dir)
    except Timeout:
        logger.info("Search index is being written, searching the local copy")
    except OSError:
        logger.exception("Could not pull the search index, searching the local copy")
    return False
