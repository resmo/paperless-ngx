"""
Instances that share no file system (PAPERLESS_SHARED_NOTHING): whatever one
instance hands to another goes through the media storage, held in memory by
the remote_media fixture, and Redis, faked by the shared_nothing fixture.
"""

from __future__ import annotations

import datetime as dt
import io
import os
import shutil
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING

import pikepdf
import pytest
from django.core.files.storage import storages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import transaction

from documents import media_storage
from documents import tasks
from documents.classifier import DocumentClassifier
from documents.classifier import load_classifier
from documents.consumer import ConsumerError
from documents.data_models import ConsumableDocument
from documents.data_models import DocumentSource
from documents.models import Document
from documents.models import SearchIndexChange
from documents.models import ShareLink
from documents.models import ShareLinkBundle
from documents.search import TantivyBackend
from documents.search import _replica
from documents.search import get_backend
from documents.search import reset_backend
from documents.tests.test_consumer import CopyParser
from documents.tests.test_consumer import FaultyParser
from paperless.models import ApplicationConfiguration
from paperless_testing.factories import DocumentFactory
from paperless_testing.samples import SIMPLE_DIGITAL_PDF

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

    from django.core.files.storage import Storage
    from pytest_django.fixtures import Settings
    from pytest_mock import MockerFixture
    from rest_framework.test import APIClient

    from paperless_testing.dirs import PaperlessDirs
    from paperless_testing.redis import FakeRedis

SAMPLE_DIR = Path(__file__).parent / "samples"

# 2001-09-09, a modification time no test file has by chance
MTIME = 1_000_000_000


def _stored_names(directory: Path) -> list[str]:
    return [path.name for path in media_storage.iter_files(directory)]


def _file_to_consume(directory: Path, sample: Path = SIMPLE_DIGITAL_PDF) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    file = directory / "upload.pdf"
    shutil.copy(sample, file)
    os.utime(file, (MTIME, MTIME))
    return file


@pytest.mark.django_db
@pytest.mark.usefixtures("shared_nothing", "fake_progress_manager")
class TestHandOver:
    @pytest.fixture(autouse=True)
    def _parser(self, mocker: MockerFixture) -> None:
        mocker.patch(
            "documents.consumer.get_parser_registry",
        ).return_value.get_parser_for_file.return_value = CopyParser

    def test_files_to_consume_are_handed_over(self, paperless_dirs: PaperlessDirs):
        """
        GIVEN:
            - A file uploaded to one instance
        WHEN:
            - It is queued for consumption
        THEN:
            - It moved into the media storage, for any instance to consume
            - Its path and modification time are kept
        """
        file = _file_to_consume(paperless_dirs.scratch_dir / "upload")

        input_doc = ConsumableDocument(
            source=DocumentSource.ApiUpload,
            original_file=file,
        )

        assert not file.exists()
        assert input_doc.handed_over.endswith("/upload.pdf")
        assert _stored_names(media_storage.transfer_dir()) == ["upload.pdf"]
        assert input_doc.original_path == file
        assert input_doc.original_mtime == MTIME
        assert input_doc.mime_type == "application/pdf"

    def test_handed_over_files_are_consumed(
        self,
        paperless_dirs: PaperlessDirs,
        settings: Settings,
        tmp_path: Path,
    ):
        """
        GIVEN:
            - A file handed over for consumption, without a date in its content
        WHEN:
            - Another instance, with other directories, consumes it
        THEN:
            - The document is created, dated by the file's modification time
            - The handed over file is deleted
        """
        input_doc = ConsumableDocument(
            source=DocumentSource.ApiUpload,
            original_file=_file_to_consume(paperless_dirs.scratch_dir / "upload"),
        )
        media_root = tmp_path / "other" / "media"
        settings.MEDIA_ROOT = media_root
        settings.ORIGINALS_DIR = media_root / "documents" / "originals"
        settings.ARCHIVE_DIR = media_root / "documents" / "archive"
        settings.THUMBNAIL_DIR = media_root / "documents" / "thumbnails"

        tasks.consume_file(input_doc, None)

        document = Document.objects.get()
        assert document.original_filename == "upload.pdf"
        assert document.created == dt.date(2001, 9, 9)
        assert _stored_names(media_storage.transfer_dir()) == []

    def test_failed_files_are_kept(
        self,
        paperless_dirs: PaperlessDirs,
        mocker: MockerFixture,
    ):
        """
        GIVEN:
            - A file handed over for consumption
        WHEN:
            - Consuming it fails
        THEN:
            - The handed over file is kept, like a local file would be
        """
        mocker.patch(
            "documents.consumer.get_parser_registry",
        ).return_value.get_parser_for_file.return_value = FaultyParser
        input_doc = ConsumableDocument(
            source=DocumentSource.ApiUpload,
            original_file=_file_to_consume(paperless_dirs.scratch_dir / "upload"),
        )

        with pytest.raises(ConsumerError):
            tasks.consume_file(input_doc, None)

        assert _stored_names(media_storage.transfer_dir()) == ["upload.pdf"]

    def test_double_sided_scans_are_collated(
        self,
        paperless_dirs: PaperlessDirs,
        remote_media: Storage,
        settings: Settings,
        mocker: MockerFixture,
    ):
        """
        GIVEN:
            - Collation of double sided scans
        WHEN:
            - The odd and then the even pages are consumed, from the
              double sided subdirectory of the consumption dir
        THEN:
            - The odd pages wait in the media storage
            - The collated file is queued for consumption, handed over, as if
              consumed from the consumption dir
        """
        settings.CONSUMER_ENABLE_COLLATE_DOUBLE_SIDED = True
        double_sided_dir = paperless_dirs.consumption_dir / "double-sided"
        queued = mocker.patch.object(tasks.consume_file, "apply_async")

        for sample in ("double-sided-odd.pdf", "double-sided-even.pdf"):
            tasks.consume_file(
                ConsumableDocument(
                    source=DocumentSource.ConsumeFolder,
                    original_file=_file_to_consume(
                        double_sided_dir,
                        SAMPLE_DIR / sample,
                    ),
                ),
                None,
            )
            if sample == "double-sided-odd.pdf":
                assert remote_media.exists("shared/double-sided-staging.pdf")

        assert not remote_media.exists("shared/double-sided-staging.pdf")
        input_doc = queued.call_args.kwargs["kwargs"]["input_doc"]
        assert input_doc.original_path == (
            paperless_dirs.consumption_dir / "upload-collated.pdf"
        )
        assert _stored_names(media_storage.transfer_dir()) == ["upload-collated.pdf"]
        with (
            media_storage.taken_over(input_doc.handed_over, MTIME) as collated,
            pikepdf.open(collated) as pdf,
        ):
            assert len(pdf.pages) == 5


