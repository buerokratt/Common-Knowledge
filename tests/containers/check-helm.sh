#!/usr/bin/env bash
# Requires Helm 3 and Python 3 with PyYAML. No cluster needed.
set -euo pipefail
cd "$(dirname "$0")/../.."
helm lint charts/ckb -f tests/containers/helm-values.yaml
python3 - <<'PY'
import subprocess
import yaml

apps = {
    "scheduler": 10001, "gui": 101, "search-service": 1001,
    "file-processing-api": 10001, "data-export": 10001,
    "cleaning-server": 10001, "content-external": 10001,
    "scrapper-server": 10001, "scrapper-celery": 10001,
}


def render(values):
    result = subprocess.check_output(
        ["helm", "template", "ckb", "charts/ckb", "-f", "tests/containers/helm-values.yaml", "-f", "-"],
        input=yaml.safe_dump(values), text=True,
    )
    docs = [doc for doc in yaml.safe_load_all(result) if doc]
    if values.get("contentExternal", {}).get("vaultAgent", {}).get("enabled"):
        config = next(d["data"]["agent.hcl"] for d in docs
                      if d["kind"] == "ConfigMap" and "agent.hcl" in d["data"])
        group = values["contentExternal"].get("podSecurityContext", {}).get("fsGroup", 10001)
        assert f"group = {group}" in config and "mode = 0640" in config, "Vault token group"
    pods = {d["metadata"]["name"]: d["spec"]["template"]["spec"]
            for d in docs if d["kind"] == "Deployment"}
    claims = {d["metadata"]["name"]: d["spec"]
              for d in docs if d["kind"] == "PersistentVolumeClaim"}
    for name, uid in apps.items():
        pod = pods[name]
        app = pod["containers"][0]
        ctx = app.get("securityContext", {})
        assert ctx.get("runAsNonRoot") is True, name
        assert ctx["runAsUser"] == ctx["runAsGroup"] == uid, name
        assert ctx["readOnlyRootFilesystem"] is True, name
        assert ctx["allowPrivilegeEscalation"] is False, name
        assert ctx["capabilities"]["drop"] == ["ALL"], name
        assert ctx["seccompProfile"]["type"] == "RuntimeDefault", name
        volumes = {v["name"]: v for v in pod.get("volumes", [])}
        mounts = app.get("volumeMounts", [])
        assert len(volumes) == len(pod.get("volumes", [])), name
        assert len({m["mountPath"] for m in mounts}) == len(mounts), name
        for mount in mounts:
            assert mount["mountPath"].startswith("/") and mount["name"] in volumes, name
        if name in {"gui", "cleaning-server", "scrapper-celery", "file-processing-api"}:
            assert "emptyDir" in volume(pod, "/tmp"), name
        if name in {"cleaning-server", "scrapper-celery"}:
            assert {"name": "HOME", "value": "/tmp"} in app["env"], name
    return pods, claims


def volume(pod, path):
    mounts = pod["containers"][0]["volumeMounts"]
    name = next(m["name"] for m in mounts if m["mountPath"] == path)
    return next(v for v in pod["volumes"] if v["name"] == name)


def claim(pod, path):
    return volume(pod, path)["persistentVolumeClaim"]["claimName"]


pods, claims = render({})
assert pods["cleaning-server"]["containers"][0]["command"] == ["celery", "-A", "worker.tasks", "worker", "--loglevel=INFO"]
assert len(pods["content-external"]["containers"]) == 1
assert claim(pods["content-external"], "/var/lib/content-external") == "content-external-work-pvc"
assert claims["content-external-work-pvc"]["accessModes"] == ["ReadWriteOnce"]
assert "emptyDir" in volume(pods["data-export"], "/exported-data")
assert "emptyDir" in volume(pods["file-processing-api"], "/app/data")
assert "emptyDir" in volume(pods["cleaning-server"], "/scrapped-data")
for folder in ("files", "logs"):
    assert claim(pods["file-processing-api"], "/app/data/" + folder) in claims
pods, claims = render({
    "scrapperCelery": {"volumes": {"enabled": True}},
    "contentExternal": {"vaultAgent": {"enabled": True}, "serviceAccount": {"create": True},
                        "podSecurityContext": {"fsGroup": 12000}},
})
assert "emptyDir" in volume(pods["scrapper-celery"], "/data")
external = pods["content-external"]
assert external["securityContext"]["fsGroup"] == 12000
app, agent = external["containers"]
assert agent["name"] == "vault-agent" and "securityContext" not in agent
assert any(m["name"] == "vault-agent-token" and m["readOnly"] for m in app["volumeMounts"])
pods, _ = render({"contentExternal": {"vaultAgent": {"enabled": True, "auth": {
    "method": "approle", "approleSecret": {"name": "example"}}}}})
assert pods["content-external"]["securityContext"]["fsGroup"] == 10001
print("Helm runtime checks passed for all nine applications")
PY
