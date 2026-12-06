from __future__ import annotations

from datetime import UTC
from datetime import datetime
from typing import TYPE_CHECKING

import pytest
from django.core.files.base import ContentFile

from documents import media_storage
from documents.utils import compute_checksum

if TYPE_CHECKING:
    from django.core.files.storage import Storage
    from pytest_django.fixtures import Settings
    from pytest_mock import MockerFixture

    from paperless_testing.dirs import PaperlessDirs


@pytest.mark.usefixtures("paperless_dirs")
class TestLocalMedia:
    def test_local_copy_is_the_file_itself(self, paperless_dirs: PaperlessDirs):
        """
        GIVEN:
            - No media storage configured
        WHEN:
            - A local copy of an original is requested
        THEN:
            - The original itself is used, nothing is copied
        """
        original = paperless_dirs.originals_dir / "doc.pdf"
        original.write_bytes(b"content")

        with media_storage.local_copy(original) as local:
            assert local == original

        assert not media_storage.is_remote()

    def test_copy_creates_directories(self, paperless_dirs: PaperlessDirs):
        """
        GIVEN:
            - No media storage configured
        WHEN:
            - A scratch file is copied into a missing originals subdirectory
        THEN:
            - The directory is created and the scratch file is kept
        """
        scratch = paperless_dirs.scratch_dir / "doc.pdf"
        scratch.write_bytes(b"content")
        original = paperless_dirs.originals_dir / "sub" / "doc.pdf"

        media_storage.copy(scratch, original)

        assert original.read_bytes() == b"content"
        assert scratch.is_file()


