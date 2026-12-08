from __future__ import annotations

import http.client
import io
import json
import subprocess
import urllib.error
import urllib.request
import urllib.response
from pathlib import Path
from typing import Any, Self
from unittest.mock import MagicMock, patch

import pytest

from scripts import run_dbt


def _make_config(
    tmp_path: Path,
    *,
    freshness_enabled: bool = True,
    loki_logging_enabled: bool = True,
    loki_url: str | None = None,
    loki_bearer_token: str | None = None,
    loki_env: str = "prod",
) -> run_dbt.RunConfig:
    project_dir = tmp_path / "project"
    project_dir.mkdir(exist_ok=True)
    (project_dir / "profiles.yml").write_text("document_ia:\n  target: prod\n", encoding="utf-8")
    return run_dbt.RunConfig(
        project_dir=project_dir,
        profiles_dir=tmp_path / "tmp_dbt",
        target_path=tmp_path / "tmp_target",
        log_path=tmp_path / "tmp_logs",
        dbt_target="prod",
        freshness_enabled=freshness_enabled,
        loki_logging_enabled=loki_logging_enabled,
        loki_url=loki_url,
        loki_bearer_token=loki_bearer_token,
        loki_service_name="dbt-transform",
        loki_env=loki_env,
    )


class _FakeResponse:
    status = 204

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class TestRunConfigFromEnv:
    def test_defaults_loki_logging_disabled_and_uses_app_env_priority(self) -> None:
        cfg = run_dbt.RunConfig.from_env(
            {
                "DBT_TARGET": "prod",
                "APP_ENV": "shared",
                "LOKI_ENV": "ignored-when-app-env-set",
                "LOKI_URL": "https://12345.logs.cockpit.fr-par.scw.cloud/loki/api/v1/push",
            }
        )
        assert cfg.loki_logging_enabled is False
        assert cfg.loki_env == "shared"

    def test_enables_loki_logging_when_explicitly_true(self) -> None:
        cfg = run_dbt.RunConfig.from_env(
            {
                "DBT_TARGET": "prod",
                "APP_ENV": "shared",
                "LOKI_LOGGING_ENABLED": "true",
            }
        )
        assert cfg.loki_logging_enabled is True
        assert cfg.loki_env == "shared"

    def test_repr_hides_loki_bearer_token(self) -> None:
        secret = "loki-bearer-secret-never-in-repr"
        cfg = run_dbt.RunConfig.from_env(
            {
                "LOKI_BEARER_TOKEN": secret,
                "LOKI_LOGGING_ENABLED": "true",
            }
        )
        assert secret not in repr(cfg)

    @pytest.mark.parametrize(
        "bad_target",
        [
            "--vars",
            "-t",
            "prod;rm",
            "prod target",
            "prod/sub",
            "prod.1",
        ],
    )
    def test_rejects_invalid_dbt_target(self, bad_target: str) -> None:
        with pytest.raises(ValueError, match="DBT_TARGET"):
            run_dbt.RunConfig.from_env({"DBT_TARGET": bad_target})


