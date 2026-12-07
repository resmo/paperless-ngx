import threading

from documents.s3_storage import S3Storage


def test_connections_of_all_threads_share_one_loader():
    storage = S3Storage(
        bucket_name="paperless",
        endpoint_url="http://127.0.0.1:9",
        region_name="us-east-1",
        access_key="key",
        secret_key="secret",
    )
    clients = []

    def connect():
        clients.append(storage.connection.meta.client)

    for _ in range(3):
        thread = threading.Thread(target=connect)
        thread.start()
        thread.join()

    assert len({id(client) for client in clients}) == 3
    loader = clients[0]._loader
    assert all(client._loader is loader for client in clients)
    # New sessions do not add the boto3 data path again
    assert len(loader.search_paths) == len(set(loader.search_paths))
    # The resource model is found through the shared loader
    assert storage.connection.Bucket("paperless").name == "paperless"
