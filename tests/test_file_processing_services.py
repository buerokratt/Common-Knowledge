"""file-processing services keep keys and local paths in bounds.

The S3 client is replaced with an in-memory fake, so no store is needed. The
settings are read once, at import, so the module-scoped ``fp`` fixture sets the
environment and the working directory (to skip the repo's own ``.env``) first.
"""

import hashlib
import importlib
import io
import zipfile
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import TYPE_CHECKING, BinaryIO, Callable

import pytest

if TYPE_CHECKING:
    from app.services.s3_provider import S3Provider

TARGET_PREFIX = "uploads/scrapped-data/agency/"


class FakePaginator:
    def __init__(self, keys: list[str]) -> None:
        self._keys = keys

    def paginate(self, Bucket: str, Prefix: str) -> list[dict[str, object]]:  # noqa: N803
        modified = datetime(2026, 1, 1, tzinfo=timezone.utc)
        contents = [
            {"Key": key, "Size": 1, "LastModified": modified}
            for key in self._keys
            if key.startswith(Prefix)
        ]
        return [{"Contents": contents}] if contents else [{}]


class FakeS3Client:
    """Records every call; downloads write a small file."""

    def __init__(self, keys: list[str] | None = None) -> None:
        self.keys = keys or []
        self.calls: list[tuple[str, tuple[object, ...]]] = []

    def get_paginator(self, name: str) -> FakePaginator:
        self.calls.append(("get_paginator", (name,)))
        return FakePaginator(self.keys)

    def download_file(self, bucket: str, key: str, local_path: str) -> None:
        self.calls.append(("download_file", (bucket, key, local_path)))
        Path(local_path).write_text(key)

    def __getattr__(self, name: str) -> Callable[..., None]:
        def record(*args: object, **kwargs: object) -> None:
            self.calls.append((name, args + tuple(kwargs.items())))

        return record


@pytest.fixture(scope="module")
def fp(tmp_path_factory: pytest.TempPathFactory) -> Iterator[SimpleNamespace]:
    root = tmp_path_factory.mktemp("file_processing")
    source = root / "source"
    scraped = root / "scraped"
    source.mkdir()
    scraped.mkdir()
    with pytest.MonkeyPatch.context() as mp:
        mp.chdir(root)
        mp.setenv("AWS_ACCESS_KEY_ID", "test")
        mp.setenv("AWS_SECRET_ACCESS_KEY", "test")
        mp.setenv("S3_BUCKET_NAME", "bucket")
        mp.setenv("S3_ENDPOINT_URL", "http://s3.test.invalid")
        mp.setenv("SOURCE_PATH", str(source))
        mp.setenv("SCRAPED_DIRECTORY", str(scraped))
        # blob_storage imports s3_provider at its end; load it first, as the
        # app does, or the import is circular.
        importlib.import_module("app.services.blob_storage")
        s3_provider: ModuleType = importlib.import_module("app.services.s3_provider")
        download_service: ModuleType = importlib.import_module(
            "app.services.download_service"
        )
        upload_service: ModuleType = importlib.import_module(
            "app.services.upload_service"
        )
        zip_service: ModuleType = importlib.import_module("app.services.zip_service")
        move_service: ModuleType = importlib.import_module("app.services.move_service")
        schemas: ModuleType = importlib.import_module("app.schemas")
        config: ModuleType = importlib.import_module("app.core.config")
    yield SimpleNamespace(
        root=root,
        source=source,
        scraped=scraped,
        s3_provider=s3_provider,
        download_service=download_service,
        upload_service=upload_service,
        zip_service=zip_service,
        move_service=move_service,
        schemas=schemas,
        settings=config.settings,
    )


MODIFIED = datetime(2026, 1, 1, tzinfo=timezone.utc)


class MemoryPaginator:
    def __init__(self, objects: dict[str, bytes]) -> None:
        self._objects = objects

    def paginate(self, Bucket: str, Prefix: str) -> list[dict[str, object]]:  # noqa: N803
        contents = [
            {"Key": key, "Size": len(body), "LastModified": MODIFIED}
            for key, body in sorted(self._objects.items())
            if key.startswith(Prefix)
        ]
        return [{"Contents": contents}] if contents else [{}]


