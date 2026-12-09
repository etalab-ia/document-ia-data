"""Hardened entrypoint for the docia-dbt Kubernetes CronJob.

Prepares writable directories under /tmp (for readOnlyRootFilesystem pods),
verifies PostgreSQL connectivity, optionally enforces a dbt source freshness
guard (ADR-009: exits 0 with WARNING when stale so J+1 catches up), runs
``dbt build --fail-fast``, and ships structured JSON logs to Scaleway Cockpit
Loki without leaking secrets or business data.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any, TypedDict

LOKI_PUSH_SUFFIX = "/loki/api/v1/push"
LOKI_TIMEOUT_SECONDS = 10.0
TRUTHY_VALUES = frozenset({"1", "true", "yes", "on"})
DBT_TARGET_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


class RunResultsSummary(TypedDict):
    """Safe summary extracted from dbt run_results.json."""

    pass_count: int
    warn_count: int
    error_count: int
    skip_count: int
    failed_nodes: list[str]


class FreshnessSummary(TypedDict):
    """Safe summary extracted from dbt sources.json."""

    sources_file_present: bool
    pass_count: int
    warn_count: int
    error_count: int
    runtime_error_count: int
    stale_sources: list[str]
    runtime_error_sources: list[str]


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject HTTP redirects on Loki POST requests to prevent TLS downgrade or SSRF."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"Redirect not allowed ({msg})",
            headers,
            fp,
        )


def _build_https_opener() -> urllib.request.OpenerDirector:
    """Build a restricted urllib opener supporting only HTTPS without redirects."""
    opener = urllib.request.OpenerDirector()
    opener.add_handler(urllib.request.HTTPSHandler())
    opener.add_handler(_NoRedirectHandler())
    opener.add_handler(urllib.request.HTTPErrorProcessor())
    opener.add_handler(urllib.request.HTTPDefaultErrorHandler())
    return opener


@dataclass(frozen=True)
class RunConfig:
    """Runtime configuration resolved from environment variables."""

    project_dir: Path
    profiles_dir: Path
    target_path: Path
    log_path: Path
    dbt_target: str
    freshness_enabled: bool
    loki_logging_enabled: bool
    loki_url: str | None
    loki_bearer_token: str | None = field(repr=False)
    loki_service_name: str
    loki_env: str
    loki_timeout_seconds: float = LOKI_TIMEOUT_SECONDS

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> RunConfig:
        source = os.environ if env is None else env
        dbt_target = source.get("DBT_TARGET", "prod").strip() or "prod"
        if not DBT_TARGET_PATTERN.fullmatch(dbt_target):
            raise ValueError("DBT_TARGET must match ^[A-Za-z0-9][A-Za-z0-9_-]*$")
        freshness_raw = source.get("DBT_FRESHNESS_CHECK_ENABLED", "true").strip().lower()
        freshness_enabled = freshness_raw in TRUTHY_VALUES
        loki_enabled_raw = source.get("LOKI_LOGGING_ENABLED", "false").strip().lower()
        loki_logging_enabled = loki_enabled_raw in TRUTHY_VALUES
        loki_url = source.get("LOKI_URL", "").strip() or None
        loki_bearer_token = source.get("LOKI_BEARER_TOKEN", "").strip() or None
        loki_service_name = source.get("LOKI_SERVICE_NAME", "dbt-transform").strip() or "dbt-transform"
        loki_env = (
            source.get("APP_ENV", "").strip()
            or source.get("LOKI_ENV", "").strip()
            or dbt_target
        )
        return cls(
            project_dir=Path(source.get("DBT_PROJECT_DIR", "/app")),
            profiles_dir=Path(source.get("DBT_PROFILES_DIR", "/tmp/.dbt")),
            target_path=Path(source.get("DBT_TARGET_PATH", "/tmp/dbt-target")),
            log_path=Path(source.get("DBT_LOG_PATH", "/tmp/dbt-logs")),
            dbt_target=dbt_target,
            freshness_enabled=freshness_enabled,
            loki_logging_enabled=loki_logging_enabled,
            loki_url=loki_url,
            loki_bearer_token=loki_bearer_token,
            loki_service_name=loki_service_name,
            loki_env=loki_env,
        )


def validate_and_normalize_loki_url(raw_url: str) -> str:
    """Validate that Loki URL uses HTTPS and normalize the push endpoint path."""
    cleaned = raw_url.strip()
    if not cleaned or any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        raise ValueError("LOKI_URL must not contain whitespace or control characters")

    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("LOKI_URL must be a valid https:// URL")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("LOKI_URL must not embed credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("LOKI_URL must not contain query parameters or fragments")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("LOKI_URL contains an invalid port") from exc

    path = parsed.path.rstrip("/")
    if not path:
        normalized_path = LOKI_PUSH_SUFFIX
    elif path.endswith(LOKI_PUSH_SUFFIX):
        normalized_path = path
    else:
        normalized_path = f"{path}{LOKI_PUSH_SUFFIX}"

    return urllib.parse.urlunparse(
        (parsed.scheme, parsed.netloc, normalized_path, "", "", "")
    )


def push_to_loki(
    *,
    config: RunConfig,
    level: str,
    record: dict[str, Any],
) -> bool:
    """Push a single structured JSON log record to Loki. Never raises."""
    if not config.loki_logging_enabled or not config.loki_url:
        return False

    try:
        endpoint = validate_and_normalize_loki_url(config.loki_url)
    except ValueError as exc:
        print(f"WARN: invalid LOKI_URL configuration ({exc}); skipping Loki push", file=sys.stderr, flush=True)
        return False

    timestamp_ns = str(time.time_ns())
    payload = {
        "streams": [
            {
                "stream": {
                    "service": config.loki_service_name,
                    "level": level.lower(),
                    "env": config.loki_env,
                },
                "values": [[timestamp_ns, json.dumps(record, ensure_ascii=False)]],
            }
        ]
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if config.loki_bearer_token:
        headers["Authorization"] = f"Bearer {config.loki_bearer_token}"

    request = urllib.request.Request(endpoint, data=data, headers=headers, method="POST")
    opener = _build_https_opener()
    try:
        with opener.open(request, timeout=config.loki_timeout_seconds) as response:
            return 200 <= response.status < 300
    except urllib.error.HTTPError as exc:
        print(
            f"WARN: Loki push failed with HTTP status {exc.code} ({type(exc).__name__})",
            file=sys.stderr,
            flush=True,
        )
        return False
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError) as exc:
        print(
            f"WARN: Loki push failed ({type(exc).__name__})",
            file=sys.stderr,
            flush=True,
        )
        return False


def emit_log(
    *,
    config: RunConfig,
    level: str,
    event: str,
    message: str,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Emit a structured JSON log to stdout and forward it to Loki."""
    record: dict[str, Any] = {
        "timestamp": datetime.now(UTC).isoformat(),
        "level": level.upper(),
        "service": config.loki_service_name,
        "env": config.loki_env,
        "target": config.dbt_target,
        "event": event,
        "message": message,
    }
    if extra:
        record.update(extra)

    print(json.dumps(record, ensure_ascii=False), flush=True)
    push_to_loki(config=config, level=level, record=record)
    return record