class TestLokiUrlValidation:
    def test_accepts_full_https_push_url(self) -> None:
        url = "https://12345.logs.cockpit.fr-par.scw.cloud/loki/api/v1/push"
        assert run_dbt.validate_and_normalize_loki_url(url) == url

    def test_appends_push_path_when_missing(self) -> None:
        url = "https://12345.logs.cockpit.fr-par.scw.cloud"
        assert (
            run_dbt.validate_and_normalize_loki_url(url)
            == "https://12345.logs.cockpit.fr-par.scw.cloud/loki/api/v1/push"
        )

    def test_appends_push_path_with_trailing_slash(self) -> None:
        url = "https://12345.logs.cockpit.fr-par.scw.cloud/"
        assert (
            run_dbt.validate_and_normalize_loki_url(url)
            == "https://12345.logs.cockpit.fr-par.scw.cloud/loki/api/v1/push"
        )

    def test_appends_push_path_with_prefix(self) -> None:
        url = "https://logs.example.org/cockpit/"
        assert (
            run_dbt.validate_and_normalize_loki_url(url)
            == "https://logs.example.org/cockpit/loki/api/v1/push"
        )

    @pytest.mark.parametrize(
        "bad_url",
        [
            "http://12345.logs.cockpit.fr-par.scw.cloud/loki/api/v1/push",
            "file:///etc/passwd",
            "ftp://example.org/loki/api/v1/push",
            "not-a-url",
            "https://",
            "https://:443/loki/api/v1/push",
            "https://@logs.example.org/loki/api/v1/push",
            "https://user:pass@logs.example.org/loki/api/v1/push",
        ],
    )
    def test_rejects_invalid_or_insecure_urls(self, bad_url: str) -> None:
        with pytest.raises(ValueError):
            run_dbt.validate_and_normalize_loki_url(bad_url)

    @pytest.mark.parametrize(
        "bad_url",
        [
            "https://logs.example.org:abc/loki/api/v1/push",
            "https://logs.example.org:99999/loki/api/v1/push",
            "https://logs.example.org/loki\r\nX-Injected: 1",
            "https://logs.example.org/loki\n/api/v1/push",
            "https://logs.example.org/loki /api/v1/push",
            "https://logs.example.org/loki/api/v1/push?token=abc",
            "https://logs.example.org/loki/api/v1/push#fragment",
        ],
    )
    def test_rejects_invalid_port_and_control_chars_in_loki_url(self, bad_url: str) -> None:
        with pytest.raises(ValueError):
            run_dbt.validate_and_normalize_loki_url(bad_url)


