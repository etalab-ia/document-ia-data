# syntax=docker/dockerfile:1

FROM python:3.12-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:0.13.6@sha256:af22a52f5eafef3d78e551599d405c02df61919d18028f0cea8eda93bc9986d0 /uv /bin/uv

ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    DBT_SEND_ANONYMOUS_USAGE_STATS=false

WORKDIR /build
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project --no-cache

ENV PATH="/opt/venv/bin:$PATH"

COPY dbt_project.yml profiles.yml packages.yml package-lock.yml ./
RUN DBT_PROFILES_DIR=/build dbt deps --project-dir /build

# Defensive purge of packaging tools if pulled transitively, and lock read-only permissions
RUN rm -rf /opt/venv/bin/pip* \
           /opt/venv/lib/python3.12/site-packages/pip* \
           /opt/venv/lib/python3.12/site-packages/setuptools* \
           /opt/venv/lib/python3.12/site-packages/wheel* \
    && chmod -R a+rX,a-w /opt/venv /build/dbt_packages


FROM python:3.12-slim AS runtime

ENV PATH="/opt/venv/bin:$PATH" \
    HOME="/tmp" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DBT_PROFILES_DIR="/tmp/.dbt" \
    DBT_TARGET_PATH="/tmp/dbt-target" \
    DBT_LOG_PATH="/tmp/dbt-logs" \
    DBT_SEND_ANONYMOUS_USAGE_STATS="false"

# Remove system pip/wheel/setuptools/ensurepip and create non-root runtime user
RUN /usr/local/bin/python -m pip uninstall -y pip setuptools wheel || true \
    && rm -rf /usr/local/bin/pip* \
              /usr/local/lib/python3.12/site-packages/pip* \
              /usr/local/lib/python3.12/site-packages/setuptools* \
              /usr/local/lib/python3.12/site-packages/wheel* \
              /usr/local/lib/python3.12/ensurepip \
    && groupadd --gid 10001 appuser \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin appuser

WORKDIR /app

COPY --from=builder --chown=root:root /opt/venv /opt/venv
COPY --from=builder --chown=root:root /build/dbt_packages /app/dbt_packages
COPY --chown=root:root dbt_project.yml profiles.yml packages.yml package-lock.yml ./
COPY --chown=root:root models ./models
COPY --chown=root:root macros ./macros
COPY --chown=root:root seeds ./seeds
COPY --chown=root:root snapshots ./snapshots
COPY --chown=root:root tests ./tests
COPY --chown=root:root analyses ./analyses
COPY --chown=root:root scripts/run_dbt.py ./scripts/run_dbt.py

RUN chmod -R a+rX,a-w /app

USER 10001:10001

ENTRYPOINT ["python", "/app/scripts/run_dbt.py"]
