"""An in-memory stand-in for an object storage used as the media storage."""

from __future__ import annotations

from django.core.files.storage import InMemoryStorage


class OverwritingInMemoryStorage(InMemoryStorage):
    """InMemoryStorage that replaces a file on save, like S3Storage does."""

    def get_available_name(self, name, max_length=None):
        return name
