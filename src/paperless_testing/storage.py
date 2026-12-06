"""An in-memory stand-in for an object storage used as the media storage."""

from __future__ import annotations

from django.core.files.base import ContentFile
from django.core.files.storage import InMemoryStorage


class OverwritingInMemoryStorage(InMemoryStorage):
    """
    InMemoryStorage that, like S3Storage, replaces a file on save and opens an
    independent file object each time a file is read.
    """

    def get_available_name(self, name, max_length=None):
        return name

    def _save(self, name, content):
        # The base class writes into the existing file without truncating it
        self.delete(name)
        return super()._save(name, content)

    def _open(self, name, mode="rb"):
        node = super()._open(name, mode)
        if "w" in mode:
            return node
        return ContentFile(node.file.getvalue(), name=name)
