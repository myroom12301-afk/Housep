# syntax=docker/dockerfile:1
FROM python:3.14-slim-bookworm AS base

ARG PLAYWRIGHT_VERSION=1.63.0
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PLAYWRIGHT_BROWSERS_PATH=/opt/playwright \
    DB_PATH=/data/housekg.db \
    BROWSER_CHANNEL=""

WORKDIR /app
COPY pyproject.toml ./

# Keep completed installation steps when a later download fails. Cache mounts
# also retain package downloads when a base-image update invalidates the layers.
RUN --mount=type=cache,target=/root/.cache/pip \
    python -c "import subprocess, sys, tomllib; deps = tomllib.load(open('pyproject.toml', 'rb'))['project']['dependencies']; subprocess.check_call([sys.executable, '-m', 'pip', 'install', *deps, 'playwright==${PLAYWRIGHT_VERSION}', 'setuptools>=77'])"

RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    rm -f /etc/apt/apt.conf.d/docker-clean \
    && python -m playwright install-deps chromium

# The bot launches headless with no channel; full Chrome is never used.
RUN python -m playwright install --only-shell chromium \
    && chmod -R a+rX /opt/playwright

RUN groupadd --gid 10001 app \
    && useradd --uid 10001 --gid app --create-home app \
    && mkdir -p /data /app/assets \
    && chown app:app /data

COPY bot ./bot
COPY db ./db
COPY housekg ./housekg
COPY main.py scheduler.py config.py ./
COPY docker/preflight.py ./docker/preflight.py
RUN chmod -R a+rX /app \
    && python -m pip install --no-cache-dir --no-deps --no-build-isolation . \
    && python -m pip check

USER app
ENTRYPOINT ["python", "-m", "housekg"]

# Separate build target: tests never contact Telegram or House.kg.
FROM base AS test
COPY tests ./tests
COPY docker/smoke_test.py /tmp/docker-smoke.py
RUN python -m unittest discover -v \
    && python /tmp/docker-smoke.py

FROM base AS runtime
