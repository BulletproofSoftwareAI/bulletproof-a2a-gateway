# Software Bill of Materials — bulletproof-a2a-gateway

A machine-readable CycloneDX 1.6 SBOM is committed alongside this document:
[`a2a-gateway.cyclonedx.json`](a2a-gateway.cyclonedx.json).

- **Format:** CycloneDX 1.6 (JSON)
- **Generated from:** a clean virtualenv install of the direct dependencies, then serialized
  with `cyclonedx-py`. The direct dependencies are declared as ranges in
  [`requirements.in`](../requirements.in) and locked, with hashes, in
  [`requirements.txt`](../requirements.txt).

> **The committed JSON describes 1.2.0.** Its root component is `bulletproof-a2a-gateway`
> 1.2.0 and its 23 components are exactly the versions in the `requirements.txt` lock. It was
> generated on 2026-10-29 with `cyclonedx-py` 7.3.1:
> `pip install --require-hashes -r requirements.txt` into a fresh virtualenv, `pip` removed
> (as in the Docker image), then `cyclonedx-py environment --pyproject <file> --mc-type
> application --output-reproducible <venv>/bin/python`, where `<file>` is a minimal PEP 621
> `pyproject.toml` that names the project, its version (`src/__init__.py`) and the
> `requirements.in` ranges. Regenerate it the same way after you change the lock.
> 1.2.1 to 1.2.15 change no dependency. Commit `75ad8b1` on `main`, after 1.2.15, raises
> `opentelemetry-api` from 1.45.1 to 1.45.2 in the lock, and the JSON was not regenerated: it
> still lists `opentelemetry-api` 1.45.1 and a root component of 1.2.0. The other 22 components
> match the lock. Regenerate the JSON as above to bring it level.

> **Reproducibility.** Since 1.2.0, `requirements.txt` is a hash-pinned lock compiled from
> `requirements.in` (`uv pip compile … --generate-hashes`; the exact command is in the file's
> header). `pip install -r requirements.txt` and the Dockerfile install exactly the versions
> below, and dependency scanners (`trivy fs`, Code Hardener) can read them. Edit
> `requirements.in`, then regenerate the lock.

## Direct dependencies

From [`requirements.in`](../requirements.in) — five packages, at the versions locked in
[`requirements.txt`](../requirements.txt) on 2026-10-29:

| Package | Resolved version | License | Purpose |
|---------|------------------|---------|---------|
| `fastapi` | 0.162.0 | MIT | Web framework — routing, request/response models, dependency injection. |
| `uvicorn[standard]` | 0.54.0 | BSD-3-Clause | ASGI server that runs the app. `[standard]` adds `uvloop`, `httptools`, `websockets`, `watchfiles`. |
| `pydantic` | 2.14.1 | MIT | Request/response validation models (`InvokeRequest`, job records, etc.). |
| `httpx` | 0.28.1 | BSD-3-Clause | Async HTTP client used to POST audit events to the audit sink. |
| `pyyaml` | 6.0.3 | MIT | Parses `registry/capabilities.yaml` into the agent registry. |

`python-jose[cryptography]` was previously declared but never imported by any module. It was
removed, eliminating the entire `cryptography`/`cffi`/`ecdsa`/`rsa`/`pyasn1` sub-tree from the
runtime closure.

Test-only dependencies live in [`requirements-dev.in`](../requirements-dev.in) (`pytest`),
locked in [`requirements-dev.txt`](../requirements-dev.txt), and are not part of the runtime
closure.

## Full runtime closure (23 components)

Permissive licenses throughout — no copyleft/GPL.

| License | Components |
|---------|-----------:|
| MIT | 11 |
| BSD-3-Clause / BSD | 8 |
| Apache Software License OR MIT (`uvloop`) | 1 |
| MPL-2.0 (`certifi`) | 1 |
| PSF-2.0 (`typing_extensions`) | 1 |
| Apache-2.0 (`opentelemetry-api`) | 1 |

MPL-2.0 (`certifi`) is a file-level weak copyleft that does not affect the gateway's Apache-2.0
licensing when used as an unmodified library dependency.

## Transitive dependencies

The 18 transitive components pulled in by the five direct deps and the `uvicorn[standard]`
extra: `starlette`, `anyio`, `idna`, `typing_extensions`, `typing-inspection`,
`annotated-types`, `annotated-doc`, `pydantic_core`, `httpcore`, `h11`, `certifi`, `click`,
`uvloop`, `httptools`, `websockets`, `watchfiles`, `python-dotenv`, and `opentelemetry-api`
(required by the locked `fastapi` 0.162.0).

## Base image

- **Runtime image:** `python:3.12-slim` (Debian 13). The Dockerfile applies pending Debian
  updates (`apt-get upgrade`), installs the locked `requirements.txt` with `--require-hashes`,
  then uninstalls `pip` (unused at runtime, and its vendored packages carry HIGH CVEs). It
  installs no `curl`: the healthcheck uses Python's `urllib.request`. It runs as a non-root
  `appuser` (uid 10001). Rebuild regularly to pick up Debian and Python security updates.

## Supply-chain scanning

Scanned 2026-10-29 with Trivy 0.69.1:

| Target | Command | CRITICAL | HIGH |
|--------|---------|---------:|-----:|
| Python dependencies (`requirements.txt` lock) | `trivy fs --scanners vuln --severity HIGH,CRITICAL .` | 0 | 0 |
| Container image, Python packages | `trivy image --severity HIGH,CRITICAL <image>` | 0 | 0 |
| Container image, Debian 13.7 OS packages | same | 0 | **44** |

The 44 HIGH are 8 CVEs in Debian base packages (util-linux family, libacl1, systemd libraries,
ncurses, perl-base) for which Debian has published **no fix**; each is listed in
[SECURITY-ACCEPTED-RISK.md](SECURITY-ACCEPTED-RISK.md). For comparison, the 1.1.0 image
(`python:3.11-slim` + `curl`) scanned at 50 HIGH: the same base-OS findings plus `curl` /
`libcurl4t64` (CVE-2026-12064, CVE-2026-8458) and two in setuptools' vendored `jaraco.context`
and `wheel`, all removed in 1.2.0.

The earlier Code Hardener run (`trivy`, `grype`, `syft`, 2026-07-24) reported 0 critical /
0 high against the source tree and Dockerfile of the time, when `requirements.txt` held only
version ranges and no lock; it does not describe today's image. Full results of that run: [scan/scan-report.md](scan/scan-report.md). Machine-readable
SARIF: [scan/scan-report.sarif.json](scan/scan-report.sarif.json).

## License

Apache-2.0 © 2026 bulletproofsoftware-ai. See [LICENSE](../LICENSE) and [NOTICE](../NOTICE).
