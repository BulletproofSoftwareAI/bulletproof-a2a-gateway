FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

WORKDIR /app

# Pick up any Debian security fixes published since the base image was built.
# Base-OS HIGHs with no upstream fix are listed in docs/SECURITY-ACCEPTED-RISK.md.
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*

# Install the hash-pinned runtime set, then remove pip. The gateway never runs
# pip, and pip carries vendored copies of other packages (pip/_vendor) with HIGH
# CVEs that upgrading pip does not clear: pip 26.2.2 still vendors msgpack
# 1.1.2, urllib3 2.7.0 and setuptools 70.3.0. python:3.12-slim ships no
# setuptools or wheel (3.11-slim did, with vendored HIGHs of their own).
# No curl: the HEALTHCHECK below uses the Python standard library instead, so
# the image carries no HTTP client binary (and none of curl's CVEs).
# bulletproof-authz-broker is the one source (sdist) dependency: its build backend comes
# from the hash-pinned requirements-build.txt (bind-mounted, so no layer holds it) and the
# build runs without isolation, so pip never fetches an unpinned setuptools; setuptools is
# removed again with pip.
COPY requirements.txt .
RUN --mount=type=bind,source=requirements-build.txt,target=/tmp/requirements-build.txt \
    pip install --no-cache-dir --root-user-action=ignore --require-hashes -r /tmp/requirements-build.txt \
    && pip install --no-cache-dir --root-user-action=ignore --require-hashes --no-build-isolation -r requirements.txt \
    && python -m pip uninstall --yes --root-user-action=ignore setuptools pip

COPY src/ src/
COPY registry/ registry/
COPY examples/ examples/

# Run as a non-root user (CIS Docker Benchmark DS-0002 / opengrep missing-user).
# python:3.12-slim does not ship a non-root user, so create one.
RUN useradd --create-home --uid 10001 appuser \
    && chown -R appuser:appuser /app
USER appuser

EXPOSE 8100

HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD ["python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8100/health', timeout=4).status == 200 else 1)"]

CMD ["uvicorn", "src.main:app", "--host", "0.0.0.0", "--port", "8100"]