@pytest.mark.django_db
@pytest.mark.usefixtures("shared_nothing")
class TestClassifier:
    def test_model_is_shared(self, settings: Settings, mocker: MockerFixture):
        """
        GIVEN:
            - A model trained and saved by one instance
        WHEN:
            - Another instance, without the model file, loads it
            - And loads it again
        THEN:
            - The model is fetched from the media storage, only once
        """
        DocumentClassifier().save()
        settings.MODEL_FILE.unlink()
        copy = mocker.spy(media_storage, "copy")

        assert load_classifier(raise_exception=True) is not None
        assert load_classifier(raise_exception=True) is not None
        assert copy.call_count == 1

    def test_tampered_model_is_not_loaded(
        self,
        tmp_path: Path,
        mocker: MockerFixture,
    ):
        """
        GIVEN:
            - A stored model that was not signed with the secret key
        WHEN:
            - An instance loads the model
        THEN:
            - It is not unpickled, but deleted
        """
        stored = media_storage.shared_dir() / "classification_model.pickle"
        media_storage.copy(_file_to_consume(tmp_path), stored)
        unpickle = mocker.patch("documents.classifier.pickle.loads")

        assert load_classifier() is None
        unpickle.assert_not_called()
        assert not media_storage.exists(stored)

    def test_removed_model_is_not_used(self):
        """
        GIVEN:
            - A model saved by one instance
        WHEN:
            - Another instance removes it
        THEN:
            - The first instance does not use its local model anymore
        """
        DocumentClassifier().save()
        media_storage.delete(media_storage.shared_dir() / "classification_model.pickle")

        assert load_classifier() is None


