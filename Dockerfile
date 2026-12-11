# The scout image: `radar-scout worker`, `slack`, `trigger` and the supercronic scheduler.
# Multi-stage, python:3.12-slim, non-root user 1001 (spec §3, §6.2). No secrets: every
# setting comes from the environment at run time (compose: env_file .env).

FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
# /app here and in the runtime stage: the project is installed editable from /app/src, and
# the code finds migrations/ and backtest/ relative to the repo root.
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev

# supercronic for the scheduler service, pinned and checked. The sha256 sums were computed on
# 2026-12-11 from binaries whose SHA1 matched the v0.2.52 release notes.
FROM python:3.12-slim AS supercronic
ARG TARGETARCH
ARG SUPERCRONIC_VERSION=v0.2.52
ARG SUPERCRONIC_SHA256_amd64=e618162b8c48b42027460defcfebf68349011c99c65e263a9965623a035be48f
ARG SUPERCRONIC_SHA256_arm64=24b5a952bd025cb4d49f900b9c68e3d7c525e155296b08457cb9bc6514be2a1d
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
RUN case "${TARGETARCH}" in \
      amd64) sha="${SUPERCRONIC_SHA256_amd64}" ;; \
      arm64) sha="${SUPERCRONIC_SHA256_arm64}" ;; \
      *) echo "no supercronic checksum for ${TARGETARCH}" >&2; exit 1 ;; \
    esac \
 && python -c "import sys, urllib.request; urllib.request.urlretrieve(sys.argv[1], sys.argv[2])" \
      "https://github.com/aptible/supercronic/releases/download/${SUPERCRONIC_VERSION}/supercronic-linux-${TARGETARCH}" \
      /supercronic \
 && echo "${sha}  /supercronic" | sha256sum -c - \
 && chmod 0755 /supercronic

FROM python:3.12-slim
RUN useradd --uid 1001 --no-create-home --shell /usr/sbin/nologin skillsnetwork
WORKDIR /app
COPY --from=build /app/.venv ./.venv
COPY --from=supercronic /supercronic /usr/local/bin/supercronic
COPY src ./src
COPY config ./config
COPY prompts ./prompts
COPY migrations ./migrations
COPY backtest/*.yaml ./backtest/
COPY docker/crontab ./docker/crontab
ENV PATH="/app/.venv/bin:${PATH}" PYTHONUNBUFFERED=1
USER 1001
CMD ["radar-scout", "worker"]
