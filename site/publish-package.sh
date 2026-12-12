#!/usr/bin/env bash
# Publishes one run package's site files, once: exports its logs, renders its runs' characters and
# end screenshots, and uploads all of it as one bundle to the `site-runs` release (site/bundles.py).
# The site's server installs it from there (viewer/sync.ts). .github/workflows/publish.yml runs this.
#   site/publish-package.sh <package>        a run-logs asset, such as k-gpt-6-3-astra-low-collection.tgz
# Characters and screenshots the package's previous bundle already has are kept: they come from the
# recordings, which don't change. FORCE=1 publishes a package whose bundle is already current.
# Needs Python with site/requirements.txt, bun, Docker, agent-browser, ffmpeg, ImageMagick, gh, and
# the tools image (viewer/Dockerfile's `tools`: rs-sdk's webclient and cache, and rs-world).
set -euo pipefail
cd "$(dirname "$0")/.."
pkg=$1
export GITHUB_REPOSITORY=${GITHUB_REPOSITORY:-samcm/osrs-evals}
TOOLS=${TOOLS_IMAGE:-ghcr.io/samcm/osrs-evals-viewer:tools-main}
PORT=${CAPTURE_PORT:-7577}

if [ -z "${FORCE:-}" ] && [ "$(python3 site/bundles.py stale "$pkg")" = "[]" ]; then
    echo "$pkg: its bundle is current"
    exit 0
fi
name=$(python3 site/bundles.py name "$pkg")
prev=$(python3 site/bundles.py current "$pkg")
work=$(mktemp -d)
serve=
trap '[ -n "$serve" ] && kill $serve 2>/dev/null; rm -rf "$work"' EXIT
data=$work/data
mkdir -p "$work/dl" "$work/pkg" "$data"

gh release download run-logs -R "$GITHUB_REPOSITORY" -D "$work/dl" -p "$pkg" -p "$pkg.part-*" -p "$pkg.sha256"
if ls "$work/dl/$pkg".part-* >/dev/null 2>&1; then cat $(ls "$work/dl/$pkg".part-* | sort) > "$work/dl/$pkg" && rm "$work/dl/$pkg".part-*; fi
if [ -f "$work/dl/$pkg.sha256" ]; then (cd "$work/dl" && sha256sum -c --quiet "$pkg.sha256"); fi
tar -xf "$work/dl/$pkg" -C "$work/pkg"
rm -rf "$work/dl"
if [ -n "$prev" ]; then
    gh release download site-runs -R "$GITHUB_REPOSITORY" -p "$prev" -O - | tar -xzf - -C "$data" --wildcards '*.png' '*.jpg' 2>/dev/null || true
fi

cid=$(docker create "$TOOLS")
docker cp -q "$cid:/rs-world" "$work/world"
mkdir -p "$work/content/pack" && docker cp -q "$cid:/opt/server/content/pack/seq.pack" "$work/content/pack/seq.pack"
docker rm "$cid" >/dev/null

RS_SDK_CONTENT=$work/content PYTHONPATH=. python3 site/export.py "$work/pkg/logs" --out "$data" | cut -c1-300
docker run --rm -u "$(id -u):$(id -g)" -v "$PWD/site:/site:ro" -v "$data/runs:/runs" -e RUNS=/runs --entrypoint bun "$TOOLS" /site/game/avatars.ts | tail -1
WORLD=$work/world DATA=$data RUNS=$work/pkg/logs SITE=$work/none PORT=$PORT bun viewer/serve.ts >"$work/serve.log" 2>&1 &
serve=$!
for _ in $(seq 1 30); do curl -sf "localhost:$PORT/world/" -o /dev/null && break; sleep 1; done
DATA=$data timeout 1200 bun site/capture.ts "http://localhost:$PORT" | tail -2

# The index and eval files are the server's to aggregate from every bundle's rows
rm -rf "$data/index.json" "$data/evals"
tar -czf "$work/$name" -C "$data" .
gh release view site-runs -R "$GITHUB_REPOSITORY" >/dev/null 2>&1 \
    || gh release create site-runs -R "$GITHUB_REPOSITORY" --latest=false --title "Site runs" \
        --notes "Each run package's site files, made once by site/publish-package.sh; the site's server installs the bundles manifest.json lists (viewer/sync.ts)."
gh release upload site-runs -R "$GITHUB_REPOSITORY" "$work/$name"
echo "$pkg: published $name ($(du -h "$work/$name" | cut -f1)), $(ls "$data/rows" | wc -l) logs, $(ls "$data/runs" | grep -c '\.json$') runs"
