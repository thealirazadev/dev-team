# Image for DockerRunner: Python with pytest, and Node 22 for node:test, run as an unprivileged
# user. Nothing else is installed and the container runs with no network, so generated code can't
# fetch packages or reach anything at test time.
#   docker build -f sandbox.Dockerfile -t dev-team-sandbox:latest .
FROM node:26-bookworm-slim@sha256:91800df00693b328158b9ed5ed77eb28d63afdba500fed37789eed57dc17e214 AS node

FROM python:3.15-slim-bookworm@sha256:d774b04182cb28e408cc2857045ca7de23fcd4e813e901ea7c7038c0f43c8017
COPY --from=node /usr/local/bin/node /usr/local/bin/node
RUN apt-get update \
    && apt-get install -y --no-install-recommends libstdc++6 \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir "pytest>=9,<10" \
    && useradd --create-home --uid 10001 sandbox \
    && node --version && python -m pytest --version
USER sandbox
WORKDIR /work