class MemoryS3Client:
    """A small in-memory bucket with the calls the move and zip code use."""

    def __init__(self, objects: dict[str, bytes] | None = None) -> None:
        self.objects: dict[str, bytes] = dict(objects or {})
        self.calls: list[str] = []
        self.truncate_copies = False
        self.fail_deletes: set[str] = set()
        self.fail_downloads: set[str] = set()
        self.presign_params: list[dict[str, object]] = []

    def _missing(self, operation: str) -> Exception:
        from botocore.exceptions import ClientError

        return ClientError(
            {"Error": {"Code": "404", "Message": "Not Found"}}, operation
        )

    def get_paginator(self, name: str) -> MemoryPaginator:
        self.calls.append("get_paginator")
        return MemoryPaginator(self.objects)

    def head_object(self, Bucket: str, Key: str) -> dict[str, int]:  # noqa: N803
        self.calls.append("head_object")
        if Key not in self.objects:
            raise self._missing("HeadObject")
        return {"ContentLength": len(self.objects[Key])}

    def copy_object(
        self,
        CopySource: dict[str, str],  # noqa: N803
        Bucket: str,  # noqa: N803
        Key: str,  # noqa: N803
    ) -> None:
        self.calls.append("copy_object")
        body = self.objects[CopySource["Key"]]
        self.objects[Key] = body[: len(body) // 2] if self.truncate_copies else body

    def delete_object(self, Bucket: str, Key: str) -> None:  # noqa: N803
        self.calls.append("delete_object")
        if Key in self.fail_deletes:
            from botocore.exceptions import ClientError

            raise ClientError({"Error": {"Code": "SlowDown"}}, "DeleteObject")
        self.objects.pop(Key, None)

    def put_object(self, Bucket: str, Key: str, Body: bytes) -> None:  # noqa: N803
        self.calls.append("put_object")
        self.objects[Key] = Body

    def list_objects_v2(
        self,
        Bucket: str,  # noqa: N803
        Prefix: str,  # noqa: N803
        **_: object,
    ) -> dict[str, object]:
        self.calls.append("list_objects_v2")
        keys = [k for k in self.objects if k.startswith(Prefix)]
        return {"Contents": [{"Key": k} for k in keys], "KeyCount": len(keys)}

    def download_fileobj(self, bucket: str, key: str, fileobj: BinaryIO) -> None:
        self.calls.append("download_fileobj")
        if key in self.fail_downloads:
            raise OSError("connection reset")
        fileobj.write(self.objects[key])

    def upload_file(self, local_path: str, bucket: str, key: str) -> None:
        self.calls.append("upload_file")
        self.objects[key] = Path(local_path).read_bytes()

    def generate_presigned_url(
        self,
        operation: str,
        Params: dict[str, object],  # noqa: N803
        ExpiresIn: int,  # noqa: N803
    ) -> str:
        self.presign_params.append(Params)
        return "https://store.test.invalid/signed"


def make_provider(fp: SimpleNamespace, keys: list[str] | None = None) -> "S3Provider":
    provider = fp.s3_provider.S3Provider.__new__(fp.s3_provider.S3Provider)
    provider.s3_client = FakeS3Client(keys)
    provider.bucket_name = "bucket"
    return provider


def memory_provider(
    fp: SimpleNamespace, objects: dict[str, bytes] | None = None
) -> "S3Provider":
    provider = fp.s3_provider.S3Provider.__new__(fp.s3_provider.S3Provider)
    provider.s3_client = MemoryS3Client(objects)
    provider.bucket_name = "bucket"
    return provider


class TestDownloadFolder:
    def test_plain_keys_are_written_inside_target(
        self, fp: SimpleNamespace, tmp_path: Path
    ) -> None:
        provider = make_provider(
            fp,
            [
                TARGET_PREFIX,
                TARGET_PREFIX + "src/a/source.html",
                TARGET_PREFIX + "src/empty/",
            ],
        )
        target = tmp_path / "folder_content"

        ok, failed, results, excluded = provider.download_folder(
            TARGET_PREFIX, str(target)
        )

        assert (ok, failed, excluded) == (3, 0, [])
        assert (target / "src" / "a" / "source.html").read_text() == (
            TARGET_PREFIX + "src/a/source.html"
        )
        assert (target / "src" / "empty").is_dir()
        assert all(success for _key, _path, success, _error in results)

    @pytest.mark.parametrize(
        "bad_key",
        [
            TARGET_PREFIX + "../../escaped.txt",
            TARGET_PREFIX + "a/../../../escaped.txt",
            TARGET_PREFIX + "a//escaped.txt",
            TARGET_PREFIX + "../escaped/",
        ],
    )
    def test_dotdot_key_is_refused_and_reported(
        self, fp: SimpleNamespace, tmp_path: Path, bad_key: str
    ) -> None:
        good_key = TARGET_PREFIX + "ok.txt"
        provider = make_provider(fp, [good_key, bad_key])
        target = tmp_path / "work" / "folder_content"
        target.mkdir(parents=True)

        ok, failed, results, _excluded = provider.download_folder(
            TARGET_PREFIX, str(target)
        )

        assert (ok, failed) == (1, 1)
        assert (target / "ok.txt").exists()
        # Nothing was written anywhere outside the target folder
        written = [p for p in tmp_path.rglob("*") if p.is_file()]
        assert written == [target / "ok.txt"]
        assert not list(tmp_path.rglob("escaped*"))
        downloaded = [
            c[1][1] for c in provider.s3_client.calls if c[0] == "download_file"
        ]
        assert downloaded == [good_key]
        failed_results = [r for r in results if not r[2]]
        assert failed_results[0][0] == bad_key

    def test_dotdot_key_cannot_create_folders_outside(
        self, fp: SimpleNamespace, tmp_path: Path
    ) -> None:
        provider = make_provider(fp, [TARGET_PREFIX + "../../outside/deep/file.txt"])
        target = tmp_path / "work" / "folder_content"
        target.mkdir(parents=True)

        provider.download_folder(TARGET_PREFIX, str(target))

        assert not (tmp_path / "outside").exists()
        assert not (tmp_path / "work" / "outside").exists()

    @pytest.mark.parametrize("prefix", ["", "/", "uploads/../", "s3://bucket/"])
    def test_unsafe_prefix_is_refused(
        self, fp: SimpleNamespace, tmp_path: Path, prefix: str
    ) -> None:
        provider = make_provider(fp, [TARGET_PREFIX + "ok.txt"])
        with pytest.raises(fp.s3_provider.BlobStorageError):
            provider.download_folder(prefix, str(tmp_path))
        assert provider.s3_client.calls == []


class TestKeyChecksBeforeStoreCalls:
    @pytest.mark.parametrize(
        ("method", "args"),
        [
            ("move_file", ("uploads/a.txt", "excluded/../../a.txt")),
            ("move_file", ("uploads/../a.txt", "excluded/a.txt")),
            ("move_folder", ("uploads/a/", "")),
            ("delete_file", ("uploads/../a.txt",)),
            ("delete_folder", ("",)),
            ("delete_folder", ("../",)),
            ("generate_download_url", ("uploads//a.txt",)),
            ("upload_file_content", (b"x", "uploads/../a.txt")),
            ("generate_upload_urls", (["uploads/../a.txt"],)),
            ("download_file", ("uploads/../a.txt", "unused")),
        ],
    )
    def test_unsafe_key_never_reaches_the_store(
        self, fp: SimpleNamespace, method: str, args: tuple[object, ...]
    ) -> None:
        provider = make_provider(fp)
        with pytest.raises(fp.s3_provider.BlobStorageError):
            getattr(provider, method)(*args)
        assert provider.s3_client.calls == []

    def test_clean_path_strips_uri_and_refuses_dotdot(
        self, fp: SimpleNamespace
    ) -> None:
        provider = make_provider(fp)
        assert provider.clean_path("s3://bucket/uploads/a.txt") == "uploads/a.txt"
        with pytest.raises(ValueError):
            provider.clean_path("s3://bucket/uploads/../a.txt")


class TestVolumePath:
    def test_relative_and_leading_slash_stay_in_volume(
        self, fp: SimpleNamespace
    ) -> None:
        expected = (fp.source / "a" / "b.txt").resolve()
        assert fp.download_service.volume_path("a/b.txt") == expected
        assert fp.download_service.volume_path("/a/b.txt") == expected

    @pytest.mark.parametrize("bad", ["", "/", "../x", "a/../../x", "a//b"])
    def test_refuses_escapes_and_the_volume_itself(
        self, fp: SimpleNamespace, bad: str
    ) -> None:
        with pytest.raises(ValueError):
            fp.download_service.volume_path(bad)

    def test_delete_from_volume_does_not_remove_outside(
        self, fp: SimpleNamespace
    ) -> None:
        outside = fp.root / "keep"
        outside.mkdir(exist_ok=True)
        (outside / "file.txt").write_text("keep")
        request = fp.download_service.DeleteFromVolumeRequest(
            files=[{"local_path": "../keep"}]
        )

        response = fp.download_service.delete_files_from_volume(request)

        assert response.failed_deletions == 1
        assert (outside / "file.txt").exists()


class TestLocalSourcePath:
    def test_absolute_path_on_scraped_volume_is_kept(self, fp: SimpleNamespace) -> None:
        target = fp.scraped / "agency" / "source.html"
        assert fp.upload_service.local_source_path(str(target)) == str(target.resolve())

    def test_relative_path_reads_from_source_path(self, fp: SimpleNamespace) -> None:
        assert fp.upload_service.local_source_path("a.txt") == str(
            (fp.source / "a.txt").resolve()
        )

    @pytest.mark.parametrize("bad", ["../x", "a/../../x", ""])
    def test_refuses_relative_escapes(self, fp: SimpleNamespace, bad: str) -> None:
        with pytest.raises(ValueError):
            fp.upload_service.local_source_path(bad)

    def test_refuses_absolute_path_elsewhere(self, fp: SimpleNamespace) -> None:
        with pytest.raises(ValueError):
            fp.upload_service.local_source_path(str(fp.root / "elsewhere.txt"))

    def test_upload_file_sync_refuses_path_outside_roots(
        self, fp: SimpleNamespace
    ) -> None:
        secret = fp.root / "secret.txt"
        secret.write_text("x")
        with pytest.raises(ValueError):
            fp.upload_service.upload_file_sync(str(secret))


ZIP_PREFIX = "uploads/scrapped-data/agency/"


class TestZipJob:
    def run_zip(
        self,
        fp: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
        objects: dict[str, bytes],
        excluded: list[str] | None = None,
    ) -> tuple[object, "S3Provider"]:
        provider = memory_provider(fp, objects)
        monkeypatch.setattr(fp.zip_service, "storage_provider", provider)
        item = fp.schemas.FolderZipItem(
            s3_path="s3://bucket/" + ZIP_PREFIX,
            s3_zip_path="zipped/agency.zip",
            excluded_folders=excluded or [],
        )
        return fp.zip_service.process_single_folder_zip(item), provider

    def test_streams_objects_into_the_archive(
        self, fp: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        objects = {
            ZIP_PREFIX: b"",
            ZIP_PREFIX + "src/a/source.html": b"<html>a</html>",
            ZIP_PREFIX + "src/empty/": b"",
            ZIP_PREFIX + "skip/x.txt": b"x",
            "uploads/scrapped-data/other/y.txt": b"not in this folder",
        }

        result, provider = self.run_zip(fp, monkeypatch, objects, excluded=["skip"])

        assert result.status == "success", result.error_message
        archive = provider.s3_client.objects["zipped/agency.zip"]
        with zipfile.ZipFile(io.BytesIO(archive)) as zf:
            names = sorted(zf.namelist())
            assert zf.read("src/a/source.html") == b"<html>a</html>"
            assert zf.testzip() is None
        assert names == ["src/", "src/a/", "src/a/source.html", "src/empty/"]
        assert result.excluded_subfolders == ["skip"]
        assert result.zip_size == len(archive)
        assert result.files_count == 3
        # Objects are streamed one at a time; nothing is downloaded to a folder
        assert "download_file" not in provider.s3_client.calls

    def test_data_hash_is_sha256_of_the_uploaded_archive(
        self, fp: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        result, provider = self.run_zip(
            fp, monkeypatch, {ZIP_PREFIX + "a.txt": b"hello"}
        )

        archive = provider.s3_client.objects["zipped/agency.zip"]
        assert result.data_hash == hashlib.sha256(archive).hexdigest()
        assert len(result.data_hash) == 64

    @pytest.mark.parametrize(
        "bad_key",
        [
            ZIP_PREFIX + "../../escaped.txt",
            ZIP_PREFIX + "a/../../escaped.txt",
            ZIP_PREFIX + "a//escaped.txt",
        ],
    )
    def test_unsafe_names_are_left_out(
        self, fp: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, bad_key: str
    ) -> None:
        result, provider = self.run_zip(
            fp, monkeypatch, {ZIP_PREFIX + "ok.txt": b"ok", bad_key: b"bad"}
        )

        assert result.status == "success"
        assert bad_key in (result.error_message or "")
        archive = provider.s3_client.objects["zipped/agency.zip"]
        with zipfile.ZipFile(io.BytesIO(archive)) as zf:
            assert zf.namelist() == ["ok.txt"]

    def test_read_error_fails_without_uploading(
        self, fp: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = memory_provider(
            fp, {ZIP_PREFIX + "a.txt": b"a", ZIP_PREFIX + "b.txt": b"b"}
        )
        provider.s3_client.fail_downloads = {ZIP_PREFIX + "b.txt"}
        monkeypatch.setattr(fp.zip_service, "storage_provider", provider)
        item = fp.schemas.FolderZipItem(
            s3_path=ZIP_PREFIX, s3_zip_path="zipped/agency.zip"
        )

        result = fp.zip_service.process_single_folder_zip(item)

        assert result.status == "failed"
        assert result.data_hash is None
        assert "zipped/agency.zip" not in provider.s3_client.objects

    def test_empty_folder_gives_an_empty_archive(
        self, fp: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        result, provider = self.run_zip(fp, monkeypatch, {})

        assert result.status == "success"
        archive = provider.s3_client.objects["zipped/agency.zip"]
        with zipfile.ZipFile(io.BytesIO(archive)) as zf:
            assert zf.namelist() == []

    def test_refuses_when_temp_disk_is_too_small(
        self, fp: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(fp.settings, "zip_disk_headroom_bytes", 1 << 62)

        result, provider = self.run_zip(fp, monkeypatch, {ZIP_PREFIX + "a.txt": b"a"})

        assert result.status == "failed"
        assert "Not enough temporary disk space" in (result.error_message or "")
        assert "zipped/agency.zip" not in provider.s3_client.objects

    def test_hash_helper_is_sha256(self, fp: SimpleNamespace, tmp_path: Path) -> None:
        path = tmp_path / "f.bin"
        path.write_bytes(b"abc")
        assert (
            fp.zip_service.compute_file_hash(str(path))
            == hashlib.sha256(b"abc").hexdigest()
        )


class TestMove:
    def test_move_file_copies_then_deletes(self, fp: SimpleNamespace) -> None:
        provider = memory_provider(fp, {"uploads/a.txt": b"abcd"})

        assert provider.move_file("uploads/a.txt", "excluded/uploads/a.txt")

        assert provider.s3_client.objects == {"excluded/uploads/a.txt": b"abcd"}

    def test_incomplete_copy_keeps_the_source(self, fp: SimpleNamespace) -> None:
        provider = memory_provider(fp, {"uploads/a.txt": b"abcd"})
        provider.s3_client.truncate_copies = True

        with pytest.raises(fp.s3_provider.BlobStorageError):
            provider.move_file("uploads/a.txt", "excluded/uploads/a.txt")

        assert provider.s3_client.objects == {"uploads/a.txt": b"abcd"}

    def test_incomplete_folder_copy_keeps_every_source(
        self, fp: SimpleNamespace
    ) -> None:
        objects = {"uploads/f/a.txt": b"abcd", "uploads/f/b.txt": b"efgh"}
        provider = memory_provider(fp, objects)
        provider.s3_client.truncate_copies = True

        with pytest.raises(fp.s3_provider.BlobStorageError):
            provider.move_folder("uploads/f/", "excluded/uploads/f/")

        assert {k: v for k, v in provider.s3_client.objects.items()} == objects

    def test_failed_source_delete_loses_nothing_and_retry_finishes(
        self, fp: SimpleNamespace
    ) -> None:
        objects = {
            "uploads/f/a.txt": b"aaaa",
            "uploads/f/b.txt": b"bbbb",
            "uploads/f/c.txt": b"cccc",
        }
        provider = memory_provider(fp, objects)
        provider.s3_client.fail_deletes = {"uploads/f/b.txt"}

        with pytest.raises(fp.s3_provider.BlobStorageError):
            provider.move_folder("uploads/f/", "excluded/uploads/f/")

        stored = provider.s3_client.objects
        # Every object is still somewhere; every copy is still at the destination
        for key, body in objects.items():
            assert stored["excluded/" + key] == body
        assert "uploads/f/a.txt" not in stored  # deleted before the failure
        assert stored["uploads/f/b.txt"] == b"bbbb"  # its delete failed

        provider.s3_client.fail_deletes = set()
        assert provider.move_folder("uploads/f/", "excluded/uploads/f/")
        assert {k: v for k, v in stored.items() if k.startswith("uploads/")} == {}
        assert {k: v for k, v in stored.items() if k.startswith("excluded/")} == {
            "excluded/" + k: v for k, v in objects.items()
        }

    def test_retried_move_is_reported_as_done(
        self, fp: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = memory_provider(fp, {"excluded/uploads/a.txt": b"abcd"})
        monkeypatch.setattr(fp.move_service, "storage_provider", provider)
        item = fp.schemas.FileMoveItem(
            s3_from_path="uploads/a.txt", s3_to_path="excluded/uploads/a.txt"
        )

        result = fp.move_service.process_single_file_move(item)

        assert result.status == "success"
        assert provider.s3_client.objects == {"excluded/uploads/a.txt": b"abcd"}

    def test_missing_on_both_sides_still_fails(
        self, fp: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = memory_provider(fp, {})
        monkeypatch.setattr(fp.move_service, "storage_provider", provider)
        item = fp.schemas.FileMoveItem(
            s3_from_path="uploads/a.txt", s3_to_path="excluded/uploads/a.txt"
        )

        assert fp.move_service.process_single_file_move(item).status == "failed"


class TestUploadUrlSize:
    def request(self, fp: SimpleNamespace, content_length: int | None) -> object:
        return fp.schemas.UploadUrlRequest(
            files=[
                {
                    "path": "uploads/scrapped-data/a/s/f/x.pdf",
                    "content_type": "application/pdf",
                    "content_length": content_length,
                }
            ]
        )

    def test_size_is_passed_into_the_signature(
        self, fp: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = memory_provider(fp)
        monkeypatch.setattr(fp.upload_service, "storage_provider", provider)

        response = fp.upload_service.generate_upload_urls(self.request(fp, 1234))

        assert len(response.upload_urls) == 1
        assert provider.s3_client.presign_params == [
            {
                "Bucket": "bucket",
                "Key": "uploads/scrapped-data/a/s/f/x.pdf",
                "ContentType": "application/pdf",
                "ContentLength": 1234,
            }
        ]

    @pytest.mark.parametrize("size", [None, 30 * 1024 * 1024 + 1])
    def test_missing_or_oversized_is_refused(
        self,
        fp: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
        size: int | None,
    ) -> None:
        provider = memory_provider(fp)
        monkeypatch.setattr(fp.upload_service, "storage_provider", provider)

        with pytest.raises(ValueError):
            fp.upload_service.generate_upload_urls(self.request(fp, size))
        assert provider.s3_client.presign_params == []

    def test_negative_size_is_rejected_by_the_schema(self, fp: SimpleNamespace) -> None:
        with pytest.raises(ValueError):
            self.request(fp, -1)

    def test_real_signature_covers_content_length(self, fp: SimpleNamespace) -> None:
        import boto3
        from botocore.config import Config

        client = boto3.client(
            "s3",
            aws_access_key_id="test",
            aws_secret_access_key="test",
            region_name="us-east-1",
            endpoint_url="http://store.test.invalid",
            config=Config(signature_version="s3v4"),
        )
        provider = fp.s3_provider.S3Provider.__new__(fp.s3_provider.S3Provider)
        provider.s3_client = client
        provider.bucket_name = "bucket"

        [(_path, url, _expires)] = provider.generate_upload_urls(
            ["uploads/a.txt"], content_type="text/plain", content_length=5
        )

        assert "X-Amz-SignedHeaders=content-length%3Bcontent-type%3Bhost" in url
