"""
The search index when instances share no file system (PAPERLESS_SHARED_NOTHING).

Every instance keeps its own copy of the index and writes only that one. An
index update does not write the copy, it adds SearchIndexChange rows to the
database once the transaction it belongs to is committed. Every instance
applies the rows its copy lacks before it searches. Applying a row reads the
document from the database, so applying a row again does no harm.

A snapshot of a copy, labelled with the last row it applied, is kept in the
media storage. A new instance loads it instead of replaying every row, the rows
it covers are deleted, and it hands a rebuilt index to all instances: a rebuild
adds a row that has every copy load the snapshot.

Tantivy never changes a segment file once written, so storing and loading a
snapshot only copies new segment files and the few files written in place
(meta.json and the dot files).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from typing import Self

import filelock
from django.db import transaction
from django.db.models import Max
from django.db.models import Min

from documents import media_storage
from documents import shared_lock

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterable
    from pathlib import Path

    from documents.models import Document
    from documents.search._backend import TantivyBackend

logger = logging.getLogger("paperless.search")

# Held while a snapshot is stored or loaded, and for a rebuild
SNAPSHOT_LOCK = "search-index-snapshot"
# Held while rows are added: rows become visible in the order of their ids, so
# no row turns up after an instance applied one with a higher id
_LOG_LOCK = "search-index-log"

# The last row the local copy applied
_APPLIED_FILE = ".applied-change"
# In the snapshot: the last row it applied
_LABEL_FILE = ".snapshot-change"
# Local to each instance, never stored
_LOCAL_FILES = {
    ".tantivy-meta.lock",
    ".tantivy-writer.lock",
    ".tantivy.lock",
    _APPLIED_FILE,
}
_DOWNLOAD_SUFFIX = ".download"
# Rows applied per call: after a bulk import elsewhere, the copy catches up over
# several searches instead of indexing everything within one request
_BATCH_SIZE = 500

_UPDATE = "update"
_REMOVE = "remove"
_REBUILD = "rebuild"


class ChangeBatch:
    """
    Takes the place of a WriteBatch: records the changes instead of writing
    them, see the module docstring.
    """

    def __init__(self, backend: TantivyBackend):
        self._backend = backend
        self._changes: list[tuple[str, int | None]] = []

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if exc_type is None and self._changes:
            changes = self._changes
            # robust: a failure must not keep later hooks, as file moves, from running
            transaction.on_commit(
                lambda: _record(self._backend, changes),
                robust=True,
            )

    def add_or_update(self, document: Document) -> None:
        self._changes.append((_UPDATE, document.root_document_id or document.pk))

    def remove(self, doc_id: int) -> None:
        self._changes.append((_REMOVE, doc_id))

    def add_or_update_ids(self, ids: Iterable[int]) -> None:
        self._changes.extend((_UPDATE, doc_id) for doc_id in ids)


def _record(backend: TantivyBackend, changes: list[tuple[str, int | None]]) -> None:
    """Add rows for changes, then apply them to the local copy."""
    from documents.models import SearchIndexChange

    with shared_lock.shared_lock(_LOG_LOCK):
        SearchIndexChange.objects.bulk_create(
            SearchIndexChange(action=action, document_id=document_id)
            for action, document_id in changes
        )
    catch_up(backend)


def _local_lock(index_dir: Path) -> filelock.FileLock:
    """The lock local writers of the index take turns with, see WriteBatch."""
    return filelock.FileLock(str(index_dir / ".tantivy.lock"))


def _applied(index_dir: Path) -> int | None:
    try:
        return int((index_dir / _APPLIED_FILE).read_text())
    except (FileNotFoundError, ValueError):
        return None


def _set_applied(index_dir: Path, change_id: int) -> None:
    (index_dir / _APPLIED_FILE).write_text(str(change_id))


def _changes_after(change_id: int) -> list[tuple[int, str, int | None]]:
    from documents.models import SearchIndexChange

    return list(
        SearchIndexChange.objects.filter(id__gt=change_id)
        .order_by("id")
        .values_list("id", "action", "document_id")[:_BATCH_SIZE],
    )


def catch_up(backend: TantivyBackend, timeout: float = 5) -> None:
    """
    Apply the rows the local copy lacks. Waits up to timeout seconds for another
    local process writing the copy, else leaves them for the next call.
    """
    from documents.models import SearchIndexChange

    index_dir = backend._path
    last = SearchIndexChange.objects.aggregate(last=Max("id"))["last"]
    applied = _applied(index_dir)
    if applied == (last or 0):
        return
    try:
        with _local_lock(index_dir).acquire(timeout=timeout):
            _catch_up(backend, timeout)
    except filelock.Timeout:
        logger.info("Search index is being written, searching the local copy")
    except OSError:
        logger.exception("Could not load the search index snapshot")


def _catch_up(backend: TantivyBackend, timeout: float = -1) -> None:
    """catch_up, for a caller holding the local lock."""
    from documents.models import SearchIndexChange

    index_dir = backend._path
    applied = _applied(index_dir)
    last = SearchIndexChange.objects.aggregate(last=Max("id"))["last"]
    if applied is not None and applied > (last or 0):
        logger.warning(
            "The search index is ahead of the database, as after restoring a "
            "backup of it, loading the snapshot. Should this persist, run "
            "document_index reindex.",
        )
        applied = None
    changes = _changes_after(applied or 0)
    # Read after the changes: rows deleted before then show up as a gap
    first = SearchIndexChange.objects.aggregate(first=Min("id"))["first"]
    loaded = False
    if (
        applied is None
        # Rows it lacks were deleted, the snapshot covers them
        or (first is not None and applied + 1 < first)
        or any(action == _REBUILD for _, action, _ in changes)
    ):
        seen = changes[-1][0] if changes else (applied or 0)
        label = _load_snapshot(index_dir, timeout)
        if label is not None:
            loaded = True
            applied = label
            changes = _changes_after(label)
            # A rebuild after the rows read above may have stored a newer
            # snapshot than the one loaded: stop before it, the next call
            # loads that one
            for i, (change_id, action, _) in enumerate(changes):
                if action == _REBUILD and change_id > seen:
                    changes = changes[:i]
                    break
    if loaded:
        backend._load()
    if changes:
        _apply(backend, changes)
        applied = changes[-1][0]
    _set_applied(index_dir, applied or 0)


def _apply(backend: TantivyBackend, changes: list[tuple[int, str, int | None]]):
    from documents.search._backend import WriteBatch

    # The last change of a document decides, an update indexes it as it is now
    latest = {
        document_id: action for _, action, document_id in changes if action != _REBUILD
    }
    with WriteBatch(backend, lock_timeout=0, locked=True) as batch:
        for document_id, action in latest.items():
            if action == _REMOVE:
                batch.remove(document_id)
        batch.add_or_update_ids(
            [
                document_id
                for document_id, action in latest.items()
                if action == _UPDATE
            ],
        )


def snapshot(backend: TantivyBackend) -> None:
    """Store a snapshot of the local copy, then delete the rows it covers."""
    with shared_lock.shared_lock(SNAPSHOT_LOCK), _local_lock(backend._path):
        _catch_up(backend)
        _store_snapshot(backend._path)


def rebuild(backend: TantivyBackend, build: Callable[[], None]) -> None:
    """
    Rebuild the local copy with build, store it as the snapshot and have all
    copies load it. The row that has them load it is added once the current
    transaction, if any, is committed: hold SNAPSHOT_LOCK until then, so no
    other snapshot is stored in between.
    """
    from documents.models import SearchIndexChange

    with shared_lock.shared_lock(SNAPSHOT_LOCK), _local_lock(backend._path):
        # build reads the documents after these rows were added
        seen = SearchIndexChange.objects.aggregate(last=Max("id"))["last"] or 0
        build()
        _set_applied(backend._path, seen)
        _catch_up(backend)
        _store_snapshot(backend._path)
    transaction.on_commit(lambda: _record(backend, [(_REBUILD, None)]), robust=True)


def _snapshot_dir() -> Path:
    return media_storage.shared_dir() / "index"


def has_snapshot() -> bool:
    return media_storage.exists(_snapshot_dir() / _LABEL_FILE)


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


def _stored_files() -> dict[str, Path]:
    return {path.name: path for path in media_storage.iter_files(_snapshot_dir())}


def _store_snapshot(index_dir: Path) -> None:
    """
    Store the local copy as the snapshot. The caller holds SNAPSHOT_LOCK and
    the local lock. Should storing stop half way, the snapshot is still the
    old one, or the new one labelled with the old label, whose rows a copy
    loading it applies again.
    """
    from documents.models import SearchIndexChange

    stored = _stored_files()
    local = _local_files(index_dir)
    for name in _in_order(set(local)):
        if name in stored and not _changes(name):
            continue
        media_storage.copy(local[name], _snapshot_dir() / name)
    for name in stored.keys() - local.keys() - {_LABEL_FILE}:
        media_storage.delete(_snapshot_dir() / name)
    label = _applied(index_dir) or 0
    media_storage.copy(index_dir / _APPLIED_FILE, _snapshot_dir() / _LABEL_FILE)
    # The row label stays, so a copy that applied it finds no rows missing
    SearchIndexChange.objects.filter(id__lt=label).delete()


def _load_snapshot(index_dir: Path, timeout: float) -> int | None:
    """
    Make the local copy the snapshot, returning its label, None if there is no
    snapshot. The caller holds the local lock.
    """
    with shared_lock.shared_lock(SNAPSHOT_LOCK, timeout):
        stored = _stored_files()
        if _LABEL_FILE not in stored:
            return None
        with media_storage.open_file(stored.pop(_LABEL_FILE)) as f:
            label = int(f.read())
        index_dir.mkdir(parents=True, exist_ok=True)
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
        return label
