"""
The search index when instances share no file system (PAPERLESS_SHARED_NOTHING).

Every instance keeps a local copy of the index, the media storage holds the
latest one. A writer holds the shared index lock, pulls the latest copy, writes
and pushes it back with a new version. The version stored with the index tells
whether a copy is the latest, Redis holds it too, so that readers find out
without asking the media storage. Readers pull when the version in Redis
differs from the one of their copy.

A version is random, never a counter: Redis may lose its data or fall back to
an older snapshot, and must not bring back a version some copy already has.

Tantivy never changes a segment file once written, so only new segment files
and the few files written in place (meta.json and the dot files) are copied.
"""

from __future__ import annotations

import logging
import uuid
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


def _announced_version() -> str:
    """The version in Redis, which may be outdated."""
    value = shared_lock.redis_client().get(_version_key())
    return value.decode() if value is not None else ""


def _announce(version: str) -> None:
    shared_lock.redis_client().set(_version_key(), version)


def _local_version(index_dir: Path) -> str | None:
    try:
        return (index_dir / _VERSION_FILE).read_text()
    except FileNotFoundError:
        return None


def _stored_files() -> tuple[dict[str, Path], str]:
    """The files of the stored index, and its version."""
    stored = {path.name: path for path in media_storage.iter_files(_stored_dir())}
    version = ""
    if _VERSION_FILE in stored:
        with media_storage.open_file(stored.pop(_VERSION_FILE)) as f:
            version = f.read().decode()
    return stored, version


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
    stored, version = _stored_files()
    # Corrects Redis, should it have lost the version
    _announce(version)
    if version == _local_version(index_dir):
        return False
    index_dir.mkdir(parents=True, exist_ok=True)
    if "meta.json" not in stored:
        # Nothing stored yet, the next write stores the local copy
        (index_dir / _VERSION_FILE).write_text(version)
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
    (index_dir / _VERSION_FILE).write_text(version)
    return True


def push(index_dir: Path) -> None:
    """Store the local copy as the latest one. The caller holds LOCK."""
    stored, _ = _stored_files()
    local = _local_files(index_dir)
    for name in _in_order(set(local)):
        if name in stored and not _changes(name):
            continue
        media_storage.copy(local[name], _stored_dir() / name)
    for name in stored.keys() - local.keys():
        media_storage.delete(_stored_dir() / name)
    # Stored last, so the version only names a complete index
    version = uuid.uuid4().hex
    (index_dir / _VERSION_FILE).write_text(version)
    media_storage.copy(index_dir / _VERSION_FILE, _stored_dir() / _VERSION_FILE)
    _announce(version)


def forget(index_dir: Path) -> None:
    """Have the next pull replace the local copy, for example after a failed push."""
    (index_dir / _VERSION_FILE).unlink(missing_ok=True)


def refresh(index_dir: Path, timeout: float = 5) -> bool:
    """
    Pull a newer stored copy, if there is one. Waits up to timeout seconds for
    a writer to finish, else keeps the local copy for now. Returns whether the
    local copy changed.
    """
    if _announced_version() == _local_version(index_dir):
        return False
    try:
        with shared_lock.shared_lock(LOCK, timeout):
            return pull(index_dir)
    except Timeout:
        logger.info("Search index is being written, searching the local copy")
    except OSError:
        logger.exception("Could not pull the search index, searching the local copy")
    return False
