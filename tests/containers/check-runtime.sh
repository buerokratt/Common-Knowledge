#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."

container=
cleanup() {
    if [[ -n "$container" ]]; then
        docker rm -f "$container" >/dev/null
        container=
    fi
}
trap cleanup EXIT
trap 'if [[ -n "$container" ]]; then docker logs "$container" >&2; fi' ERR

fetch() {
    docker exec "$container" wget -qO- --header="Accept: text/html, */*" "http://127.0.0.1:$1"
}

start_gui() {
    local path=$1
    shift
    cleanup
    container=$(docker run -d "$@")
    docker exec "$container" sh -ec 'test "$(id -u)" -ne 0'

    for ((i=0; i<60; i++)); do
        if fetch "$path" > /dev/null 2>&1; then return 0; fi
        sleep 0.5
    done
    echo "No response from $path" >&2
    return 1
}

docker build -q -f GUI/Dockerfile -t ckb13-runtime-gui GUI
docker build -q -f GUI/Dockerfile.dev -t ckb13-runtime-gui-dev GUI
docker build -q -f GUI/Dockerfile.test -t ckb13-runtime-gui-test GUI

restricted=(--cap-drop ALL --security-opt no-new-privileges)
readonly_flags=("${restricted[@]}" --read-only --tmpfs /tmp:rw,nosuid,nodev,mode=1777)
start_gui 3001/ckb/ "${restricted[@]}" ckb13-runtime-gui-dev
fetch 3001/ckb/ | grep -F '@vite/client' >/dev/null

start_gui 80/ "${readonly_flags[@]}" ckb13-runtime-gui-test
fetch 80/ | grep -F '<script' >/dev/null

for name in first second; do
    url="https://$name.invalid/api?a=1&b=2"
    start_gui 3001/status "${readonly_flags[@]}" -e "REACT_APP_RUUTER_API_URL=$url" ckb13-runtime-gui
    [[ "$(fetch 3001/status)" == alive ]]
    page=$(fetch 3001/ckb/)
    asset=$(printf '%s\n' "$page" | sed -n 's/.*src="\(\/ckb\/assets\/[^"]*\.js\)".*/\1/p' | head -1)
    [[ -n "$asset" ]]
    fetch "3001$asset" | grep -F "$url" >/dev/null
    if [[ "$name" == second ]] && docker exec "$container" grep -rqF 'first.invalid' /tmp/ckb-html; then
        echo "Previous configuration leaked into the second run" >&2
        exit 1
    fi
done
cleanup
echo "GUI runtime checks passed"

check_python() {
    local service=$1 module=$2 workdir=$3 target=${4:-}
    local image="ckb13-runtime-$service${target:+-$target}"
    docker build -q -f "$service/Dockerfile" ${target:+--target "$target"} -t "$image" .
    docker run --rm "$image" sh -ec '
        test "$(id -u):$(id -g)" = 10001:10001
        test ! -w /app
        test -w "$1"
        python -V
    ' sh "$workdir"
    docker run --rm "${readonly_flags[@]}" --network none \
        -e HOME=/tmp -e CKB_RUUTER_INTERNAL=http://internal \
        -e BROKER_URL=amqp://broker -e AWS_ACCESS_KEY_ID=test \
        -e AWS_SECRET_ACCESS_KEY=test -e S3_BUCKET_NAME=test \
        -e S3_ENDPOINT_URL=http://store "$image" python -c "import $module"
    echo "$image UID 10001, $module imported"
}

check_python scheduler api.app /tmp
check_python content-external exporter.api.app /var/lib/content-external
check_python data-export app.main /exported-data
check_python file-processing app.main /app/data
docker run --rm -i "${readonly_flags[@]}" --network none \
    -e AWS_ACCESS_KEY_ID=test -e AWS_SECRET_ACCESS_KEY=test \
    -e S3_BUCKET_NAME=test -e S3_ENDPOINT_URL=http://store \
    ckb13-runtime-file-processing python - <<'PY'
import asyncio
from app.main import app, lifespan

async def startup():
    async with lifespan(app):
        pass

asyncio.run(startup())
PY

check_python cleaning api.app /scrapped-data
docker run --rm "${readonly_flags[@]}" --network none -e HOME=/tmp \
    ckb13-runtime-cleaning sh -ec '
        cd /tmp
        echo "CKB conversion test" > sample.txt
        libreoffice --headless --convert-to "doc:MS Word 97" sample.txt
        mkdir result
        libreoffice --headless --convert-to txt --outdir result sample.doc
        grep -F "CKB conversion test" result/sample.txt
    '

check_python scrapper api.app /scrapped-data server
check_python scrapper worker.tasks /scrapped-data celery
docker run --rm -i "${readonly_flags[@]}" --network none -e HOME=/tmp \
    ckb13-runtime-scrapper-celery python - <<'PY'
from playwright.sync_api import sync_playwright

with sync_playwright() as playwright:
    browser = playwright.chromium.launch()
    page = browser.new_page()
    page.set_content("<title>CKB</title>")
    assert page.title() == "CKB"
    browser.close()
PY
echo "Python runtime checks passed"
