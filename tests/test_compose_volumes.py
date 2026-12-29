import posixpath
from pathlib import Path, PurePosixPath

import pytest
import yaml

COMPOSE = Path(__file__).resolve().parents[1] / "docker-compose.yml"
CONFIG = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
SERVICES = CONFIG["services"]
NAMED_VOLUMES = CONFIG["volumes"].keys()

JOBS = PurePosixPath("DSL/CronManager")
SCRIPTS = PurePosixPath("DSL/CronManagerScripts")
CONSTANTS = PurePosixPath("constants.ini")
GOVSSO_TRUSTSTORE = "../GovSSO-Mock/config/tls/client/client.localhost.truststore.p12"


def _mounts(service: str) -> list[tuple[PurePosixPath, str, bool]]:
    """The service's repo bind mounts as (host path, container path, read-only)."""
    mounts = []
    for volume in SERVICES[service].get("volumes", []):
        if isinstance(volume, str):
            source, _, rest = volume.partition(":")
            target, _, mode = rest.partition(":")
            read_only = "ro" in mode.split(",")
        else:
            source = volume.get("source", "")
            target = volume["target"]
            read_only = volume.get("read_only", False)
        # A named or anonymous volume, or a tmpfs: not a host path.
        if source in NAMED_VOLUMES or not source or not target:
            continue
        # Local TIM trusts the GovSSO mock in the neighbouring checkout.
        if (
            service == "tim"
            and source == GOVSSO_TRUSTSTORE
            and target == "/govsso-truststore.p12"
        ):
            assert read_only
            continue
        # Any other spelling (a variable, ~, an absolute path) could point at a
        # checked folder without the tests seeing it.
        path = posixpath.normpath(source)
        assert source.startswith("."), f"{service}: write {source} as ./<path>"
        assert not path.startswith(".."), f"{service}: {source} is outside the repo"
        mounts.append((PurePosixPath(path), target, read_only))
    return mounts


def _overlaps(a: PurePosixPath, b: PurePosixPath) -> bool:
    return a.is_relative_to(b) or b.is_relative_to(a)


def test_cron_manager_mounts_its_folders_read_only() -> None:
    mounts = _mounts("cron-manager")
    assert (JOBS, "/DSL", True) in mounts
    assert (SCRIPTS, "/app/scripts", True) in mounts
    assert all(read_only for _, _, read_only in mounts)


@pytest.mark.parametrize("service", sorted(SERVICES.keys() - {"cron-manager"}))
def test_only_cron_manager_mounts_its_folders(service: str) -> None:
    for source, target, _ in _mounts(service):
        for folder in (JOBS, SCRIPTS):
            assert not _overlaps(source, folder), f"{source} -> {target}"


@pytest.mark.parametrize("service", sorted(SERVICES))
def test_constants_ini_is_mounted_read_only(service: str) -> None:
    for source, target, read_only in _mounts(service):
        if source == CONSTANTS:
            assert read_only, f"{source} -> {target}"


def test_data_mapper_mounts_only_its_templates_read_only() -> None:
    for source, target, read_only in _mounts("data-mapper"):
        assert source.is_relative_to("DSL/DMapper"), f"{source} -> {target}"
        assert read_only, f"{source} -> {target}"