@pytest.mark.django_db
class TestSharedFiles:
    def test_share_link_bundles_are_stored(
        self,
        remote_sample_doc: Document,
        remote_media: Storage,
        shared_nothing: FakeRedis,
        rest_api_client: APIClient,
    ):
        """
        GIVEN:
            - A share link bundle
        WHEN:
            - It is built, downloaded and deleted
        THEN:
            - Its file is in the media storage and served from there
        """
        bundle = ShareLinkBundle.objects.create(
            slug="shared",
            file_version=ShareLink.FileVersion.ORIGINAL,
        )
        bundle.documents.set([remote_sample_doc])

        tasks.build_share_link_bundle(bundle.pk)

        name = "documents/share_link_bundles/shared.zip"
        assert remote_media.exists(name)
        bundle.refresh_from_db()
        assert bundle.size_bytes == remote_media.size(name)
        response = rest_api_client.get("/share/shared/")
        assert response.status_code == 200
        with zipfile.ZipFile(io.BytesIO(b"".join(response.streaming_content))) as z:
            assert len(z.namelist()) == 1

        bundle.delete()

        assert not remote_media.exists(name)

    @pytest.mark.usefixtures("shared_nothing")
    def test_logo_is_shared(
        self,
        admin_client: APIClient,
        paperless_dirs: PaperlessDirs,
        settings: Settings,
    ):
        """
        GIVEN:
            - A logo uploaded to one instance
        WHEN:
            - Another instance, without the file, serves it
        THEN:
            - The logo is fetched from the media storage
        """
        # As in the settings; this replaces the media storage with a new one
        settings.STORAGES = {
            **settings.STORAGES,
            "default": {"BACKEND": "documents.media_storage.SharedFileSystemStorage"},
        }
        logo = (SAMPLE_DIR / "simple.jpg").read_bytes()
        config, _ = ApplicationConfiguration.objects.get_or_create()
        response = admin_client.patch(
            f"/api/config/{config.pk}/",
            {"app_logo": SimpleUploadedFile("simple.jpg", logo, "image/jpeg")},
            format="multipart",
        )
        assert response.status_code == 200
        assert storages["media"].exists("shared/logo/simple.jpg")
        shutil.rmtree(paperless_dirs.media_dir / "logo")

        response = admin_client.get("/logo/simple.jpg")

        assert response.status_code == 200
        with storages["media"].open("shared/logo/simple.jpg") as f:
            assert b"".join(response.streaming_content) == f.read()


