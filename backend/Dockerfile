# syntax=docker/dockerfile:1.7
#
# Build context: this Dockerfile is built with super-agent/ as the main context
# (see docker-compose.yml). backend/pyproject.toml declares mem-persona as an
# editable path dependency at ../../记忆与人格蒸馏 — a sibling checkout that is
# outside super-agent/, so it arrives as the extra named context `mem_persona`.
# The image reproduces the checkout layout:
#
#   /srv/super-agent/backend   <- this project
#   /srv/记忆与人格蒸馏          <- mem-persona, so the relative path resolves
#
# Both projects must be checked out side by side for the build to work.

# Pinned: the uv version is what reads uv.lock (revision 5). Bump together
# with the lockfile.
FROM ghcr.io/astral-sh/uv:0.9.30-python3.12-bookworm-slim AS build

# Use the interpreter that ships with the uv image; never download another.
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON=3.12 \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /srv/super-agent/backend

# The sibling package, only what its pyproject needs to build and import
# (LICENSE is referenced by pyproject's `license = { file = "LICENSE" }`).
COPY --from=mem_persona pyproject.toml LICENSE /srv/记忆与人格蒸馏/
COPY --from=mem_persona src /srv/记忆与人格蒸馏/src

# Locked dependencies first so code edits do not invalidate this layer.
# package = false, so only dependencies (mem-persona included) are installed.
COPY backend/pyproject.toml backend/uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

# Application code.
COPY backend/alembic.ini ./
COPY backend/alembic ./alembic
COPY backend/app ./app

FROM python:3.12-slim-bookworm AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/srv/super-agent/backend/.venv/bin:$PATH"

WORKDIR /srv/super-agent/backend

COPY --from=build /srv /srv
# Served same-origin by app.main at / (FRONTEND_DIR is parents[2]/frontend).
COPY frontend /srv/super-agent/frontend

RUN useradd --create-home --uid 10001 app && chown -R app:app /srv
USER app

EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
