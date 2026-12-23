import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

CHART = Path(__file__).resolve().parents[1] / "charts" / "ckb"
HELM = shutil.which("helm")

# The chart ships no default passwords and refuses to render without these.
# RabbitMQ takes letters and digits only; the keystore needs 6 or more characters.
REQUIRED_SECRETS = (
    "database.secret.keys.POSTGRES_PASSWORD",
    "rabbitmq.auth.password",
    "tim.config.jwt_keystore_password",
    "tim.config.oauth2_client_secret",
    "timPostgresql.secret.keys.POSTGRES_PASSWORD",
)

pytestmark = pytest.mark.skipif(HELM is None, reason="helm is not installed")


@pytest.fixture(scope="module")
def pods() -> dict[str, dict[str, Any]]:
    """The rendered pod spec of each deployment, by deployment name."""
    assert HELM is not None
    result = subprocess.run(
        [
            HELM,
            "template",
            "ckb",
            str(CHART),
            "--show-only=templates/cronmanager-deployment.yaml",
            "--show-only=templates/datamapper-deployment.yaml",
            # Its templates need charts/ckb/constants.ini, a symlink that a
            # Windows checkout may hold as a text file.
            "--set=contentExternal.enabled=false",
            *(f"--set-string={key}=placeholder" for key in REQUIRED_SECRETS),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return {
        doc["metadata"]["name"]: doc["spec"]["template"]["spec"]
        for doc in yaml.safe_load_all(result.stdout)
        if doc
    }


@pytest.mark.parametrize(
    ("deployment", "targets"),
    [
        ("cron-manager", {"/DSL", "/app/scripts"}),
        ("data-mapper", {"/workspace/app/module"}),
    ],
)
def test_dsl_mounts_are_read_only(
    pods: dict[str, dict[str, Any]], deployment: str, targets: set[str]
) -> None:
    pod = pods[deployment]
    dsl_volumes = {v["name"] for v in pod["volumes"] if "emptyDir" in v}
    (container,) = pod["containers"]
    mounts = [m for m in container["volumeMounts"] if m["name"] in dsl_volumes]
    assert {m["mountPath"] for m in mounts} == targets
    assert all(m.get("readOnly") for m in mounts)


@pytest.mark.parametrize("deployment", ["cron-manager", "data-mapper"])
def test_pods_share_no_storage(
    pods: dict[str, dict[str, Any]], deployment: str
) -> None:
    # An emptyDir is private to its pod and a configMap mount is read-only; any
    # other kind could be writable from another pod.
    for volume in pods[deployment]["volumes"]:
        kinds = volume.keys() - {"name"}
        assert kinds <= {"emptyDir", "configMap"}, volume