# Real transactions: changes of the index are added once they are committed
@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("shared_nothing")
class TestSearchIndex:
    """Instances, each with its own copy of the index."""

    @pytest.fixture
    def new_instance(self, tmp_path: Path) -> Iterator[Callable[[], TantivyBackend]]:
        backends: list[TantivyBackend] = []

        def start() -> TantivyBackend:
            backend = TantivyBackend(path=tmp_path / f"instance-{len(backends)}")
            backend.open()
            backends.append(backend)
            return backend

        yield start
        for backend in backends:
            backend.close()

    @pytest.fixture
    def instances(
        self,
        new_instance: Callable[[], TantivyBackend],
    ) -> list[TantivyBackend]:
        return [new_instance(), new_instance()]

    def test_writes_reach_other_instances(self, instances: list[TantivyBackend]):
        """
        GIVEN:
            - Two instances
        WHEN:
            - Each indexes a document, then one deletes the other's
        THEN:
            - Both instances find what the other wrote, and miss what it deleted
        """
        a, b = instances
        first = DocumentFactory(content="apple")
        second = DocumentFactory(content="banana")

        a.add_or_update(first)
        b.add_or_update(second)

        for backend in instances:
            assert backend.search_ids("apple", None) == [first.pk]
            assert backend.search_ids("banana", None) == [second.pk]

        a.remove(second.pk)

        assert b.search_ids("banana", None) == []
        assert b.search_ids("apple", None) == [first.pk]

    def test_changes_reach_others_once_committed(
        self,
        instances: list[TantivyBackend],
    ):
        """
        GIVEN:
            - Two instances
        WHEN:
            - One indexes a document in a transaction
        THEN:
            - The other finds it once the transaction is committed, not before
        """
        a, b = instances
        document = DocumentFactory(content="apple")

        with transaction.atomic():
            a.add_or_update(document)
            assert b.search_ids("apple", None) == []

        assert b.search_ids("apple", None) == [document.pk]

    def test_failing_to_record_runs_later_commit_hooks(
        self,
        instances: list[TantivyBackend],
        mocker: MockerFixture,
    ):
        """
        GIVEN:
            - Recording index changes fails, as when Redis is down
        WHEN:
            - A transaction indexes a document and registers another commit hook
        THEN:
            - The commit succeeds and the other hook still runs
        """
        a, _ = instances
        mocker.patch.object(_replica, "_record", side_effect=ConnectionError)
        hook = mocker.Mock()

        with transaction.atomic():
            a.add_or_update(DocumentFactory(content="apple"))
            transaction.on_commit(hook)

        hook.assert_called_once()

    def test_catches_up_in_batches(
        self,
        instances: list[TantivyBackend],
        mocker: MockerFixture,
    ):
        """
        GIVEN:
            - More changes than one call applies
        WHEN:
            - Another instance searches twice
        THEN:
            - The first search applies one batch, the second the rest
        """
        a, b = instances
        mocker.patch.object(_replica, "_BATCH_SIZE", 2)
        for _ in range(3):
            a.add_or_update(DocumentFactory(content="apple"))

        assert len(b.search_ids("apple", None)) == 2
        assert len(b.search_ids("apple", None)) == 3

    def test_changes_deleted_while_catching_up_load_the_snapshot(
        self,
        instances: list[TantivyBackend],
        mocker: MockerFixture,
    ):
        """
        GIVEN:
            - A copy lacking changes
        WHEN:
            - Another instance stores a snapshot and deletes them, just before
              the copy reads them
        THEN:
            - The copy loads the snapshot instead of skipping them
        """
        a, b = instances
        documents = [DocumentFactory(content="apple") for _ in range(3)]
        a.add_or_update(documents[0])
        assert b.search_ids("apple", None) == [documents[0].pk]
        a.add_or_update(documents[1])
        a.add_or_update(documents[2])
        changes_after = _replica._changes_after
        patched = mocker.patch.object(_replica, "_changes_after")

        def snapshot_first(change_id: int):
            if patched.call_count == 1:
                _replica.snapshot(a)
            return changes_after(change_id)

        patched.side_effect = snapshot_first

        assert sorted(b.search_ids("apple", None)) == sorted(d.pk for d in documents)

    def test_new_instance_starts_from_the_snapshot(
        self,
        instances: list[TantivyBackend],
        new_instance: Callable[[], TantivyBackend],
    ):
        """
        GIVEN:
            - Documents indexed before the daily snapshot, and one after it
        WHEN:
            - A new instance and one that has not searched since start search
        THEN:
            - Both find all documents
            - The changes the snapshot covers are deleted
        """
        a, b = instances
        documents = [DocumentFactory(content="apple") for _ in range(3)]
        a.add_or_update(documents[0])
        a.add_or_update(documents[1])

        tasks.index_optimize()
        a.add_or_update(documents[2])

        assert SearchIndexChange.objects.count() == 2
        expected = sorted(document.pk for document in documents)
        for backend in (new_instance(), b):
            assert sorted(backend.search_ids("apple", None)) == expected

    def test_rebuild_reaches_other_instances(
        self,
        instances: list[TantivyBackend],
        new_instance: Callable[[], TantivyBackend],
    ):
        """
        GIVEN:
            - An indexed document
        WHEN:
            - One instance rebuilds the index without it
            - A new instance starts
        THEN:
            - No instance finds the document anymore
        """
        a, b = instances
        removed = DocumentFactory(content="apple")
        a.add_or_update(removed)
        assert b.search_ids("apple", None) == [removed.pk]
        kept = DocumentFactory(content="apple")

        b.rebuild(Document.objects.filter(pk=kept.pk))

        for backend in (a, b, new_instance()):
            assert backend.search_ids("apple", None) == [kept.pk]

    def test_new_instance_loads_instead_of_rebuilding(
        self,
        instances: list[TantivyBackend],
        settings: Settings,
        tmp_path: Path,
    ):
        """
        GIVEN:
            - The index of one instance
        WHEN:
            - Two new instances check at startup whether to rebuild their index
        THEN:
            - The first builds it, as no instance stored it yet
            - The second loads it
        """
        a, _ = instances
        document = DocumentFactory(content="apple")
        a.add_or_update(document)
        outputs = []

        for name in ("first", "second"):
            settings.INDEX_DIR = tmp_path / name
            reset_backend()
            stdout = io.StringIO()
            call_command("document_index", "reindex", "--if-needed", stdout=stdout)
            outputs.append(stdout.getvalue())

        assert "up to date" not in outputs[0]
        assert "up to date" in outputs[1]
        assert get_backend().search_ids("apple", None) == [document.pk]

    def test_copy_ahead_of_the_database_loads_the_snapshot(
        self,
        instances: list[TantivyBackend],
        caplog: pytest.LogCaptureFixture,
    ):
        """
        GIVEN:
            - A snapshot
            - A copy that applied changes the database does not have, as after
              restoring an older backup of it
        WHEN:
            - Another document is indexed, and the copy searches
        THEN:
            - It loads the snapshot and applies the changes after it
        """
        a, b = instances
        document = DocumentFactory(content="apple")
        a.add_or_update(document)
        tasks.index_optimize()
        (b._path / ".applied-change").write_text("1000000")
        later = DocumentFactory(content="apple")
        a.add_or_update(later)

        assert sorted(b.search_ids("apple", None)) == sorted([document.pk, later.pk])
        assert "ahead of the database" in caplog.text

    def test_snapshot_failing_to_load_is_loaded_later(
        self,
        new_instance: Callable[[], TantivyBackend],
        mocker: MockerFixture,
    ):
        """
        GIVEN:
            - A snapshot
        WHEN:
            - A new instance cannot load it
        THEN:
            - It searches its empty copy, and loads the snapshot on the next search
        """
        document = DocumentFactory(content="apple")
        get_backend().add_or_update(document)
        tasks.index_optimize()
        failing = mocker.patch.object(
            media_storage,
            "copy",
            side_effect=OSError("down"),
        )

        c = new_instance()
        assert c.search_ids("apple", None) == []

        mocker.stop(failing)
        assert c.search_ids("apple", None) == [document.pk]
