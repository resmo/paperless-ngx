"""The S3 backend of the media storage."""

import boto3
import botocore.session
from storages.backends.s3 import S3Storage as BaseS3Storage

# Loads the model files of the services once per process instead of per thread
_core = botocore.session.get_session()
boto3.Session(botocore_session=_core)  # adds the boto3 data path
_loader = _core.get_component("data_loader")
_search_paths = len(_loader.search_paths)


class S3Storage(BaseS3Storage):
    """
    django-storages keeps a connection per thread and Django runs every request
    in a new thread, so each request creates a session. Reading the service model
    files took most of that time, now they are read once.
    """

    def _create_session(self):
        core = botocore.session.get_session()
        core.register_component("data_loader", _loader)
        if self.session_profile:
            session = boto3.Session(
                botocore_session=core,
                profile_name=self.session_profile,
            )
        else:
            session = boto3.Session(
                botocore_session=core,
                aws_access_key_id=self.access_key,
                aws_secret_access_key=self.secret_key,
                aws_session_token=self.security_token,
            )
        # Every new boto3 session appends its data path again
        del _loader.search_paths[_search_paths:]
        return session
