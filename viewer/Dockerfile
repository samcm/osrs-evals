# The eval site: the site (site/), Max's rs-world (BSD-2) built against the map cache from the world
# image so it renders exactly what the engine runs, and serve.ts, which serves both and the runs'
# world feeds. No run data is built in: serve.ts serves DATA (/data, a volume), and with SYNC_REPO
# set it keeps it in step with the published runs (viewer/sync.ts), so new runs need no new image.
# Inspect's log dir goes at /runs (for samples running now). .github/workflows/viewer.yml builds this
# on every push to main, and the `tools` target, which site/publish-package.sh renders runs with.
#
#   docker build -f viewer/Dockerfile -t rs-evals-viewer:71d949d .
#   docker run -p 7576:7576 -v osrs-evals-data:/data rs-evals-viewer:71d949d
#   docker run --network host -e SYNC_REPO= -v $PWD/site/public/data:/data:ro -v $PWD/logs:/runs:ro rs-evals-viewer:71d949d
ARG WORLD_IMAGE=rs-evals-world:71d949d
FROM ${WORLD_IMAGE} AS world

FROM node:20-bookworm AS rs-world
ARG RS_WORLD_COMMIT=363a90d
COPY --from=oven/bun:1-debian /usr/local/bin/bun /usr/local/bin/bun
RUN git clone https://github.com/MaxBittker/rs-world /rs-world && git -C /rs-world checkout ${RS_WORLD_COMMIT}
WORKDIR /rs-world
RUN yarn install --ignore-scripts --frozen-lockfile --network-timeout 600000
COPY --from=world /opt/server/engine/data/pack /pack
RUN bun scripts/sync-rs-sdk-cache.ts --pack /pack
RUN PUBLIC_URL=/world GENERATE_SOURCEMAP=false NODE_OPTIONS=--max-old-space-size=3072 yarn build && cp -r caches build/caches

FROM node:26-bookworm AS site
WORKDIR /site
RUN npm install -g pnpm@12.18.0
COPY site/package.json site/pnpm-lock.yaml site/pnpm-workspace.yaml ./
RUN pnpm install --frozen-lockfile
COPY site/ ./
RUN rm -rf public/data && pnpm build

# What site/publish-package.sh needs of rs-sdk (the webclient and the packed cache, for characters;
# the animation names, for the export) and rs-world (for screenshots)
FROM oven/bun:1-debian AS tools
COPY --from=world /opt/server/webclient /opt/server/webclient
COPY --from=world /opt/server/engine/data/pack /opt/server/engine/data/pack
COPY --from=world /opt/server/content/pack/seq.pack /opt/server/content/pack/seq.pack
COPY --from=rs-world /rs-world/build /rs-world

# Python runs site/export.py's aggregation (standard library only) when new runs arrive
FROM python:3.12-slim-bookworm
COPY --from=oven/bun:1-debian /usr/local/bin/bun /usr/local/bin/bun
COPY --from=rs-world /rs-world/build /viewer/world
COPY --from=site /site/dist /viewer/site
COPY viewer/serve.ts viewer/sync.ts /viewer/
COPY site/export.py /viewer/export/export.py
COPY site/game/items.json site/game/quests.json /viewer/export/game/
WORKDIR /viewer
ENV SITE=/viewer/site DATA=/data WORLD=/viewer/world RUNS=/runs PORT=7576 SYNC_REPO=samcm/osrs-evals EXPORT=/viewer/export/export.py
VOLUME /data
EXPOSE 7576
CMD ["bun", "serve.ts"]
