# Image for DockerRunner: Python and pytest only, run as an unprivileged user.
# docker build -f sandbox.Dockerfile -t dev-team-sandbox:latest .
FROM python:3.12-slim
RUN pip install --no-cache-dir "pytest>=9,<10" && useradd --create-home --uid 10001 sandbox
USER sandbox
WORKDIR /work
