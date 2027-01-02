# Software Bill of Materials — bulletproof-a2a-gateway

A machine-readable CycloneDX 1.6 SBOM is committed alongside this document:
[`a2a-gateway.cyclonedx.json`](a2a-gateway.cyclonedx.json).

- **Format:** CycloneDX 1.6 (JSON)
- **Generated from:** a clean virtualenv install of the direct dependencies, then serialized
  with `cyclonedx-py`. The direct dependencies are declared as ranges in
  [`requirements.in`](../requirements.in) and locked, with hashes, in
  [`requirements.txt`](../requirements.txt).

> **The committed JSON describes 1.5.1.** Its root component is `bulletproof-a2a-gateway`
> 1.5.1 and its 27 components are exactly the versions in the `requirements.txt` lock. It was
> last regenerated (for 1.4.0) on 2026-12-21 with `cyclonedx-py` 7.3.1 (first generated for 1.2.0 on 2026-10-29):
> `pip install --require-hashes -r requirements.txt` into a fresh virtualenv, `pip` removed
> (as in the Docker image), then `cyclonedx-py environment --pyproject <file> --mc-type
> application --output-reproducible <venv>/bin/python`, where `<file>` is a minimal PEP 621
> `pyproject.toml` that names the project, its version (`src/__init__.py`) and the
> `requirements.in` ranges. Regenerate it the same way after you change the lock.
> 1.2.1 to 1.2.15 change no dependency. 1.2.16 updates `opentelemetry-api` 1.45.1 -> 1.45.2.
> 1.2.17 adds `cryptography` (Ed25519 verification of AAB decisions, `src/authz.py`) and with it
> `cffi` and `pycparser`; those three components and the root version are the only differences
> from the 1.2.16 JSON. 1.2.18 changes no dependency; the root version is the only difference
> from the 1.2.17 JSON. 1.3.0 changes no dependency; the root version is the only difference
> from the 1.2.18 JSON. 1.4.0 adds `bulletproof-authz-broker` 0.5.0 (`src/web_read.py`); that
> component, the root version and the dependency edges to it are the only differences from
> the 1.3.0 JSON. 1.4.1 changes no dependency; the root version is the only difference from
> the 1.4.0 JSON (set by hand on 2026-12-21, as the lock did not change). 1.5.0 and
> 1.5.1 change no dependency either; the root version was set by hand on 2027-01-01.

> **Reproducibility.** Since 1.2.0, `requirements.txt` is a hash-pinned lock compiled from
> `requirements.in` (`uv pip compile … --generate-hashes`; the exact command is in the file's
> header). `pip install -r requirements.txt` and the Dockerfile install exactly the versions
> below, and dependency scanners (`trivy fs`, Code Hardener) can read them. Edit
> `requirements.in`, then regenerate the lock.

## Direct dependencies

From [`requirements.in`](../requirements.in) — seven packages, at the versions locked in
[`requirements.txt`](../requirements.txt):

| Package | Resolved version | License | Purpose |
|---------|------------------|---------|---------|
| `fastapi` | 0.162.0 | MIT | Web framework — routing, request/response models, dependency injection. |
| `uvicorn[standard]` | 0.54.0 | BSD-3-Clause | ASGI server that runs the app. `[standard]` adds `uvloop`, `httptools`, `websockets`, `watchfiles`. |
| `pydantic` | 2.14.1 | MIT | Request/response validation models (`InvokeRequest`, job records, etc.). |
| `httpx` | 0.28.1 | BSD-3-Clause | Async HTTP client used to POST audit events to the audit sink. |
| `pyyaml` | 6.0.3 | MIT | Parses `registry/capabilities.yaml` into the agent registry. |
| `cryptography` | 50.0.2 | Apache-2.0 OR BSD-3-Clause | Verifies the Ed25519 signature on each AAB decision (`src/authz.py`, since 1.2.17). |
| `bulletproof-authz-broker` | 0.5.0 (commit `5ef4282d`, GitHub archive, hash-pinned) | Apache-2.0 | The broker's web adapter and PEP client (`aab.pep.web`, `aab.pep.client`) behind `POST /api/v1/web/read` (`src/web_read.py`). Its own dependencies are the six packages above, so it adds no other package. It is the one source (sdist) dependency: the Dockerfile builds it with `setuptools` from the hash-pinned `requirements-build.txt` and no build isolation, then removes `setuptools`, so the image carries no build backend. |

`python-jose[cryptography]` was previously declared but never imported by any module. It was
removed in 1.2.0, eliminating the `cryptography`/`cffi`/`ecdsa`/`rsa`/`pyasn1` sub-tree. 1.2.17
brings `cryptography` (with `cffi` and `pycparser`) back as a direct, used dependency; `ecdsa`,
`rsa` and `pyasn1` stay out.

