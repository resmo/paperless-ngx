import shutil
from pathlib import Path
from typing import TYPE_CHECKING

import filelock
import pytest

from paperless_testing.factories import DocumentFactory

if TYPE_CHECKING:
    from unittest.mock import MagicMock

    from django.core.files.storage import Storage
    from pytest_django.fixtures import Settings
    from pytest_mock import MockerFixture

    from documents.models import Document
    from paperless_testing.dirs import PaperlessDirs
    from paperless_testing.redis import FakeRedis


@pytest.fixture()
def sample_doc(
    paperless_dirs: "PaperlessDirs",
    simple_digital_pdf_file: Path,
    multi_page_images_pdf_file: Path,
    thumbnail_webp_file: Path,
) -> "Document":
    """Create a document with valid files and matching checksums."""
    with filelock.FileLock(paperless_dirs.media_lock):
        shutil.copy(
            simple_digital_pdf_file,
            paperless_dirs.originals_dir / "0000001.pdf",
        )
        shutil.copy(
            multi_page_images_pdf_file,
            paperless_dirs.archive_dir / "0000001.pdf",
        )
        shutil.copy(
            thumbnail_webp_file,
            paperless_dirs.thumbnail_dir / "0000001.webp",
        )

    return DocumentFactory(
        title="test",
        checksum="1093cf6e32adbd16b06969df09215d42c4a3a8938cc18b39455953f08d1ff2ab",
        archive_checksum="706124ecde3c31616992fa979caed17a726b1c9ccdba70e82a4ff796cea97ccf",
        content="test content",
        pk=1,
        filename="0000001.pdf",
        mime_type="application/pdf",
        archive_filename="0000001.pdf",
    )


@pytest.fixture
def remote_media(
    paperless_dirs: "PaperlessDirs",
    settings: "Settings",
) -> "Storage":
    """
    Store originals, archive versions and thumbnails in memory, as in an object
    storage. Files already in those directories are moved into it.
    """
    from django.core.files.storage import storages

    settings.STORAGES = {
        **settings.STORAGES,
        "media": {"BACKEND": "paperless_testing.storage.OverwritingInMemoryStorage"},
    }
    storage = storages["media"]
    for directory in (
        paperless_dirs.originals_dir,
        paperless_dirs.archive_dir,
        paperless_dirs.thumbnail_dir,
    ):
        for file in [p for p in directory.glob("**/*") if p.is_file()]:
            with file.open("rb") as f:
                storage.save(file.relative_to(paperless_dirs.media_dir).as_posix(), f)
            file.unlink()
    return storage


@pytest.fixture
def shared_nothing(
    remote_media: "Storage",
    settings: "Settings",
    mocker: "MockerFixture",
) -> "FakeRedis":
    """
    Instances share no file system, so shared state goes through the media
    storage and Redis, here an in-memory one.
    """
    from paperless_testing.redis import FakeRedis

    settings.SHARED_NOTHING = True
    redis = FakeRedis()
    mocker.patch("documents.shared_lock.redis_client", return_value=redis)
    return redis


@pytest.fixture
def remote_sample_doc(sample_doc: "Document", remote_media: "Storage") -> "Document":
    """sample_doc with its files in the in-memory media storage."""
    return sample_doc


@pytest.fixture
def _search_index(paperless_dirs: "PaperlessDirs") -> None:
    """Point the search backend at a fresh, empty index directory.

    paperless_dirs owns INDEX_DIR and resets the backend singleton on both
    sides of the test, so requesting it is all that is needed.
    """


@pytest.fixture
def searchable_document(_search_index: None) -> "Document":
    """One searchable document, for tests about what the search endpoint
    returns rather than about what it finds.
    """
    from documents.search import get_backend

    doc = DocumentFactory.create(title="quarterly invoice", content="acme corp")
    get_backend().add_or_update(doc)
    return doc


@pytest.fixture
def mock_zone_ocr_run(mocker: "MockerFixture") -> "MagicMock":
    """Patch the subprocess runner used by zone OCR (tesseract and pdftoppm)."""
    return mocker.patch("documents.zone_ocr.subprocess.run")