def prepare_runtime_dirs(config: RunConfig, base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Prepare writable dbt runtime directories under /tmp and return subprocess env."""
    config.profiles_dir.mkdir(parents=True, exist_ok=True)
    config.target_path.mkdir(parents=True, exist_ok=True)
    config.log_path.mkdir(parents=True, exist_ok=True)

    source_profiles = config.project_dir / "profiles.yml"
    dest_profiles = config.profiles_dir / "profiles.yml"

    resolved_source = source_profiles.resolve()
    if source_profiles.exists() and resolved_source != dest_profiles.resolve():
        if dest_profiles.is_symlink() or dest_profiles.exists():
            dest_profiles.unlink()
        try:
            dest_profiles.symlink_to(resolved_source)
        except OSError:
            _ = shutil.copyfile(resolved_source, dest_profiles)

    env = dict(os.environ if base_env is None else base_env)
    env.pop("LOKI_BEARER_TOKEN", None)
    env["DBT_PROFILES_DIR"] = str(config.profiles_dir)
    env["DBT_TARGET_PATH"] = str(config.target_path)
    env["DBT_LOG_PATH"] = str(config.log_path)
    env["DBT_SEND_ANONYMOUS_USAGE_STATS"] = "false"
    return env


def parse_run_results(target_path: Path) -> RunResultsSummary:
    """Extract safe summary counts and failed node unique_ids from run_results.json."""
    results_file = target_path / "run_results.json"
    summary: RunResultsSummary = {
        "pass_count": 0,
        "warn_count": 0,
        "error_count": 0,
        "skip_count": 0,
        "failed_nodes": [],
    }
    if not results_file.is_file():
        return summary

    try:
        payload = json.loads(results_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return summary

    if not isinstance(payload, dict):
        return summary

    results = payload.get("results")
    if not isinstance(results, list):
        return summary

    failed_nodes: list[str] = []
    for item in results:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status", "")).lower()
        unique_id = item.get("unique_id")
        if status in {"pass", "success"}:
            summary["pass_count"] += 1
        elif status == "warn":
            summary["warn_count"] += 1
        elif status in {"error", "fail", "runtime error"}:
            summary["error_count"] += 1
            if isinstance(unique_id, str) and unique_id:
                failed_nodes.append(unique_id)
        elif status in {"skipped", "skip"}:
            summary["skip_count"] += 1

    summary["failed_nodes"] = failed_nodes
    return summary


def parse_freshness_results(target_path: Path) -> FreshnessSummary:
    """Extract safe freshness summary and stale source unique_ids from sources.json."""
    sources_file = target_path / "sources.json"
    summary: FreshnessSummary = {
        "sources_file_present": False,
        "pass_count": 0,
        "warn_count": 0,
        "error_count": 0,
        "runtime_error_count": 0,
        "stale_sources": [],
        "runtime_error_sources": [],
    }
    if not sources_file.is_file():
        return summary

    try:
        payload = json.loads(sources_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return summary

    if not isinstance(payload, dict):
        return summary

    results = payload.get("results")
    if not isinstance(results, list):
        return summary

    summary["sources_file_present"] = True
    stale_sources: list[str] = []
    runtime_error_sources: list[str] = []
    for item in results:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status", "")).lower()
        unique_id = item.get("unique_id")
        if status == "pass":
            summary["pass_count"] += 1
        elif status == "warn":
            summary["warn_count"] += 1
        elif status == "error":
            summary["error_count"] += 1
            if isinstance(unique_id, str) and unique_id:
                stale_sources.append(unique_id)
        elif status == "runtime error":
            summary["runtime_error_count"] += 1
            if isinstance(unique_id, str) and unique_id:
                runtime_error_sources.append(unique_id)

    summary["stale_sources"] = stale_sources
    summary["runtime_error_sources"] = runtime_error_sources
    return summary


def run_dbt_command(
    args: list[str],
    *,
    config: RunConfig,
    env: dict[str, str],
    include_target_path: bool = True,
) -> int:
    """Execute a dbt CLI command with read-only-safe path flags."""
    cmd = [
        "dbt",
        *args,
        "--target",
        config.dbt_target,
        "--profiles-dir",
        str(config.profiles_dir),
        "--project-dir",
        str(config.project_dir),
        "--log-path",
        str(config.log_path),
    ]
    if include_target_path:
        cmd.extend(["--target-path", str(config.target_path)])

    completed = subprocess.run(cmd, env=env, check=False)
    return completed.returncode


def run(config: RunConfig | None = None) -> int:
    """Run the full dbt CronJob lifecycle and return the process exit code."""
    cfg = RunConfig.from_env() if config is None else config
    started_at = time.monotonic()

    env = prepare_runtime_dirs(cfg)
    emit_log(
        config=cfg,
        level="INFO",
        event="run_started",
        message="Starting dbt-transform run",
        extra={"freshness_check_enabled": cfg.freshness_enabled},
    )

    debug_rc = run_dbt_command(
        ["debug", "--connection"],
        config=cfg,
        env=env,
        include_target_path=False,
    )
    if debug_rc != 0:
        duration_s = round(time.monotonic() - started_at, 3)
        emit_log(
            config=cfg,
            level="ERROR",
            event="connection_check_failed",
            message="PostgreSQL connection check failed",
            extra={"exit_code": debug_rc, "duration_s": duration_s},
        )
        return debug_rc

    if cfg.freshness_enabled:
        freshness_rc = run_dbt_command(
            ["source", "freshness"],
            config=cfg,
            env=env,
            include_target_path=True,
        )
        if freshness_rc != 0:
            duration_s = round(time.monotonic() - started_at, 3)
            freshness_summary = parse_freshness_results(cfg.target_path)
            is_stale_only = (
                freshness_rc == 1
                and freshness_summary["sources_file_present"]
                and freshness_summary["runtime_error_count"] == 0
                and len(freshness_summary["stale_sources"]) > 0
            )
            if is_stale_only:
                emit_log(
                    config=cfg,
                    level="WARNING",
                    event="freshness_guard_failed",
                    message="Source freshness guard not met; skipping dbt build (J+1 catch-up)",
                    extra={
                        "freshness_exit_code": freshness_rc,
                        "duration_s": duration_s,
                        **freshness_summary,
                    },
                )
                return 0

            emit_log(
                config=cfg,
                level="ERROR",
                event="freshness_check_error",
                message="dbt source freshness failed due to execution or configuration error",
                extra={
                    "exit_code": freshness_rc,
                    "duration_s": duration_s,
                    **freshness_summary,
                },
            )
            return freshness_rc

    build_rc = run_dbt_command(
        ["build", "--fail-fast"],
        config=cfg,
        env=env,
        include_target_path=True,
    )
    duration_s = round(time.monotonic() - started_at, 3)
    build_summary = parse_run_results(cfg.target_path)

    if build_rc != 0:
        emit_log(
            config=cfg,
            level="ERROR",
            event="build_failed",
            message="dbt build failed",
            extra={
                "exit_code": build_rc,
                "duration_s": duration_s,
                **build_summary,
            },
        )
        return build_rc

    emit_log(
        config=cfg,
        level="INFO",
        event="build_succeeded",
        message="dbt build succeeded",
        extra={
            "exit_code": 0,
            "duration_s": duration_s,
            **build_summary,
        },
    )
    return 0


def main() -> int:
    return run()


if __name__ == "__main__":
    raise SystemExit(main())
