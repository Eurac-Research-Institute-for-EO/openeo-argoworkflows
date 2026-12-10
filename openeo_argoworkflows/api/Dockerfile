# Pin the Debian release explicitly so a base-image retag cannot silently
# switch distributions. Bump deliberately (and rebuild regularly for patches).
ARG PYTHON_IMAGE=python:3.11-slim-trixie

FROM ${PYTHON_IMAGE} AS base

WORKDIR /opt

ARG POETRY_VERSION="1.8.3"

ENV POETRY_VIRTUALENVS_IN_PROJECT=1
ENV POETRY_HOME=/opt/poetry
ENV VIRTUAL_ENV=/opt/openeo_argoworkflows_api/.venv
ENV PATH="${VIRTUAL_ENV}/bin:${PATH}"
ENV PIP_NO_CACHE_DIR=1

COPY ./README.md ./pyproject.toml ./poetry.lock /opt/

# Poetry lives in its own venv (POETRY_HOME) so that it and its dependencies are
# not installed into the application venv. Poetry still installs into the app
# venv because VIRTUAL_ENV points at it. Only the `poetry` binary is exposed on
# PATH, so `python`/`pip` keep resolving to the app venv.
RUN python3 -m venv ${POETRY_HOME} && \
    ${POETRY_HOME}/bin/pip install poetry==${POETRY_VERSION} && \
    ln -s ${POETRY_HOME}/bin/poetry /usr/local/bin/poetry && \
    python3 -m venv $VIRTUAL_ENV && \
    $VIRTUAL_ENV/bin/pip install -U pip setuptools

# ------------------------------------------------------------------
# test — install dev dependencies & PostgreSQL, run the test suite
# ------------------------------------------------------------------
FROM base AS test

ARG USER_ID=1000
ARG GROUP_ID=1000

ENV USERNAME=api

RUN apt-get update && apt-get install -y --no-install-recommends \
    postgresql \
    postgresql-client \
    git \
    && rm -rf /var/lib/apt/lists/*

RUN poetry install --all-extras

COPY ./openeo_argoworkflows_api /opt/openeo_argoworkflows_api
COPY ./tests /opt/tests
COPY ./.devcontainer /opt/.devcontainer

# pytest-postgresql needs the pg_ctl executable; default location
ENV PATH="/usr/lib/postgresql/*/bin:${PATH}"

RUN addgroup --gid ${GROUP_ID} ${USERNAME} && \
    adduser --disabled-password --gecos '' --uid ${USER_ID} --gid ${GROUP_ID} ${USERNAME} && \
    chown -R ${USER_ID}:${GROUP_ID} /opt/tests /opt

USER ${USER_ID}:${GROUP_ID}

WORKDIR /opt
CMD ["python", "-m", "pytest", "tests/", "-x", "-v", "--no-header"]

# ------------------------------------------------------------------
# builder — resolve and install the main dependencies only
# ------------------------------------------------------------------
FROM base AS builder

RUN poetry install --only main

# ------------------------------------------------------------------
# prod — minimal production image (no Poetry, no build tooling)
# ------------------------------------------------------------------
FROM ${PYTHON_IMAGE} AS prod

ARG USER_ID=1000
ARG GROUP_ID=1000

ENV USERNAME=api
ENV VIRTUAL_ENV=/opt/openeo_argoworkflows_api/.venv
ENV PATH="${VIRTUAL_ENV}/bin:${PATH}"
ENV PYTHONUNBUFFERED=1

# Pick up Debian security fixes published after the base image was built.
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*

# Same paths as in the builder: the venv's editable install of the root package
# points at /opt, and the alembic dir is /opt/openeo_argoworkflows_api/psql.
# Everything stays owned by root so the runtime user cannot modify the venv or
# the application code.
COPY --from=builder /opt/openeo_argoworkflows_api/.venv /opt/openeo_argoworkflows_api/.venv
COPY ./openeo_argoworkflows_api /opt/openeo_argoworkflows_api

# Byte-compile the app code now; the runtime user cannot write __pycache__.
RUN python -m compileall -q -x '/\.venv/' /opt/openeo_argoworkflows_api

# Unprivileged runtime user without a login shell.
RUN addgroup --gid ${GROUP_ID} ${USERNAME} && \
    adduser --disabled-password --gecos '' --shell /usr/sbin/nologin \
        --uid ${USER_ID} --gid ${GROUP_ID} ${USERNAME}

# Numeric UID:GID so Kubernetes runAsNonRoot can verify it.
USER ${USER_ID}:${GROUP_ID}

WORKDIR /opt/openeo_argoworkflows_api

EXPOSE 8000

CMD ["uvicorn", "openeo_argoworkflows_api.app:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "8"]
