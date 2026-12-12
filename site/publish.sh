#!/usr/bin/env bash
# Publishes the site: checks and unpacks new run packages, exports every published run log, renders
# new runs' characters and end screenshots, and uploads the data (site/publish-data.sh), which
# rebuilds the site image.
#   site/publish.sh [package.tgz ...]
# A package is a gzipped tarball of logs/<dir>/... with <package>.sha256 beside it. The run logs
# under logs/ are not in git; the site data, if absent, comes from the `site-data` release, which
# keeps what no export makes (summaries, facts, compares, character renders, end screenshots).
# Needs Docker with buildx, bun, pnpm, agent-browser, ffmpeg, ImageMagick and an authenticated gh.
# .github/workflows/publish.yml runs it with every log from the `run-logs` release.
set -euo pipefail
cd "$(dirname "$0")/.."

for p in "$@"; do (cd "$(dirname "$p")" && sha256sum -c --quiet "$(basename "$p").sha256"); done
for p in "$@"; do tar -xzf "$p"; done
[ -d .cache/site-data ] && [ ! -e site/public/data ] && mv .cache/site-data site/public/data

VENV=${VENV:-.venv}
[ -x "$VENV/bin/python" ] || { python3 -m venv "$VENV" && "$VENV/bin/pip" install -q -r site/requirements.txt; }
source "$VENV/bin/activate"
export PYTHONPATH=.

# Orbs boot with Docker stopped and the user outside the docker group.
docker info >/dev/null 2>&1 || { sudo systemctl start docker && sudo chmod 666 /var/run/docker.sock; }
docker buildx version >/dev/null 2>&1 || sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q docker-buildx-plugin >/dev/null
docker image inspect rs-sdk:71d949d >/dev/null 2>&1 || BASE_ONLY=1 image/build.sh >/tmp/build-rs-sdk.log 2>&1
if [ ! -f .cache/rs-world/index.html ]; then
    docker build -q -f viewer/Dockerfile --target rs-world --build-arg WORLD_IMAGE=rs-sdk:71d949d -t rs-world:build . >/dev/null
    cid=$(docker create rs-world:build)
    mkdir -p .cache && docker cp -q "$cid:/rs-world/build" .cache/rs-world
    docker rm "$cid" >/dev/null && docker rmi rs-world:build >/dev/null && docker builder prune -af >/dev/null
fi

if [ ! -f site/public/data/index.json ]; then
    mkdir -p site/public
    for a in $(gh release view site-data --json assets -q '.assets[].name' | sort); do gh release download site-data -p "$a" -O -; done \
        | tar -xzf - -C site/public
fi

# Run summaries (site/summarize.py) are written elsewhere and kept in the `summaries` release, so a
# publish never loses ones written while it ran
if gh release view summaries >/dev/null 2>&1; then
    gh release download summaries -p told.tgz -O - | tar -xzf - -C site/public/data
fi

git pull -q --rebase origin main
runs() { python3 -c 'import json; print(len(json.load(open("site/public/data/index.json"))["runs"]))'; }
before=$(runs)
LOGS=()
for d in logs/big-* logs/hq-*; do [ -d "$d" ] && LOGS+=("$d"); done
python site/export.py "${LOGS[@]}" | cut -c1-200
bash site/game/build.sh avatars | tail -1
# Vite copies public/ into dist/, and serve.ts serves the data from public/data, so build without it
mv site/public/data .cache/site-data
built=0
(cd site && pnpm install -s --frozen-lockfile && pnpm build >/dev/null) || built=$?
mv .cache/site-data site/public/data
[ "$built" = 0 ]
if ! curl -sf localhost:7576/ -o /dev/null; then
    WORLD=.cache/rs-world RUNS=logs bun viewer/serve.ts >/tmp/serve.log 2>&1 &
    serve=$!
    trap 'kill $serve 2>/dev/null' EXIT
    for _ in $(seq 1 30); do curl -sf localhost:7576/ -o /dev/null && break; sleep 1; done
fi
# capture.ts lists the screenshots it takes in the data itself, so no second export
timeout 1800 bun site/capture.ts | tail -1
after=$(runs)
if [ "$after" -lt "$before" ] && [ -z "${ALLOW_FEWER_RUNS:-}" ]; then
    echo "the export has $after runs, fewer than the $before published: not publishing (are run logs missing? ALLOW_FEWER_RUNS=1 publishes anyway)" >&2
    exit 1
fi
site/publish-data.sh | tail -2
