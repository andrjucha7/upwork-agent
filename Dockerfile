# Multi-stage: build deps with uv (fast, locked), run on a plain slim Python image
# (no need to ship uv or its cache into production).

FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS build
WORKDIR /app

# Copy lockfiles first so this layer is cache-hit on every rebuild that doesn't
# touch dependencies. Source changes below never bust this layer.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

# Now add the source and install the project itself into the same venv.
# --no-editable matters: uv installs the project editable by default, which drops a
# .pth pointing at /app/src. The runtime stage below copies only /app/.venv, so that
# path would not exist there and every entrypoint dies with ModuleNotFoundError.
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable

FROM python:3.12-slim AS runtime
WORKDIR /app

# Config, prompts, context, and migrations are read from disk at runtime (see
# src/agent/config.py ROOT/CONFIG_DIR/etc) — they ship in the image, not baked into code.
COPY --from=build /app/.venv /app/.venv
COPY config ./config
COPY context ./context
COPY prompts ./prompts
COPY migrations ./migrations
COPY pyproject.toml ./pyproject.toml

ENV PATH="/app/.venv/bin:$PATH"

# The project is installed non-editable above, so config.py cannot locate the repo
# root from its own __file__ — it would resolve into site-packages. Point it at the
# directory the data dirs were copied to.
ENV AGENT_ROOT=/app

RUN useradd --create-home --shell /usr/sbin/nologin agent
USER agent

# 8765 is only needed during the one-time interactive `agent auth` OAuth callback
# (see docs/deploy-vps.md) — the daily `agent daily` run never binds it.
# EXPOSE is documentation only; publish the port explicitly when running `agent auth`.
EXPOSE 8765

ENTRYPOINT ["agent"]
CMD ["daily"]
