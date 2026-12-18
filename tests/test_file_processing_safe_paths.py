"""file-processing path and key checks.

Pure functions only: ``app.services.safe_paths`` imports neither boto3 nor the
settings, so these tests need no environment.
"""

import os
from pathlib import Path

import pytest

from app.services.safe_paths import (
    UnsafePathError,
    resolve_under_roots,
    safe_join,
    strip_s3_uri,
    validate_key,
)


class TestStripS3Uri:
    def test_strips_scheme_and_bucket(self) -> None:
        assert strip_s3_uri("s3://bucket/uploads/a.txt") == "uploads/a.txt"

    def test_bucket_only_returns_bucket(self) -> None:
        # Same as the parsing it replaces in the services
        assert strip_s3_uri("s3://bucket") == "bucket"

    def test_plain_key_unchanged(self) -> None:
        assert strip_s3_uri("uploads/a.txt") == "uploads/a.txt"


class TestValidateKey:
    @pytest.mark.parametrize(
        ("key", "expected"),
        [
            (
                "uploads/scrapped-data/a/b/source.html",
                "uploads/scrapped-data/a/b/source.html",
            ),
            ("s3://bucket/uploads/a.txt", "uploads/a.txt"),
            ("uploads/scrapped-data/agency/", "uploads/scrapped-data/agency/"),
            ("zipped/agency.zip", "zipped/agency.zip"),
            ("uploads/report..v2.pdf", "uploads/report..v2.pdf"),
        ],
    )
    def test_accepts_plain_keys(self, key: str, expected: str) -> None:
        assert validate_key(key) == expected

    @pytest.mark.parametrize(
        "key",
        [
            "",
            "/",
            "/uploads/a.txt",
            "uploads/../a.txt",
            "uploads/a/..",
            "../a.txt",
            "uploads/./a.txt",
            "uploads//a.txt",
            "uploads/a//",
            "uploads\\a.txt",
            "uploads/a\x00.txt",
            "uploads/a\n.txt",
            "uploads/a\x7f.txt",
            "s3://bucket/../a.txt",
            "s3://bucket/",
        ],
    )
    def test_refuses_unsafe_keys(self, key: str) -> None:
        with pytest.raises(UnsafePathError):
            validate_key(key)

    def test_error_is_a_value_error(self) -> None:
        # The endpoints map ValueError to 400
        assert issubclass(UnsafePathError, ValueError)


class TestSafeJoin:
    def test_joins_inside_base(self, tmp_path: Path) -> None:
        assert safe_join(tmp_path, "a/b.txt") == (tmp_path / "a" / "b.txt").resolve()

    @pytest.mark.parametrize(
        "relative", ["", "..", "../x", "a/../../x", "/etc/passwd", "a//b", "a\\b"]
    )
    def test_refuses_paths_leaving_base(self, tmp_path: Path, relative: str) -> None:
        with pytest.raises(UnsafePathError):
            safe_join(tmp_path, relative)

    def test_refuses_symlink_out_of_base(self, tmp_path: Path) -> None:
        base = tmp_path / "base"
        outside = tmp_path / "outside"
        base.mkdir()
        outside.mkdir()
        try:
            os.symlink(outside, base / "link", target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("Creating symlinks is not permitted here")
        with pytest.raises(UnsafePathError):
            safe_join(base, "link/file.txt")


class TestResolveUnderRoots:
    def test_relative_path_resolves_from_first_root(self, tmp_path: Path) -> None:
        first = tmp_path / "source"
        second = tmp_path / "scraped"
        assert (
            resolve_under_roots("a/b.txt", [first, second])
            == (first / "a" / "b.txt").resolve()
        )

    def test_absolute_path_under_second_root(self, tmp_path: Path) -> None:
        first = tmp_path / "source"
        second = tmp_path / "scraped"
        target = second / "agency" / "source.html"
        assert resolve_under_roots(str(target), [first, second]) == target.resolve()

    @pytest.mark.parametrize("bad", ["", "../x", "a/../../x"])
    def test_refuses_relative_escapes(self, tmp_path: Path, bad: str) -> None:
        with pytest.raises(UnsafePathError):
            resolve_under_roots(bad, [tmp_path / "source"])

    def test_refuses_absolute_path_outside_roots(self, tmp_path: Path) -> None:
        with pytest.raises(UnsafePathError):
            resolve_under_roots(
                str(tmp_path / "elsewhere" / "x"), [tmp_path / "source"]
            )

    def test_refuses_the_root_itself(self, tmp_path: Path) -> None:
        with pytest.raises(UnsafePathError):
            resolve_under_roots(str(tmp_path / "source"), [tmp_path / "source"])

    def test_refuses_control_characters(self, tmp_path: Path) -> None:
        with pytest.raises(UnsafePathError):
            resolve_under_roots("a\x00b", [tmp_path])

    def test_refuses_empty_roots(self) -> None:
        with pytest.raises(UnsafePathError):
            resolve_under_roots("a", [])