Test-only dependencies live in [`requirements-dev.in`](../requirements-dev.in) (`pytest`),
locked in [`requirements-dev.txt`](../requirements-dev.txt), and are not part of the runtime
closure.

## Full runtime closure (27 components)

Permissive licenses throughout — no copyleft/GPL.

| License | Components |
|---------|-----------:|
| MIT | 11 |
| MIT-0 (`cffi`) | 1 |
| BSD-3-Clause / BSD | 9 |
| Apache-2.0 OR BSD-3-Clause (`cryptography`) | 1 |
| Apache Software License OR MIT (`uvloop`) | 1 |
| MPL-2.0 (`certifi`) | 1 |
| PSF-2.0 (`typing_extensions`) | 1 |
| Apache-2.0 (`opentelemetry-api`, `bulletproof-authz-broker`) | 2 |

MPL-2.0 (`certifi`) is a file-level weak copyleft that does not affect the gateway's Apache-2.0
licensing when used as an unmodified library dependency.

## Transitive dependencies

The 20 transitive components pulled in by the seven direct deps and the `uvicorn[standard]`
extra: `starlette`, `anyio`, `idna`, `typing_extensions`, `typing-inspection`,
`annotated-types`, `annotated-doc`, `pydantic_core`, `httpcore`, `h11`, `certifi`, `click`,
`uvloop`, `httptools`, `websockets`, `watchfiles`, `python-dotenv`, `opentelemetry-api`
(required by the locked `fastapi` 0.162.0), and `cffi` and `pycparser` (required by
`cryptography`).

## Base image

- **Runtime image:** `python:3.12-slim` (Debian 13). The Dockerfile applies pending Debian
  updates (`apt-get upgrade`), installs the locked `requirements.txt` with `--require-hashes`,
  then uninstalls `pip` (unused at runtime, and its vendored packages carry HIGH CVEs). It
  installs no `curl`: the healthcheck uses Python's `urllib.request`. It runs as a non-root
  `appuser` (uid 10001). Rebuild regularly to pick up Debian and Python security updates.

## Supply-chain scanning

The 1.2.17 release image was scanned on 2026-12-09 with `trivy image --severity
HIGH,CRITICAL`; [SECURITY-ACCEPTED-RISK.md](SECURITY-ACCEPTED-RISK.md) is that scan's report.
It accepts **47 HIGH** (0 CRITICAL) in Debian 13.8 base packages: 11 CVEs, in the util-linux
family, libacl1, systemd libraries, ncurses, perl-base and SQLite, for which Debian has
published **no fix**. The two OpenSSL CVEs accepted for 1.2.16 now have a Debian fix, which the
build's `apt-get upgrade` applies. The first 1.2.17 candidate locked `cryptography` 46.0.7 and was
blocked by three HIGH with fixes (CVE-2026-69247, CVE-2026-69249, GHSA-537c-gmf6-5ccf); the
release locks 50.0.2.

The 1.2.16 release image (2026-11-28) accepted 53 HIGH: 13 CVEs, the same set plus two in
OpenSSL. The release rule behind that report blocks any HIGH or CRITICAL that has a
fix and any in a Python package, so none is in the image's Python packages.

The earlier scan, 2026-10-29 with Trivy 0.69.1 (1.2.0 on Debian 13.7):

| Target | Command | CRITICAL | HIGH |
|--------|---------|---------:|-----:|
| Python dependencies (`requirements.txt` lock) | `trivy fs --scanners vuln --severity HIGH,CRITICAL .` | 0 | 0 |
| Container image, Python packages | `trivy image --severity HIGH,CRITICAL <image>` | 0 | 0 |
| Container image, Debian 13.7 OS packages | same | 0 | **44** |

Those 44 HIGH were 8 CVEs (util-linux family, libacl1, systemd libraries, ncurses, perl-base),
none with a Debian fix. For comparison, the 1.1.0 image
(`python:3.11-slim` + `curl`) scanned at 50 HIGH: the same base-OS findings plus `curl` /
`libcurl4t64` (CVE-2026-12064, CVE-2026-8458) and two in setuptools' vendored `jaraco.context`
and `wheel`, all removed in 1.2.0.

The earlier Code Hardener run (`trivy`, `grype`, `syft`, 2026-07-24) reported 0 critical /
0 high against the source tree and Dockerfile of the time, when `requirements.txt` held only
version ranges and no lock; it does not describe today's image. Full results of that run: [scan/scan-report.md](scan/scan-report.md). Machine-readable
SARIF: [scan/scan-report.sarif.json](scan/scan-report.sarif.json).

## License

Apache-2.0 © 2026 bulletproofsoftware-ai. See [LICENSE](../LICENSE) and [NOTICE](../NOTICE).
