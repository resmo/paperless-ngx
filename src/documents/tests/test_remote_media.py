"""
Document files in a media storage, as with an object storage like S3. The
remote_media fixture keeps them in memory, so nothing may touch the media
directories on disk.
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING

import pikepdf
import pytest
from django.core.files import File
from django.core.files.base import ContentFile
from django.core.files.storage import storages
from django.core.management import call_command
from django.db import DatabaseError

from documents import bulk_edit
from documents import tasks
from documents.file_moves import move_files_for_document
from documents.management.commands.document_thumbnails import _process_document
from documents.models import Document
from documents.sanity_checker import check_sanity
from documents.tasks import empty_trash
from documents.tests.test_consumer import CopyParser
from documents.utils import compute_checksum
from paperless_testing.factories import DocumentFactory

if TYPE_CHECKING:
    from django.core.files.storage import Storage
    from pytest_django.fixtures import Settings
    from pytest_mock import MockerFixture
    from rest_framework.test import APIClient


def _stored_pdf(remote_media: Storage, pk: int, sample: Path) -> Document:
    """A PDF document whose original, a copy of sample, is stored."""
    filename = f"{pk:07}.pdf"
    with sample.open("rb") as f:
        remote_media.save(f"documents/originals/{filename}", File(f))
    return DocumentFactory(
        pk=pk,
        title=f"document {pk}",
        checksum=compute_checksum(sample),
        filename=filename,
        mime_type="application/pdf",
    )


@pytest.mark.django_db
class TestServeFiles:
    def test_download_original_and_archive(
        self,
        admin_client: APIClient,
        remote_sample_doc: Document,
        remote_media: Storage,
    ):
        """
        GIVEN:
            - A document with its original and archive version stored
        WHEN:
            - Both are downloaded
        THEN:
            - The stored content is returned
        """
        response = admin_client.get(
            f"/api/documents/{remote_sample_doc.pk}/download/?original=true",
        )
        assert response.status_code == 200
        with remote_media.open("documents/originals/0000001.pdf") as f:
            assert b"".join(response.streaming_content) == f.read()

        response = admin_client.get(
            f"/api/documents/{remote_sample_doc.pk}/download/",
        )
        assert response.status_code == 200
        with remote_media.open("documents/archive/0000001.pdf") as f:
            assert b"".join(response.streaming_content) == f.read()

    def test_thumbnail(
        self,
        admin_client: APIClient,
        remote_sample_doc: Document,
        remote_media: Storage,
    ):
        """
        GIVEN:
            - A document with its thumbnail stored
        WHEN:
            - The thumbnail is requested
        THEN:
            - The stored thumbnail is returned with a Last-Modified header
        """
        response = admin_client.get(f"/api/documents/{remote_sample_doc.pk}/thumb/")

        assert response.status_code == 200
        assert "Last-Modified" in response
        with remote_media.open("documents/thumbnails/0000001.webp") as f:
            assert b"".join(response.streaming_content) == f.read()

    def test_thumbnail_revalidation_uses_the_cache(
        self,
        admin_client: APIClient,
        remote_sample_doc: Document,
        remote_media: Storage,
        mocker: MockerFixture,
    ):
        """
        GIVEN:
            - A thumbnail that was requested before
        WHEN:
            - It is requested again with its Last-Modified date
        THEN:
            - Not Modified is returned without asking the storage
        """
        url = f"/api/documents/{remote_sample_doc.pk}/thumb/"
        last_modified = admin_client.get(url)["Last-Modified"]
        exists = mocker.spy(remote_media, "exists")
        modified_time = mocker.spy(remote_media, "get_modified_time")

        response = admin_client.get(url, headers={"If-Modified-Since": last_modified})

        assert response.status_code == 304
        exists.assert_not_called()
        modified_time.assert_not_called()

    def test_missing_thumbnail(
        self,
        admin_client: APIClient,
        remote_sample_doc: Document,
        remote_media: Storage,
    ):
        """
        GIVEN:
            - A document whose thumbnail is not stored
        WHEN:
            - The thumbnail is requested
        THEN:
            - Not Found is returned
        """
        remote_media.delete("documents/thumbnails/0000001.webp")

        response = admin_client.get(f"/api/documents/{remote_sample_doc.pk}/thumb/")

        assert response.status_code == 404

    def test_metadata(
        self,
        admin_client: APIClient,
        remote_sample_doc: Document,
        remote_media: Storage,
    ):
        """
        GIVEN:
            - A document with its files stored
        WHEN:
            - Its metadata is requested
        THEN:
            - Sizes and file metadata are read from the stored files
        """
        response = admin_client.get(
            f"/api/documents/{remote_sample_doc.pk}/metadata/",
        )

        assert response.status_code == 200
        assert response.data["original_size"] == remote_media.size(
            "documents/originals/0000001.pdf",
        )
        assert response.data["archive_size"] == remote_media.size(
            "documents/archive/0000001.pdf",
        )
        assert response.data["original_metadata"]

    def test_bulk_download(
        self,
        admin_client: APIClient,
        remote_sample_doc: Document,
    ):
        """
        GIVEN:
            - A document with its files stored
        WHEN:
            - Original and archive version are downloaded as zip
        THEN:
            - The zip holds both files
        """
        response = admin_client.post(
            "/api/documents/bulk_download/",
            {"documents": [remote_sample_doc.pk], "content": "both"},
            format="json",
        )

        assert response.status_code == 200
        with zipfile.ZipFile(io.BytesIO(b"".join(response.streaming_content))) as z:
            assert len(z.namelist()) == 2


@pytest.mark.django_db
class TestMoveFiles:
    def test_rename(
        self,
        remote_sample_doc: Document,
        remote_media: Storage,
        settings: Settings,
    ):
        """
        GIVEN:
            - A document with its files stored and a filename format
        WHEN:
            - Its title changes and its files are moved
        THEN:
            - The stored files are renamed
        """
        settings.FILENAME_FORMAT = "{title}"
        Document.objects.filter(pk=remote_sample_doc.pk).update(title="renamed")

        move_files_for_document(remote_sample_doc.pk)

        remote_sample_doc.refresh_from_db()
        assert remote_sample_doc.filename == "renamed.pdf"
        assert remote_sample_doc.archive_filename == "renamed.pdf"
        assert remote_media.listdir("documents/originals") == ([], ["renamed.pdf"])
        assert remote_media.listdir("documents/archive") == ([], ["renamed.pdf"])

    def test_rename_to_a_taken_name(
        self,
        remote_sample_doc: Document,
        remote_media: Storage,
        settings: Settings,
    ):
        """
        GIVEN:
            - A stored file at the name the document's original would get
        WHEN:
            - The document's files are moved
        THEN:
            - The original gets a unique name and the other file is kept
        """
        settings.FILENAME_FORMAT = "{title}"
        remote_media.save("documents/originals/renamed.pdf", ContentFile(b"other"))
        Document.objects.filter(pk=remote_sample_doc.pk).update(title="renamed")

        move_files_for_document(remote_sample_doc.pk)

        remote_sample_doc.refresh_from_db()
        assert remote_sample_doc.filename == "renamed_01.pdf"
        with remote_media.open("documents/originals/renamed.pdf") as f:
            assert f.read() == b"other"
        assert remote_media.exists("documents/originals/renamed_01.pdf")

    def test_failed_archive_upload_restores_the_original(
        self,
        remote_sample_doc: Document,
        remote_media: Storage,
        settings: Settings,
        mocker: MockerFixture,
    ):
        """
        GIVEN:
            - A document with its files stored and a filename format
        WHEN:
            - Its files are moved and uploading the archive under its new name
              fails after the original was renamed
        THEN:
            - The original is renamed back, both files keep their old names
              and content, and the database is unchanged
        """
        settings.FILENAME_FORMAT = "{title}"
        Document.objects.filter(pk=remote_sample_doc.pk).update(title="renamed")
        save = remote_media.save

        def failing_save(name, content, *args, **kwargs):
            if name == "documents/archive/renamed.pdf":
                raise RuntimeError("upload failed")
            return save(name, content, *args, **kwargs)

        mocker.patch.object(remote_media, "save", side_effect=failing_save)

        move_files_for_document(remote_sample_doc.pk)

        remote_sample_doc.refresh_from_db()
        assert remote_sample_doc.filename == "0000001.pdf"
        assert remote_sample_doc.archive_filename == "0000001.pdf"
        assert remote_media.listdir("documents/originals") == ([], ["0000001.pdf"])
        assert remote_media.listdir("documents/archive") == ([], ["0000001.pdf"])
        assert not check_sanity().has_error

    def test_database_error_restores_both_files(
        self,
        remote_sample_doc: Document,
        remote_media: Storage,
        settings: Settings,
        mocker: MockerFixture,
    ):
        """
        GIVEN:
            - A document with its files stored and a filename format
        WHEN:
            - Its files are moved and the database update afterwards fails
        THEN:
            - Both stored files are renamed back and keep their content
        """
        settings.FILENAME_FORMAT = "{title}"
        Document.objects.filter(pk=remote_sample_doc.pk).update(title="renamed")
        failing_update = mocker.patch.object(
            Document.global_objects,
            "filter",
            side_effect=DatabaseError("write failed"),
        )

        move_files_for_document(remote_sample_doc.pk)
        mocker.stop(failing_update)

        assert remote_media.listdir("documents/originals") == ([], ["0000001.pdf"])
        assert remote_media.listdir("documents/archive") == ([], ["0000001.pdf"])
        assert not check_sanity().has_error


@pytest.mark.django_db
class TestDeleteFiles:
    def test_empty_trash_deletes_stored_files(
        self,
        remote_sample_doc: Document,
        remote_media: Storage,
    ):
        """
        GIVEN:
            - A trashed document with its files stored
        WHEN:
            - The trash is emptied
        THEN:
            - Its stored files are deleted
        """
        remote_sample_doc.delete()
        empty_trash([remote_sample_doc.pk])

        assert remote_media.listdir("documents/originals") == ([], [])
        assert remote_media.listdir("documents/archive") == ([], [])
        assert remote_media.listdir("documents/thumbnails") == ([], [])

    def test_empty_trash_moves_original_to_trash_dir(
        self,
        remote_sample_doc: Document,
        remote_media: Storage,
        settings: Settings,
        tmp_path: Path,
    ):
        """
        GIVEN:
            - A trashed document with its files stored and an EMPTY_TRASH_DIR
        WHEN:
            - The trash is emptied
        THEN:
            - The original is downloaded into EMPTY_TRASH_DIR and deleted
        """
        settings.EMPTY_TRASH_DIR = tmp_path / "trash"
        with remote_media.open("documents/originals/0000001.pdf") as f:
            original = f.read()

        remote_sample_doc.delete()
        empty_trash([remote_sample_doc.pk])

        assert (tmp_path / "trash" / "0000001.pdf").read_bytes() == original
        assert remote_media.listdir("documents/originals") == ([], [])


@pytest.mark.django_db
class TestProcessFiles:
    def test_reprocess(
        self,
        remote_sample_doc: Document,
        remote_media: Storage,
        settings: Settings,
        mocker: MockerFixture,
    ):
        """
        GIVEN:
            - A document with its files stored, whose move to a new directory
              has not run yet
        WHEN:
            - It is reprocessed by a parser making the original its archive
        THEN:
            - The parser read the stored original
            - The new archive is stored at the new name, the old one is gone
            - A new thumbnail is stored
        """
        settings.FILENAME_FORMAT = "new/{title}"
        settings.ARCHIVE_FILE_GENERATION = "always"
        mocker.patch(
            "documents.tasks.get_parser_registry",
        ).return_value.get_parser_for_file.return_value = CopyParser
        remote_media.delete("documents/thumbnails/0000001.webp")

        tasks.update_document_content_maybe_archive_file(remote_sample_doc.pk)

        remote_sample_doc.refresh_from_db()
        assert remote_sample_doc.content == "The text"
        assert remote_sample_doc.archive_filename == "new/0000001.pdf"
        assert remote_sample_doc.archive_checksum == remote_sample_doc.checksum
        assert remote_media.listdir("documents/archive") == (["new"], [])
        assert remote_media.exists("documents/thumbnails/0000001.webp")

    def test_regenerate_thumbnail(
        self,
        remote_sample_doc: Document,
        remote_media: Storage,
    ):
        """
        GIVEN:
            - A document with its files stored
        WHEN:
            - Its thumbnail is regenerated
        THEN:
            - The new thumbnail is stored
        """
        remote_media.delete("documents/thumbnails/0000001.webp")

        _process_document(remote_sample_doc.pk)

        assert remote_media.size("documents/thumbnails/0000001.webp") > 0

    def test_rotate(
        self,
        remote_sample_doc: Document,
        mocker: MockerFixture,
    ):
        """
        GIVEN:
            - A document with its original stored
        WHEN:
            - It is rotated
        THEN:
            - A rotated PDF of the stored original is queued as a new version
        """
        consume = mocker.patch("documents.tasks.consume_file.apply_async")

        bulk_edit.rotate([remote_sample_doc.pk], 90)

        rotated = consume.call_args.kwargs["kwargs"]["input_doc"].original_file
        with pikepdf.open(rotated) as pdf:
            assert pdf.pages[0].obj.get("/Rotate") == 90

    def test_merge(
        self,
        remote_sample_doc: Document,
        remote_media: Storage,
        multi_page_digital_pdf_file: Path,
        mocker: MockerFixture,
    ):
        """
        GIVEN:
            - A one page and a three page document with their originals stored
        WHEN:
            - They are merged
        THEN:
            - A PDF with the pages of both stored originals is queued
        """
        other = _stored_pdf(remote_media, 2, multi_page_digital_pdf_file)
        consume = mocker.patch("documents.tasks.consume_file.s")

        bulk_edit.merge([remote_sample_doc.pk, other.pk])

        merged = consume.call_args.kwargs["input_doc"].original_file
        with pikepdf.open(merged) as pdf:
            assert len(pdf.pages) == 4

    def test_split(
        self,
        remote_media: Storage,
        multi_page_digital_pdf_file: Path,
        mocker: MockerFixture,
    ):
        """
        GIVEN:
            - A three page document with its original stored
        WHEN:
            - It is split after the second page
        THEN:
            - Two PDFs with the pages of the stored original are queued
        """
        document = _stored_pdf(remote_media, 2, multi_page_digital_pdf_file)
        consume = mocker.patch("documents.tasks.consume_file.s")
        mocker.patch("documents.bulk_edit.group")

        bulk_edit.split([document.pk], [[1, 2], [3]])

        page_counts = []
        for call in consume.call_args_list:
            with pikepdf.open(call.kwargs["input_doc"].original_file) as pdf:
                page_counts.append(len(pdf.pages))
        assert page_counts == [2, 1]

    def test_remove_password(
        self,
        remote_media: Storage,
        mocker: MockerFixture,
    ):
        """
        GIVEN:
            - A document with its password protected original stored
        WHEN:
            - Its password is removed
        THEN:
            - An unprotected PDF of the stored original is queued as a new version
        """
        document = _stored_pdf(
            remote_media,
            2,
            Path(__file__).parent / "samples" / "password-is-test.pdf",
        )
        consume = mocker.patch("documents.tasks.consume_file.apply_async")

        bulk_edit.remove_password([document.pk], password="test", update_document=True)

        unprotected = consume.call_args.kwargs["kwargs"]["input_doc"].original_file
        with pikepdf.open(unprotected) as pdf:
            assert not pdf.is_encrypted


@pytest.mark.django_db
class TestCheckExportImport:
    def test_sanity_check(
        self,
        remote_sample_doc: Document,
        remote_media: Storage,
    ):
        """
        GIVEN:
            - A document with its files stored and an unknown stored file
        WHEN:
            - The sanity checker runs
        THEN:
            - The document's stored files pass the checks
            - The unknown file is reported as orphaned
        """
        remote_media.save("documents/originals/orphan.pdf", ContentFile(b"orphan"))

        messages = check_sanity()

        assert not messages.has_error
        assert messages.has_warning
        assert "orphan.pdf" in str(messages[None])

    def test_sanity_check_finds_wrong_checksum(
        self,
        remote_sample_doc: Document,
        remote_media: Storage,
    ):
        """
        GIVEN:
            - A document whose stored original was changed
        WHEN:
            - The sanity checker runs
        THEN:
            - The checksum mismatch is reported
        """
        remote_media.save("documents/originals/0000001.pdf", ContentFile(b"changed"))

        assert check_sanity().has_error

    def test_export_and_import(
        self,
        remote_sample_doc: Document,
        remote_media: Storage,
        settings: Settings,
        tmp_path_factory: pytest.TempPathFactory,
    ):
        """
        GIVEN:
            - A document with its files stored
        WHEN:
            - It is exported and imported into an empty media storage
        THEN:
            - The export holds its files
            - The import stores them again and they pass the sanity checker
        """
        export_dir = tmp_path_factory.mktemp("export")
        call_command("document_exporter", export_dir, skip_checks=True)

        exported = sorted(p.suffix for p in export_dir.rglob("*") if p.is_file())
        assert exported.count(".pdf") == 2
        assert exported.count(".webp") == 1

        Document.objects.all().delete()
        # A new storage backend instance, without any files
        settings.STORAGES = {**settings.STORAGES}
        call_command(
            "document_importer",
            "--no-progress-bar",
            export_dir,
            skip_checks=True,
        )

        new_storage = storages["media"]
        assert new_storage is not remote_media
        assert new_storage.exists("documents/originals/0000001.pdf")
        assert new_storage.exists("documents/archive/0000001.pdf")
        assert new_storage.exists("documents/thumbnails/0000001.webp")
        assert not check_sanity().has_error
