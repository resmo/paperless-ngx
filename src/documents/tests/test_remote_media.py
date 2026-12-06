"""
Document files in a media storage, as with an object storage like S3. The
remote_media fixture keeps them in memory, so nothing may touch the media
directories on disk.
"""

from __future__ import annotations

import io
import zipfile
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from django.core.files.storage import Storage
    from rest_framework.test import APIClient

    from documents.models import Document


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