class TestRemoteMedia:
    def test_copy_stores_the_file(
        self,
        paperless_dirs: PaperlessDirs,
        remote_media: Storage,
    ):
        """
        GIVEN:
            - A media storage
        WHEN:
            - A scratch file is copied to an original path
        THEN:
            - It is stored under its path relative to MEDIA_ROOT, not on disk
            - It can be read, sized and checksummed through its path
        """
        scratch = paperless_dirs.scratch_dir / "doc.pdf"
        scratch.write_bytes(b"content")
        original = paperless_dirs.originals_dir / "sub" / "doc.pdf"

        media_storage.copy(scratch, original)

        assert remote_media.exists("documents/originals/sub/doc.pdf")
        assert not original.exists()
        assert media_storage.exists(original)
        assert media_storage.size(original) == len(b"content")
        assert media_storage.checksum(original) == compute_checksum(scratch)
        with media_storage.open_file(original) as f:
            assert f.read() == b"content"

    def test_copy_replaces_a_stored_file(
        self,
        paperless_dirs: PaperlessDirs,
        remote_media: Storage,
    ):
        """
        GIVEN:
            - A stored thumbnail
        WHEN:
            - A new thumbnail is copied to its path
        THEN:
            - The stored thumbnail has the new content
        """
        remote_media.save("documents/thumbnails/0000001.webp", ContentFile(b"old"))
        scratch = paperless_dirs.scratch_dir / "thumb.webp"
        scratch.write_bytes(b"new")
        thumbnail = paperless_dirs.thumbnail_dir / "0000001.webp"

        media_storage.copy(scratch, thumbnail)

        with media_storage.open_file(thumbnail) as f:
            assert f.read() == b"new"

    def test_copy_refuses_a_storage_that_does_not_overwrite(
        self,
        paperless_dirs: PaperlessDirs,
        settings: Settings,
    ):
        """
        GIVEN:
            - A media storage that saves under a new name when the name is taken
        WHEN:
            - A file is copied to a stored path
        THEN:
            - OSError is raised and no second file is left behind
        """
        settings.STORAGES = {
            **settings.STORAGES,
            "media": {"BACKEND": "django.core.files.storage.InMemoryStorage"},
        }
        from django.core.files.storage import storages

        storage = storages["media"]
        storage.save("documents/originals/doc.pdf", ContentFile(b"old"))
        scratch = paperless_dirs.scratch_dir / "doc.pdf"
        scratch.write_bytes(b"new")

        with pytest.raises(OSError, match="must overwrite"):
            media_storage.copy(scratch, paperless_dirs.originals_dir / "doc.pdf")

        assert storage.listdir("documents/originals") == ([], ["doc.pdf"])

    def test_local_copy_downloads_with_the_same_name(
        self,
        paperless_dirs: PaperlessDirs,
        remote_media: Storage,
    ):
        """
        GIVEN:
            - A stored original
        WHEN:
            - A local copy is requested
        THEN:
            - A file with the same name, content and modification time exists
              in SCRATCH_DIR
            - It is removed afterwards
        """
        remote_media.save("documents/originals/doc.pdf", ContentFile(b"content"))

        with media_storage.local_copy(paperless_dirs.originals_dir / "doc.pdf") as f:
            assert f.name == "doc.pdf"
            assert f.is_relative_to(paperless_dirs.scratch_dir)
            assert f.read_bytes() == b"content"
            assert datetime.fromtimestamp(
                f.stat().st_mtime,
                tz=UTC,
            ) == remote_media.get_modified_time("documents/originals/doc.pdf")

        assert not f.exists()

    def test_move_within_the_storage(
        self,
        paperless_dirs: PaperlessDirs,
        remote_media: Storage,
    ):
        """
        GIVEN:
            - A stored original
        WHEN:
            - It is moved to a new path
        THEN:
            - Only the new object exists
        """
        remote_media.save("documents/originals/old.pdf", ContentFile(b"content"))

        media_storage.move(
            paperless_dirs.originals_dir / "old.pdf",
            paperless_dirs.originals_dir / "new" / "new.pdf",
        )

        assert not remote_media.exists("documents/originals/old.pdf")
        with remote_media.open("documents/originals/new/new.pdf") as f:
            assert f.read() == b"content"

    def test_move_out_of_the_storage(
        self,
        paperless_dirs: PaperlessDirs,
        remote_media: Storage,
        tmp_path,
    ):
        """
        GIVEN:
            - A stored original
        WHEN:
            - It is moved to a local directory, like the trash directory
        THEN:
            - It is a local file and no longer stored
        """
        remote_media.save("documents/originals/doc.pdf", ContentFile(b"content"))
        trash = tmp_path / "trash" / "doc.pdf"

        media_storage.move(paperless_dirs.originals_dir / "doc.pdf", trash)

        assert trash.read_bytes() == b"content"
        assert not remote_media.exists("documents/originals/doc.pdf")

    def test_other_paths_stay_local(
        self,
        paperless_dirs: PaperlessDirs,
        remote_media: Storage,
    ):
        """
        GIVEN:
            - A media storage
        WHEN:
            - A file in SCRATCH_DIR is moved to another local path
        THEN:
            - Nothing is stored
        """
        scratch = paperless_dirs.scratch_dir / "a.pdf"
        scratch.write_bytes(b"content")

        media_storage.move(scratch, paperless_dirs.scratch_dir / "b.pdf")

        assert (paperless_dirs.scratch_dir / "b.pdf").read_bytes() == b"content"
        assert remote_media.listdir("") == ([], [])

    def test_delete_and_iter_files(
        self,
        paperless_dirs: PaperlessDirs,
        remote_media: Storage,
    ):
        """
        GIVEN:
            - Stored originals, one in a subdirectory
        WHEN:
            - The files are listed, one is deleted, a missing one is deleted
        THEN:
            - The listing has the paths of both, then only the remaining one
        """
        remote_media.save("documents/originals/a.pdf", ContentFile(b"a"))
        remote_media.save("documents/originals/sub/b.pdf", ContentFile(b"b"))
        originals = paperless_dirs.originals_dir.resolve()

        assert set(media_storage.iter_files(paperless_dirs.originals_dir)) == {
            originals / "a.pdf",
            originals / "sub" / "b.pdf",
        }

        media_storage.delete(originals / "a.pdf")
        media_storage.delete(originals / "missing.pdf")

        assert list(media_storage.iter_files(paperless_dirs.originals_dir)) == [
            originals / "sub" / "b.pdf",
        ]
        assert list(media_storage.iter_files(paperless_dirs.archive_dir)) == []

    def test_backend_errors_are_os_errors(
        self,
        paperless_dirs: PaperlessDirs,
        remote_media: Storage,
        mocker: MockerFixture,
    ):
        """
        GIVEN:
            - A media storage failing with its own exception type
        WHEN:
            - A stored file is checked
        THEN:
            - OSError is raised, which callers already handle
        """
        mocker.patch.object(remote_media, "exists", side_effect=RuntimeError("down"))

        with pytest.raises(OSError, match="down"):
            media_storage.exists(paperless_dirs.originals_dir / "doc.pdf")
