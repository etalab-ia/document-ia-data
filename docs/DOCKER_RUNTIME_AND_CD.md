# Docker Runtime, Security Hardening & CI/CD (`docia-dbt`)

This document is the technical reference for building, hardening, running, and publishing the `docia-dbt` container image from `etalab-ia/document-ia-data`. It records all architectural decisions aligned with `document-ia-infra/stacks/dbt` (ADR-009 / issue #28) and `document-ia-infra/stacks/postgres_analytics`.

---

## 1. Runtime Contract (`stacks/dbt` on Scaleway Kapsule)

The Kubernetes CronJob `dbt-transform` deployed in the `docia-dbt` namespace enforces the following runtime invariants:

| Constraint | Value / Policy |
|---|---|
| Target architecture | `linux/amd64` (Kapsule `api-system` nodes) |
| Registry & tag policy | `rg.fr-par.scw.cloud/registry-documentia-shared/docia-dbt:<semver-tag>` (explicit SemVer tag e.g. `v0.1.0`; `:latest` is strictly forbidden) |
| Pod security context | `runAsNonRoot: true`, `runAsUser: 10001`, `runAsGroup: 10001`, `allowPrivilegeEscalation: false`, `capabilities.drop: ["ALL"]`, `readOnlyRootFilesystem: true` |
| Writable filesystem | `/tmp` only (`emptyDir`, 512Mi) |
| Network egress | Strictly `<analytics_db_private_host>/32:5432` (PostgreSQL TLS), CoreDNS `:53`, and HTTPS `:443` (Scaleway Cockpit Loki). **No GitHub or PyPI access at runtime.** |
| Database target | Scaleway Managed PostgreSQL 16 (`docia_analytics`), single role `dbt`, target `prod` / schema `dbt_prod`, `DBT_SSLMODE=require` |
| Entrypoint | Image `ENTRYPOINT ["python", "/app/scripts/run_dbt.py"]` (not overridden by Kubernetes) |

### Environment Variables Contract

| Variable | Source | Required | Default | Description |
|---|---|---|---|---|
| `DBT_PASSWORD` | K8s Secret (`docia-cron-dbt-secret`) | Yes | — | Password for PostgreSQL role `dbt` (never logged) |
| `LOKI_BEARER_TOKEN` | K8s Secret (`docia-cron-dbt-secret`) | When Loki enabled | — | Scaleway Cockpit push token (`Authorization: Bearer`, never logged) |
| `APP_ENV` | Pod `env` | No | `DBT_TARGET` | Environment label sent to Loki (e.g. `shared`) |
| `DBT_TARGET` | Pod `env` | No | `prod` | dbt target (`prod` on Kapsule, `dev` locally) |
| `DBT_SCHEMA` | Pod `env` | No | `dbt_prod` | Target PostgreSQL schema |
| `DBT_HOST` | Pod `env` | Yes | — | Private IP / hostname of `pg-analytics` |
| `DBT_PORT` | Pod `env` | No | `5432` | PostgreSQL port |
| `DBT_DBNAME` | Pod `env` | Yes | `docia_analytics` | Analytics database name |
| `DBT_USER` | Pod `env` | Yes | `dbt` | PostgreSQL role (`dbt` on Scaleway) |
| `DBT_SSLMODE` | Pod `env` | No | `require` | PostgreSQL TLS mode |
| `DBT_THREADS` | Pod `env` | No | `4` | dbt concurrency |
| `DBT_TARGET_PATH` | Pod `env` / Dockerfile | No | `/tmp/dbt-target` | Writable dbt target artifacts directory |
| `DBT_LOG_PATH` | Pod `env` / Dockerfile | No | `/tmp/dbt-logs` | Writable dbt log directory |
| `DBT_PROFILES_DIR` | Dockerfile / entrypoint | No | `/tmp/.dbt` | Writable directory containing symlink to `/app/profiles.yml` |
| `HOME` | Pod `env` / Dockerfile | No | `/tmp` | Writable home directory for UID `10001` |
| `DBT_SEND_ANONYMOUS_USAGE_STATS` | Pod `env` / Dockerfile | No | `false` | Disables dbt telemetry |
| `DBT_FRESHNESS_CHECK_ENABLED` | Pod `env` | No | `true` | Enables pre-build `dbt source freshness` guard |
| `DBT_FRESHNESS_MAX_AGE_HOURS` | Pod `env` | No | `24` | Freshness `warn_after` threshold (`error_after` on `data_prod` = `+12h`) |
| `LOKI_LOGGING_ENABLED` | Pod `env` | No | `false` | Explicit switch enabling HTTPS push to Loki (`true` in Kapsule) |
| `LOKI_URL` | Pod `env` | When Loki enabled | — | Scaleway Cockpit push URL (`https://<id>.logs.cockpit.<region>.scw.cloud/loki/api/v1/push`) |

---

## 2. Container Image Architecture & Security Decisions

```mermaid
flowchart LR
    subgraph Builder["Stage 1: builder (python:3.12-slim + ghcr.io/astral-sh/uv:0.13.6)"]
        B1["COPY /uv binary & pyproject.toml + uv.lock"]
        B2["uv sync --frozen --no-dev --no-install-project --no-cache -> /opt/venv"]
        B3["dbt deps --project-dir /build"]
        B4["Defensive purge pip / setuptools / wheel & chmod a+rX,a-w"]
        B1 --> B2 --> B3 --> B4
    end

    subgraph Runtime["Stage 2: runtime (python:3.12-slim, UID 10001)"]
        R1["Purge system pip / setuptools / wheel / ensurepip"]
        R2["COPY /opt/venv & /app/dbt_packages (no /bin/uv)"]
        R3["COPY dbt project + analyses + scripts/run_dbt.py"]
        R4["chown root:root && chmod a+rX,a-w /app /opt/venv"]
        R5["USER 10001:10001 + ENTRYPOINT run_dbt.py"]
        R1 --> R2 --> R3 --> R4 --> R5
    end

    Builder --> Runtime
```

### Key Architectural Decisions

1. **Multi-stage `python:3.12-slim` + locked `uv` dependencies (`pyproject.toml` / `uv.lock`)**:
   - Keeps maintenance straightforward for analytics contributors (`Makefile` + `uv sync --frozen` / `uv run --frozen`) while guaranteeing deterministic, lockfile-pinned builds for `dbt-core~=1.12.0` and `dbt-postgres~=1.11.0` with a supply-chain cooldown (`exclude-newer = "1 week"` in `[tool.uv]`).
   - Runtime dependencies live in `[project.dependencies]`; dev/CI tools (`pytest`, `ruff` in `python-dev`; `sqlfluff`, `sqlfluff-templater-dbt` in `dev`) are excluded from the container image via `uv sync --frozen --no-dev --no-install-project --no-cache`.
   - `UV_PYTHON_DOWNLOADS=never` ensures `/opt/venv` binds to the container's `/usr/local/bin/python3` so symlinks remain valid when copied to the `runtime` stage.
2. **Offline-ready `dbt_packages/` at build time**:
   - `dbt deps` runs in the `builder` stage using `package-lock.yml` (`dbt-labs/dbt_utils` 1.4.1) and the resulting `/build/dbt_packages` directory is copied into `/app/dbt_packages`. Zero external network calls occur for package installation at runtime.
3. **Zero `git`, zero `pip`, and zero `uv` in the runtime image**:
   - `git` is never installed, `uv` is only copied into the `builder` stage (from the multi-arch OCI digest-pinned `ghcr.io/astral-sh/uv:0.13.6@sha256:af22a52f...`), and `pip` / `setuptools` / `wheel` / `ensurepip` are stripped from both `/opt/venv` and `/usr/local` to minimize CVE surface and prevent runtime package tampering.
4. **Read-only `/app` & writable `/tmp/.dbt` symlink**:
   - `/app` and `/opt/venv` are owned by `root:root` with `a+rX,a-w`.
   - Because `dbt-core` may attempt to write `.user.yml` inside `DBT_PROFILES_DIR`, `scripts/run_dbt.py` creates `/tmp/.dbt`, symlinks `/tmp/.dbt/profiles.yml -> /app/profiles.yml` (falling back to file copy if needed), and passes `--profiles-dir /tmp/.dbt`, `--target-path /tmp/dbt-target`, and `--log-path /tmp/dbt-logs` to all dbt commands.
5. **Connection check without `git` (`dbt debug --connection`)**:
   - Plain `dbt debug` fails with exit code `1` when the `git` CLI binary is absent.
   - `scripts/run_dbt.py` runs `dbt debug --connection`, which skips system dependency checks and validates only the dbt profile and PostgreSQL TLS connection. Verified in read-only container tests against PostgreSQL 16 without `git`.

---

## 3. Entrypoint Execution Flow & Observability (`scripts/run_dbt.py`)

```mermaid
sequenceDiagram
    autonumber
    participant K8S as CronJob (UID 10001, RO rootfs)
    participant PY as scripts/run_dbt.py (stdlib)
    participant TMP as /tmp (emptyDir)
    participant PG as pg-analytics (:5432, TLS)
    participant LOKI as Scaleway Cockpit Loki (:443)

    K8S->>PY: Start ENTRYPOINT
    PY->>TMP: Create /tmp/.dbt, /tmp/dbt-target, /tmp/dbt-logs & symlink profiles.yml
    PY->>LOKI: INFO run_started

    PY->>PG: dbt debug --connection --target $DBT_TARGET
    alt Connection failed
        PY->>LOKI: ERROR connection_check_failed
        PY-->>K8S: exit rc (non-zero)
    end

    opt DBT_FRESHNESS_CHECK_ENABLED=true
        PY->>PG: dbt source freshness --target $DBT_TARGET
        alt Freshness error_after breached
            PY->>TMP: Read /tmp/dbt-target/sources.json (counts + stale unique_ids only)
            PY->>LOKI: WARNING freshness_guard_failed
            PY-->>K8S: exit 0 (ADR-009 J+1 catch-up)
        end
    end

    PY->>PG: dbt build --target $DBT_TARGET --fail-fast
    PY->>TMP: Read /tmp/dbt-target/run_results.json (counts + failed unique_ids only)
    alt Build failed
        PY->>LOKI: ERROR build_failed (with failed_nodes)
        PY-->>K8S: exit rc (non-zero)
    else Build succeeded
        PY->>LOKI: INFO build_succeeded (with counts & duration_s)
        PY-->>K8S: exit 0
    end
```

### Security & Privacy Controls in `scripts/run_dbt.py`

- **Pure Python 3.12 stdlib**: zero third-party runtime libraries added.
- **Strict Loki URL validation**: enforces `https://` scheme, rejects embedded URL credentials (`user:pass@host`), and normalizes `/loki/api/v1/push` if missing.
- **Non-blocking telemetry**: Loki HTTP push uses a strict 10-second timeout; network/HTTP errors emit a sanitized `WARN` to `stderr` (`type(exc).__name__` and HTTP status code only) and never alter the dbt job exit code.
- **Zero secret or business data leakage**:
  - `DBT_PASSWORD` and `LOKI_BEARER_TOKEN` are never printed or included in JSON payloads.
  - Only dbt metadata (`pass_count`, `warn_count`, `error_count`, `skip_count`, `duration_s`, and dbt `unique_id` identifiers) are extracted from `run_results.json` / `sources.json`; raw SQL error messages and table contents are never forwarded to Loki.

---

## 4. Source Freshness Guard (`models/staging/_sources.yml`)

- Configured using dbt 1.12 `config:` syntax (zero deprecation warnings):
  - `data_prod.event_store`: `loaded_at_field: created_at`, `warn_after` = `DBT_FRESHNESS_MAX_AGE_HOURS` (default `24h`), `error_after` = `DBT_FRESHNESS_MAX_AGE_HOURS + 12` (default `36h`).
  - `data_staging.event_store` and `data_sandbox.event_store`: `warn_after` only (no `error_after`), so low-traffic staging/sandbox periods never block `dbt_prod`.
- **ADR-009 catch-up policy**: when `dbt source freshness` exits non-zero, `scripts/run_dbt.py` logs a `WARNING` event to stdout and Loki and exits with code `0`, allowing automatic catch-up on the next scheduled run (`J+1`).
- **Data & unit test resilience (#1)**: source `relationships` tests on `event_store.organization_id` use `severity: warn` (consistent with the `LEFT JOIN` in `core_executions`), `core_organizations` and `core_executions` enforce composite keys `(env, id)` / `(env, execution_id)` via `dbt_utils.unique_combination_of_columns`, and native dbt 1.12 `unit_tests:` validate SQL transformations on every `dbt build`.

---

## 5. CI/CD Workflows

### Continuous Integration (`.github/workflows/ci.yml`)
Triggered on `pull_request` and `push` to `main`. Runs entirely against ephemeral GitHub-hosted services (never touches the private Scaleway VPC):
1. **`python` job**: `astral-sh/setup-uv` (SHA-pinned) + `uv sync --frozen --only-group python-dev` → `uv run --no-sync ruff check scripts/ tests_py/` and `uv run --no-sync pytest tests_py/`.
2. **`dbt` job**: `astral-sh/setup-uv` + `uv sync --frozen` against ephemeral `postgres:16` → `dbt deps`, `dbt debug`, `sqlfluff lint models/`, sample seed of `data_{prod,staging,sandbox}.{organization,event_store}` (including shared org/execution IDs and an orphan sandbox event), `dbt source freshness`, `dbt build --fail-fast`.
3. **`docker-smoke` job**: builds `linux/amd64` image and executes the hardened read-only smoke test (`--read-only --tmpfs /tmp:rw,size=64m --user 10001:10001 --cap-drop=ALL --security-opt=no-new-privileges`) verifying `dbt_utils`, absence of `git`, `pip`, `ensurepip`, and `uv`/`uvx`, `dbt --version`, `dbt parse --target prod`, plus an end-to-end entrypoint run against seeded `postgres:16`.

### Continuous Delivery (`.github/workflows/cd.yml`)
Triggered on GitHub `release` (`released`) or manual `workflow_dispatch` (from `main` with explicit `tag` input). The workflow splits privileges across two jobs:
1. **`build-and-push` job (`permissions: contents: read`)**:
   - **Strict SemVer validation**: matches `^v[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z-]+(\.[0-9A-Za-z-]+)*)?$` and explicitly rejects `latest`.
   - **Build & hardened smoke test** (`linux/amd64`, `--read-only`, UID `10001`, `--cap-drop=ALL`, `no-new-privileges`).
   - **Scaleway Container Registry push & digest extraction**:
     - Repository Variable: `SCW_REGISTRY_ENDPOINT` (`rg.fr-par.scw.cloud/registry-documentia-shared`)
     - Repository Secret: `SCW_REGISTRY_SECRET_KEY` (IAM application `ci-registry-documentia-shared`, username `nologin`)
     - Pushes `${SCW_REGISTRY_ENDPOINT}/docia-dbt:${TAG}` exclusively, extracts the registry digest from `docker inspect` (`RepoDigests`), validates `^sha256:[0-9a-f]{64}$`, writes a summary table to `$GITHUB_STEP_SUMMARY`, and exports `tag`, `image_ref`, `digest`, and `pinned_ref` (`<image_ref>@<digest>`) as job outputs.
2. **`update-release` job (`needs: build-and-push`, `permissions: contents: write`, zero registry secret access)**:
   - Fetches the existing GitHub Release body for `${TAG}` via `gh release view`. On `workflow_dispatch`, if no GitHub Release exists for that tag (`release not found` / `HTTP 404`), the job logs a notice and exits cleanly (`0`); on `release` events, any fetch error fails the job.
   - Runs `scripts/update_release_notes.py` (pure Python 3.12 stdlib) to idempotently insert or replace a Markdown metadata table delimited by `<!-- docia-dbt-image:start -->` / `<!-- docia-dbt-image:end -->` containing the **Tag**, **Digest (SHA256)**, **Image (tagged)**, and **Image (pinned)** references.
   - Updates the GitHub Release via `gh release edit --notes-file` without interpolating untrusted values into shell commands.

---

## 6. Local Hardened Verification

```bash
docker build --platform linux/amd64 -t docia-dbt:v0.1.0 .
```

### Linux (`--network=host`)
```bash
docker run --rm \
  --read-only \
  --tmpfs /tmp:rw,size=512m \
  --user 10001:10001 \
  --cap-drop=ALL \
  --security-opt=no-new-privileges \
  --network=host \
  -e DBT_TARGET=dev \
  -e DBT_SCHEMA=dbt_dev \
  -e DBT_HOST=127.0.0.1 \
  -e DBT_PORT=15432 \
  -e DBT_DBNAME=docia_analytics \
  -e DBT_USER=dbt \
  -e DBT_PASSWORD="<password>" \
  -e DBT_SSLMODE=require \
  -e DBT_THREADS=4 \
  -e DBT_FRESHNESS_CHECK_ENABLED=true \
  -e DBT_FRESHNESS_MAX_AGE_HOURS=24 \
  -e LOKI_LOGGING_ENABLED=false \
  docia-dbt:v0.1.0
```

### macOS (`host.docker.internal`)
On macOS Docker Desktop, `--network=host` does not expose host loopback tunnels. Omit `--network=host` and set `-e DBT_HOST=host.docker.internal` instead.
