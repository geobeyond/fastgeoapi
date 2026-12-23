"""obstore backend: real LocalStore on tmp_path, remote schemes at construction only."""

from unittest.mock import patch

import obstore
import pytest
from obstore.exceptions import GenericError
from obstore.store import HTTPStore

from fastgeoapi.provider.storage import load_store, split_source
from fastgeoapi.provider.storage.base import ObjectMeta, ObjectStore


@pytest.fixture
def local_store(tmp_path):
    (tmp_path / "pygeoapi-config.yml").write_bytes(b"server:\n  bind:\n    host: 0.0.0.0\n")
    return load_store(str(tmp_path))


def test_local_store_satisfies_protocol(local_store):
    assert isinstance(local_store, ObjectStore)


def test_get_returns_bytes(local_store):
    data = local_store.get("pygeoapi-config.yml")
    assert isinstance(data, bytes)
    assert data.startswith(b"server:")


@pytest.mark.asyncio
async def test_aget_returns_same_bytes(local_store):
    assert await local_store.aget("pygeoapi-config.yml") == local_store.get("pygeoapi-config.yml")


def test_head_returns_meta_with_etag(local_store):
    meta = local_store.head("pygeoapi-config.yml")
    assert isinstance(meta, ObjectMeta)
    assert meta.size > 0
    assert meta.etag  # LocalStore derives the etag from mtime+size


def test_etag_changes_when_object_changes(tmp_path):
    target = tmp_path / "pygeoapi-config.yml"
    target.write_bytes(b"server: {}\n")
    store = load_store(str(tmp_path))
    first = store.head("pygeoapi-config.yml").etag
    target.write_bytes(b"server: {}\nlogging: {}\n")  # different size => different etag
    assert store.head("pygeoapi-config.yml").etag != first


def test_missing_object_raises_file_not_found(local_store):
    with pytest.raises(FileNotFoundError):
        local_store.get("missing.yml")


@pytest.mark.parametrize(
    ("source", "base", "key"),
    [
        ("s3://bucket/dir/config.yml", "s3://bucket/dir/", "config.yml"),
        ("gs://bucket/config.yml", "gs://bucket/", "config.yml"),
        ("az://container/a/b/c.yml", "az://container/a/b/", "c.yml"),
    ],
)
def test_split_source_urls(source, base, key):
    assert split_source(source) == (base, key)


def test_an_http_object_below_a_path_is_asked_at_its_own_url():
    """An HTTP server may answer 404 to the double slash of a base ending in one."""
    from obstore.exceptions import GenericError

    base, key = split_source("http://127.0.0.1:9/prefix/archive.pmtiles")
    # Plain http is refused before any connection, with the URL it would have asked.
    with pytest.raises(GenericError) as error:
        load_store(base).head(key)
    assert "http://127.0.0.1:9/prefix/archive.pmtiles" in str(error.value)


def test_split_source_local_relative(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    base, key = split_source("pygeoapi-config.yml")
    assert key == "pygeoapi-config.yml"
    assert base == str(tmp_path)


def test_load_store_builds_s3_store_without_network():
    # Store construction contacts no network and needs no credentials.
    store = load_store("s3://no-such-bucket/prefix/")
    assert isinstance(store, ObjectStore)


def test_an_http_store_ignores_the_options_of_a_bucket():
    # A style at an https URL shares the store_options of an archive in a
    # bucket; the HTTP store takes no configuration, so they must not reach it.
    store = load_store(
        "https://example.org/styles/", {"region": "us-west-2", "skip_signature": True}
    )
    assert isinstance(store, ObjectStore)


def test_an_https_url_of_a_bucket_is_read_over_plain_https():
    """obstore takes an amazonaws.com URL for a bucket, and a bucket store signs every request."""
    store = load_store("https://overturemaps-extras-us-west-2.s3.us-west-2.amazonaws.com/tiles/x/")

    assert isinstance(store.backend, HTTPStore)


def test_put_roundtrip(tmp_path):
    store = load_store(str(tmp_path))
    store.put("artifact.yml", b"openapi: 3.0.2\n")
    assert store.get("artifact.yml") == b"openapi: 3.0.2\n"


@pytest.mark.asyncio
async def test_aput_roundtrip(tmp_path):
    store = load_store(str(tmp_path))
    await store.aput("artifact.yml", b"openapi: 3.0.2\n")
    assert await store.aget("artifact.yml") == b"openapi: 3.0.2\n"


def test_backend_is_the_wrapped_obstore_object(local_store):
    """Libraries that speak obstore natively (async-tiff) need the object itself."""
    assert type(local_store.backend).__module__.startswith("obstore")


def test_a_missing_local_folder_is_a_file_not_found_error(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_store(str(tmp_path / "missing"))


def test_a_listing_that_fails_is_an_os_error(local_store):
    with patch.object(obstore, "list", side_effect=GenericError("list request failed")):
        with pytest.raises(OSError, match="list request failed"):
            local_store.list_entries()


@pytest.mark.asyncio
async def test_an_async_listing_that_fails_is_an_os_error(local_store):
    with patch.object(obstore, "list", side_effect=GenericError("list request failed")):
        with pytest.raises(OSError, match="list request failed"):
            await local_store.alist_entries()
