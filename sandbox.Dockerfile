# Image for DockerRunner: Python with pytest, and Node 22 for node:test, run as an unprivileged
# user. Nothing else is installed and the container runs with no network, so generated code can't
# fetch packages or reach anything at test time.
#   docker build -f sandbox.Dockerfile -t dev-team-sandbox:latest .
FROM node:22-bookworm-slim AS node

FROM python:3.12-slim-bookworm
COPY --from=node /usr/local/bin/node /usr/local/bin/node
RUN apt-get update \
    && apt-get install -y --no-install-recommends libstdc++6 \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir "pytest>=9,<10" \
    && useradd --create-home --uid 10001 sandbox \
    && node --version && python -m pytest --version
USER sandbox
WORKDIR /work