class TestPrepareRuntimeDirs:
    def test_creates_dirs_and_symlinks_profiles(self, tmp_path: Path) -> None:
        cfg = _make_config(tmp_path)
        env = run_dbt.prepare_runtime_dirs(cfg, base_env={})

        assert cfg.profiles_dir.is_dir()
        assert cfg.target_path.is_dir()
        assert cfg.log_path.is_dir()
        dest_profiles = cfg.profiles_dir / "profiles.yml"
        assert dest_profiles.is_symlink()
        assert dest_profiles.resolve() == (cfg.project_dir / "profiles.yml").resolve()
        assert env["DBT_PROFILES_DIR"] == str(cfg.profiles_dir)
        assert env["DBT_TARGET_PATH"] == str(cfg.target_path)
        assert env["DBT_LOG_PATH"] == str(cfg.log_path)
        assert env["DBT_SEND_ANONYMOUS_USAGE_STATS"] == "false"

    def test_falls_back_to_copy_when_symlink_fails(self, tmp_path: Path) -> None:
        cfg = _make_config(tmp_path)
        with patch.object(Path, "symlink_to", side_effect=OSError("symlink unsupported")):
            run_dbt.prepare_runtime_dirs(cfg, base_env={})

        dest_profiles = cfg.profiles_dir / "profiles.yml"
        assert dest_profiles.is_file()
        assert not dest_profiles.is_symlink()
        assert dest_profiles.read_text(encoding="utf-8") == (
            cfg.project_dir / "profiles.yml"
        ).read_text(encoding="utf-8")

    def test_strips_loki_bearer_token_from_dbt_env(self, tmp_path: Path) -> None:
        cfg = _make_config(tmp_path)
        env = run_dbt.prepare_runtime_dirs(
            cfg,
            base_env={
                "DBT_HOST": "localhost",
                "LOKI_BEARER_TOKEN": "secret-loki-token-must-be-stripped",
            },
        )
        assert "LOKI_BEARER_TOKEN" not in env
        assert env["DBT_HOST"] == "localhost"

    def test_symlinks_resolved_path_when_project_dir_is_relative(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project_dir = tmp_path / "rel_project"
        project_dir.mkdir()
        (project_dir / "profiles.yml").write_text("document_ia:\n  target: prod\n", encoding="utf-8")
        monkeypatch.chdir(tmp_path)

        cfg = run_dbt.RunConfig(
            project_dir=Path("rel_project"),
            profiles_dir=tmp_path / "tmp_dbt",
            target_path=tmp_path / "tmp_target",
            log_path=tmp_path / "tmp_logs",
            dbt_target="prod",
            freshness_enabled=True,
            loki_logging_enabled=False,
            loki_url=None,
            loki_bearer_token=None,
            loki_service_name="dbt-transform",
            loki_env="prod",
        )

        run_dbt.prepare_runtime_dirs(cfg, base_env={})
        dest_profiles = cfg.profiles_dir / "profiles.yml"
        assert dest_profiles.is_symlink()
        assert dest_profiles.readlink().is_absolute()
        assert dest_profiles.resolve() == (project_dir / "profiles.yml").resolve()
        assert dest_profiles.read_text(encoding="utf-8") == "document_ia:\n  target: prod\n"


class TestParsers:
    def test_parsers_handle_non_dict_and_malformed_json(self, tmp_path: Path) -> None:
        for raw in ("[]", "null", "{invalid json", '{"results": "not-a-list"}'):
            (tmp_path / "run_results.json").write_text(raw, encoding="utf-8")
            run_summary = run_dbt.parse_run_results(tmp_path)
            assert run_summary == {
                "pass_count": 0,
                "warn_count": 0,
                "error_count": 0,
                "skip_count": 0,
                "failed_nodes": [],
            }

            (tmp_path / "sources.json").write_text(raw, encoding="utf-8")
            freshness_summary = run_dbt.parse_freshness_results(tmp_path)
            assert freshness_summary == {
                "sources_file_present": False,
                "pass_count": 0,
                "warn_count": 0,
                "error_count": 0,
                "runtime_error_count": 0,
                "stale_sources": [],
                "runtime_error_sources": [],
            }

        (tmp_path / "run_results.json").write_text(
            json.dumps(
                {
                    "results": [
                        {"unique_id": "model.document_ia_data.broken", "status": "runtime error"},
                        {"unique_id": "model.document_ia_data.ok", "status": "success"},
                    ]
                }
            ),
            encoding="utf-8",
        )
        run_summary = run_dbt.parse_run_results(tmp_path)
        assert run_summary["pass_count"] == 1
        assert run_summary["error_count"] == 1
        assert run_summary["failed_nodes"] == ["model.document_ia_data.broken"]


class TestPushToLoki:
    def test_skips_push_when_loki_logging_disabled(self, tmp_path: Path) -> None:
        cfg = _make_config(
            tmp_path,
            loki_logging_enabled=False,
            loki_url="https://12345.logs.cockpit.fr-par.scw.cloud/loki/api/v1/push",
            loki_bearer_token="super-secret-token-value",
        )
        with patch("scripts.run_dbt._build_https_opener") as mock_builder:
            ok = run_dbt.push_to_loki(
                config=cfg,
                level="INFO",
                record={"event": "build_succeeded", "message": "ok"},
            )

        assert ok is False
        mock_builder.assert_not_called()

    def test_pushes_with_bearer_header_and_normalized_url(self, tmp_path: Path) -> None:
        cfg = _make_config(
            tmp_path,
            loki_logging_enabled=True,
            loki_url="https://12345.logs.cockpit.fr-par.scw.cloud",
            loki_bearer_token="super-secret-token-value",
            loki_env="shared",
        )
        captured_requests: list[Any] = []
        fake_opener = MagicMock()

        def _fake_open(req: Any, timeout: float = 0.0) -> _FakeResponse:
            captured_requests.append((req, timeout))
            return _FakeResponse()

        fake_opener.open.side_effect = _fake_open

        with patch("scripts.run_dbt._build_https_opener", return_value=fake_opener):
            ok = run_dbt.push_to_loki(
                config=cfg,
                level="INFO",
                record={"event": "build_succeeded", "message": "ok"},
            )

        assert ok is True
        assert len(captured_requests) == 1
        req, timeout = captured_requests[0]
        assert req.full_url == "https://12345.logs.cockpit.fr-par.scw.cloud/loki/api/v1/push"
        assert req.get_header("Authorization") == "Bearer super-secret-token-value"
        assert req.get_header("Content-type") == "application/json"
        assert timeout == run_dbt.LOKI_TIMEOUT_SECONDS
        body = json.loads(req.data.decode("utf-8"))
        assert body["streams"][0]["stream"] == {
            "service": "dbt-transform",
            "level": "info",
            "env": "shared",
        }

    def test_invalid_url_logs_warn_and_does_not_raise(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        cfg = _make_config(
            tmp_path,
            loki_logging_enabled=True,
            loki_url="http://insecure.example.org/loki/api/v1/push",
            loki_bearer_token="secret-token-123",
        )
        ok = run_dbt.push_to_loki(config=cfg, level="INFO", record={"event": "test"})
        assert ok is False
        captured = capsys.readouterr()
        assert "WARN:" in captured.err
        assert "secret-token-123" not in captured.err
        assert "secret-token-123" not in captured.out

    def test_http_error_is_non_blocking_and_never_leaks_token(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        cfg = _make_config(
            tmp_path,
            loki_logging_enabled=True,
            loki_url="https://12345.logs.cockpit.fr-par.scw.cloud/loki/api/v1/push",
            loki_bearer_token="ultra-secret-bearer",
        )
        http_err = urllib.error.HTTPError(
            url=cfg.loki_url or "",
            code=401,
            msg="Unauthorized",
            hdrs=MagicMock(),
            fp=io.BytesIO(b"invalid token"),
        )
        fake_opener = MagicMock()
        fake_opener.open.side_effect = http_err
        with patch("scripts.run_dbt._build_https_opener", return_value=fake_opener):
            ok = run_dbt.push_to_loki(config=cfg, level="ERROR", record={"event": "build_failed"})

        assert ok is False
        captured = capsys.readouterr()
        assert "HTTP status 401" in captured.err
        assert "ultra-secret-bearer" not in captured.err
        assert "ultra-secret-bearer" not in captured.out

    @pytest.mark.parametrize("status_code", [302, 307])
    def test_redirect_is_rejected_and_non_blocking(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        status_code: int,
    ) -> None:
        cfg = _make_config(
            tmp_path,
            loki_logging_enabled=True,
            loki_url="https://12345.logs.cockpit.fr-par.scw.cloud/loki/api/v1/push",
            loki_bearer_token="ultra-secret-redirect-token",
        )
        opener = run_dbt._build_https_opener()
        headers = http.client.HTTPMessage()
        headers["Location"] = "http://169.254.169.254/latest/meta-data/"
        class _RedirectResponse(urllib.response.addinfourl):
            msg: str = "Temporary Redirect"

        redirect_resp = _RedirectResponse(
            io.BytesIO(b""),
            headers,
            cfg.loki_url or "",
            code=status_code,
        )

        with (
            patch.object(urllib.request.HTTPSHandler, "https_open", return_value=redirect_resp) as mock_https,
            patch("scripts.run_dbt._build_https_opener", return_value=opener),
        ):
            ok = run_dbt.push_to_loki(config=cfg, level="INFO", record={"event": "run_started"})

        assert ok is False
        assert mock_https.call_count == 1
        captured = capsys.readouterr()
        assert f"HTTP status {status_code}" in captured.err
        assert "ultra-secret-redirect-token" not in captured.err
        assert "ultra-secret-redirect-token" not in captured.out

    def test_network_error_is_non_blocking(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        cfg = _make_config(
            tmp_path,
            loki_logging_enabled=True,
            loki_url="https://12345.logs.cockpit.fr-par.scw.cloud/loki/api/v1/push",
            loki_bearer_token="ultra-secret-bearer",
        )
        fake_opener = MagicMock()
        fake_opener.open.side_effect = urllib.error.URLError("connection timed out")
        with patch("scripts.run_dbt._build_https_opener", return_value=fake_opener):
            ok = run_dbt.push_to_loki(config=cfg, level="INFO", record={"event": "run_started"})

        assert ok is False
        captured = capsys.readouterr()
        assert "URLError" in captured.err
        assert "ultra-secret-bearer" not in captured.err

    def test_remote_disconnected_is_non_blocking(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        cfg = _make_config(
            tmp_path,
            loki_logging_enabled=True,
            loki_url="https://12345.logs.cockpit.fr-par.scw.cloud/loki/api/v1/push",
            loki_bearer_token="ultra-secret-bearer",
        )
        fake_opener = MagicMock()
        fake_opener.open.side_effect = http.client.RemoteDisconnected("Remote end closed connection")
        with patch("scripts.run_dbt._build_https_opener", return_value=fake_opener):
            ok = run_dbt.push_to_loki(config=cfg, level="INFO", record={"event": "run_started"})

        assert ok is False
        captured = capsys.readouterr()
        assert "RemoteDisconnected" in captured.err
        assert "ultra-secret-bearer" not in captured.err


class TestRunLifecycle:
    def test_full_success_lifecycle(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        cfg = _make_config(tmp_path, freshness_enabled=True, loki_logging_enabled=False)
        commands_run: list[list[str]] = []

        def _fake_run(cmd: list[str], env: dict[str, str], check: bool = False) -> subprocess.CompletedProcess[str]:
            commands_run.append(cmd)
            if "build" in cmd:
                (cfg.target_path / "run_results.json").write_text(
                    json.dumps(
                        {
                            "results": [
                                {"unique_id": "model.document_ia_data.core_executions", "status": "success"},
                                {"unique_id": "test.document_ia_data.not_null_id", "status": "pass"},
                                {"unique_id": "test.document_ia_data.warn_test", "status": "warn"},
                                {"unique_id": "model.document_ia_data.skipped_one", "status": "skipped"},
                            ]
                        }
                    ),
                    encoding="utf-8",
                )
            return subprocess.CompletedProcess(cmd, 0)

        with patch("scripts.run_dbt.subprocess.run", side_effect=_fake_run):
            rc = run_dbt.run(cfg)

        assert rc == 0
        assert len(commands_run) == 3
        assert commands_run[0][:3] == ["dbt", "debug", "--connection"]
        assert commands_run[1][:3] == ["dbt", "source", "freshness"]
        assert commands_run[2][:3] == ["dbt", "build", "--fail-fast"]

        out_lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
        assert out_lines[-1]["event"] == "build_succeeded"
        assert out_lines[-1]["pass_count"] == 2
        assert out_lines[-1]["warn_count"] == 1
        assert out_lines[-1]["error_count"] == 0
        assert out_lines[-1]["skip_count"] == 1
        assert out_lines[-1]["failed_nodes"] == []

    def test_connection_check_failure_stops_immediately(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        cfg = _make_config(tmp_path, freshness_enabled=True, loki_logging_enabled=False)
        commands_run: list[list[str]] = []

        def _fake_run(cmd: list[str], env: dict[str, str], check: bool = False) -> subprocess.CompletedProcess[str]:
            commands_run.append(cmd)
            return subprocess.CompletedProcess(cmd, 1)

        with patch("scripts.run_dbt.subprocess.run", side_effect=_fake_run):
            rc = run_dbt.run(cfg)

        assert rc == 1
        assert len(commands_run) == 1
        out_lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
        assert out_lines[-1]["event"] == "connection_check_failed"
        assert out_lines[-1]["level"] == "ERROR"

    def test_freshness_failure_exits_zero_and_skips_build(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        cfg = _make_config(tmp_path, freshness_enabled=True, loki_logging_enabled=False)
        commands_run: list[list[str]] = []

        def _fake_run(cmd: list[str], env: dict[str, str], check: bool = False) -> subprocess.CompletedProcess[str]:
            commands_run.append(cmd)
            if "freshness" in cmd:
                (cfg.target_path / "sources.json").write_text(
                    json.dumps(
                        {
                            "results": [
                                {
                                    "unique_id": "source.document_ia_data.data_prod.event_store",
                                    "status": "error",
                                },
                                {
                                    "unique_id": "source.document_ia_data.data_staging.event_store",
                                    "status": "warn",
                                },
                            ]
                        }
                    ),
                    encoding="utf-8",
                )
                return subprocess.CompletedProcess(cmd, 1)
            return subprocess.CompletedProcess(cmd, 0)

        with patch("scripts.run_dbt.subprocess.run", side_effect=_fake_run):
            rc = run_dbt.run(cfg)

        assert rc == 0
        assert len(commands_run) == 2
        out_lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
        assert out_lines[-1]["event"] == "freshness_guard_failed"
        assert out_lines[-1]["level"] == "WARNING"
        assert out_lines[-1]["sources_file_present"] is True
        assert out_lines[-1]["stale_sources"] == ["source.document_ia_data.data_prod.event_store"]
        assert out_lines[-1]["runtime_error_count"] == 0
        assert out_lines[-1]["runtime_error_sources"] == []
        assert out_lines[-1]["warn_count"] == 1
        assert out_lines[-1]["error_count"] == 1

    def test_freshness_config_error_exits_nonzero(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        cfg = _make_config(tmp_path, freshness_enabled=True, loki_logging_enabled=False)
        commands_run: list[list[str]] = []

        def _fake_run(cmd: list[str], env: dict[str, str], check: bool = False) -> subprocess.CompletedProcess[str]:
            commands_run.append(cmd)
            if "freshness" in cmd:
                return subprocess.CompletedProcess(cmd, 2)
            return subprocess.CompletedProcess(cmd, 0)

        with patch("scripts.run_dbt.subprocess.run", side_effect=_fake_run):
            rc = run_dbt.run(cfg)

        assert rc == 2
        assert len(commands_run) == 2
        out_lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
        assert out_lines[-1]["event"] == "freshness_check_error"
        assert out_lines[-1]["level"] == "ERROR"
        assert out_lines[-1]["exit_code"] == 2
        assert out_lines[-1]["sources_file_present"] is False

    def test_freshness_runtime_error_exits_nonzero(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        cfg = _make_config(tmp_path, freshness_enabled=True, loki_logging_enabled=False)
        commands_run: list[list[str]] = []

        def _fake_run(cmd: list[str], env: dict[str, str], check: bool = False) -> subprocess.CompletedProcess[str]:
            commands_run.append(cmd)
            if "freshness" in cmd:
                (cfg.target_path / "sources.json").write_text(
                    json.dumps(
                        {
                            "results": [
                                {
                                    "unique_id": "source.document_ia_data.data_prod.event_store",
                                    "status": "runtime error",
                                }
                            ]
                        }
                    ),
                    encoding="utf-8",
                )
                return subprocess.CompletedProcess(cmd, 1)
            return subprocess.CompletedProcess(cmd, 0)

        with patch("scripts.run_dbt.subprocess.run", side_effect=_fake_run):
            rc = run_dbt.run(cfg)

        assert rc == 1
        assert len(commands_run) == 2
        out_lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
        assert out_lines[-1]["event"] == "freshness_check_error"
        assert out_lines[-1]["level"] == "ERROR"
        assert out_lines[-1]["exit_code"] == 1
        assert out_lines[-1]["sources_file_present"] is True
        assert out_lines[-1]["runtime_error_count"] == 1
        assert out_lines[-1]["runtime_error_sources"] == ["source.document_ia_data.data_prod.event_store"]
        assert out_lines[-1]["stale_sources"] == []

    def test_freshness_disabled_skips_source_freshness(self, tmp_path: Path) -> None:
        cfg = _make_config(tmp_path, freshness_enabled=False, loki_logging_enabled=False)
        commands_run: list[list[str]] = []

        def _fake_run(cmd: list[str], env: dict[str, str], check: bool = False) -> subprocess.CompletedProcess[str]:
            commands_run.append(cmd)
            return subprocess.CompletedProcess(cmd, 0)

        with patch("scripts.run_dbt.subprocess.run", side_effect=_fake_run):
            rc = run_dbt.run(cfg)

        assert rc == 0
        assert len(commands_run) == 2
        assert commands_run[0][:3] == ["dbt", "debug", "--connection"]
        assert commands_run[1][:3] == ["dbt", "build", "--fail-fast"]

    def test_build_failure_returns_rc_and_reports_only_unique_ids(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        cfg = _make_config(tmp_path, freshness_enabled=False, loki_logging_enabled=False)

        def _fake_run(cmd: list[str], env: dict[str, str], check: bool = False) -> subprocess.CompletedProcess[str]:
            if "build" in cmd:
                (cfg.target_path / "run_results.json").write_text(
                    json.dumps(
                        {
                            "results": [
                                {
                                    "unique_id": "model.document_ia_data.core_executions",
                                    "status": "error",
                                    "message": "PII_SENSITIVE_BUSINESS_DATA_DO_NOT_LOG",
                                },
                                {
                                    "unique_id": "test.document_ia_data.not_null_core_organizations_id",
                                    "status": "fail",
                                    "message": "row content leak",
                                },
                            ]
                        }
                    ),
                    encoding="utf-8",
                )
                return subprocess.CompletedProcess(cmd, 2)
            return subprocess.CompletedProcess(cmd, 0)

        with patch("scripts.run_dbt.subprocess.run", side_effect=_fake_run):
            rc = run_dbt.run(cfg)

        assert rc == 2
        raw_out = capsys.readouterr().out
        assert "PII_SENSITIVE_BUSINESS_DATA_DO_NOT_LOG" not in raw_out
        assert "row content leak" not in raw_out
        out_lines = [json.loads(line) for line in raw_out.strip().splitlines()]
        assert out_lines[-1]["event"] == "build_failed"
        assert out_lines[-1]["exit_code"] == 2
        assert out_lines[-1]["error_count"] == 2
        assert out_lines[-1]["failed_nodes"] == [
            "model.document_ia_data.core_executions",
            "test.document_ia_data.not_null_core_organizations_id",
        ]

    def test_secrets_never_leak_in_stdout_stderr_or_loki(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        db_secret = "pg-super-secret-password-999"
        loki_secret = "loki-super-secret-token-888"
        monkeypatch.setenv("DBT_PASSWORD", db_secret)
        monkeypatch.setenv("LOKI_BEARER_TOKEN", loki_secret)

        cfg = _make_config(
            tmp_path,
            freshness_enabled=False,
            loki_logging_enabled=True,
            loki_url="https://12345.logs.cockpit.fr-par.scw.cloud/loki/api/v1/push",
            loki_bearer_token=loki_secret,
        )
        sent_bodies: list[str] = []
        fake_opener = MagicMock()

        def _fake_open(req: Any, timeout: float = 0.0) -> _FakeResponse:
            sent_bodies.append(req.data.decode("utf-8"))
            return _FakeResponse()

        fake_opener.open.side_effect = _fake_open

        with (
            patch(
                "scripts.run_dbt.subprocess.run",
                return_value=subprocess.CompletedProcess(["dbt"], 0),
            ),
            patch("scripts.run_dbt._build_https_opener", return_value=fake_opener),
        ):
            rc = run_dbt.run(cfg)

        assert rc == 0
        captured = capsys.readouterr()
        combined = captured.out + captured.err + "".join(sent_bodies)
        assert db_secret not in combined
        assert loki_secret not in combined
