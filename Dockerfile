# syntax=docker/dockerfile:1
# Production image: gunicorn serving Django as a non-root user. Static files (with the Tailwind
# build) and the compiled locale are produced here, so the server needs no Node, no Tailwind
# binary and no gettext. See docs/deploy.md.

FROM ghcr.io/astral-sh/uv:0.13.10 AS uv

# Dependencies only, into /opt/venv (outside /app, so compilemessages never walks into it).
FROM python:3.13-slim AS builder
COPY --from=uv /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /app
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-dev --no-install-project

# Tailwind CSS, the .mo files and collectstatic, in production mode so collectstatic writes the
# manifest that ManifestStaticFilesStorage needs (placeholder settings: deploy/build.env).
FROM builder AS assets
RUN apt-get update \
    && apt-get install -y --no-install-recommends gettext \
    && rm -rf /var/lib/apt/lists/*
COPY . .
RUN set -a && . deploy/build.env && set +a \
    && /opt/venv/bin/python manage.py tailwind build \
    && /opt/venv/bin/python manage.py compilemessages \
    && /opt/venv/bin/python manage.py collectstatic --noinput

FROM python:3.13-slim AS runtime
# Debian security fixes on every build, without waiting for Docker to rebuild python:3.13-slim.
# APT_REFRESH (the date, passed by deploy/server-deploy.sh) expires the cached layer once a day;
# CI builds on fresh runners, without a cache. Error-Mode=any: an unreachable mirror fails the
# build (a plain apt-get update exits 0 and the upgrade would quietly do nothing).
ARG APT_REFRESH=
RUN apt-get update -o APT::Update::Error-Mode=any \
    && DEBIAN_FRONTEND=noninteractive apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*
# No pip at runtime: the app runs from /opt/venv (made by uv, without pip), and the base image's
# own pip only brings its vendored packages into the image and its vulnerability scans.
RUN python -m pip uninstall --yes --no-input pip \
    && groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --home-dir /app --shell /usr/sbin/nologin app \
    && mkdir -p /srv/static \
    && chown app:app /srv/static
# ENVIRONMENT defaults to production: a container started without configuration fails the
# settings validation instead of running in development mode. The Django code lives in src/.
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONPATH=/app/src \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    ENVIRONMENT=production
WORKDIR /app
COPY --from=builder /opt/venv /opt/venv
# Code, static files and translations stay owned by root: the app user can read, not change them.
COPY . .
COPY --from=assets /app/staticfiles /app/staticfiles
COPY --from=assets /app/src/locale /app/src/locale
USER app
EXPOSE 8000
ENTRYPOINT ["sh", "/app/deploy/entrypoint.sh"]
CMD ["gunicorn", "--config", "deploy/gunicorn.conf.py", "traktorist_club.wsgi"]
