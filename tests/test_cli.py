"""Tests for CLI behavior."""

import io
import os
import signal
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest
import typer

from opencode_framework.agent.registry import DSH_FREEHAND_TOOL_SPEC, OPENCODE_TOOL_SPEC
from opencode_framework.agent.template import read_template_lock
from opencode_framework.cli.app import (
    _build_image,
    _parse_image_name_from_build_json,
    _per_tool_image_tag,
)
from opencode_framework.exceptions import PortAllocationError


@pytest.fixture(autouse=True)
def _no_project_template(monkeypatch):
    """Disable the project-layer machinery for CLI wiring tests.

    The real framework repo (editable install) ships project templates,
    which would make launch's mandatory-project-layer validation and
    reconfigure's template sync fire on the synthetic harnesses these
    tests build. Tests exercising the template machinery monkeypatch
    ``_framework_repo_path`` back to a fixture repo themselves.
    """
    import importlib

    app_module = importlib.import_module("opencode_framework.cli.app")
    monkeypatch.setattr(app_module, "_framework_repo_path", lambda: None)


def run_cli(args: list[str] | None = None) -> subprocess.CompletedProcess:
    """Run the CLI with given arguments."""
    cmd = [sys.executable, "-m", "opencode_framework"]
    if args:
        cmd.extend(args)
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=30,
    )


class TestWarnJsonEnvVars:
    """_warn_json_env_vars warns on OPENCODE_CLI_CONFIG_CONTENT values
    that opencode would silently drop (not a JSON object)."""

    def _app(self):
        import importlib

        return importlib.import_module("opencode_framework.cli.app")

    def test_valid_json_object_is_silent(self, capsys):
        app = self._app()
        app._warn_json_env_vars(
            {"OPENCODE_CLI_CONFIG_CONTENT": '{"mouse":false}'},
            OPENCODE_TOOL_SPEC,
        )
        assert "Warning" not in capsys.readouterr().out

    def test_invalid_json_warns(self, capsys):
        app = self._app()
        app._warn_json_env_vars(
            {"OPENCODE_CLI_CONFIG_CONTENT": '{"mouse":false'},
            OPENCODE_TOOL_SPEC,
        )
        out = capsys.readouterr().out
        assert "OPENCODE_CLI_CONFIG_CONTENT does not parse as a JSON object" in out

    def test_non_object_json_warns(self, capsys):
        app = self._app()
        app._warn_json_env_vars(
            {"OPENCODE_CLI_CONFIG_CONTENT": '"mouse"'},
            OPENCODE_TOOL_SPEC,
        )
        out = capsys.readouterr().out
        assert "does not parse as a JSON object" in out

    def test_unset_is_silent(self, capsys):
        app = self._app()
        app._warn_json_env_vars({}, OPENCODE_TOOL_SPEC)
        assert "Warning" not in capsys.readouterr().out

    def test_non_json_tool_is_silent(self, capsys):
        app = self._app()
        app._warn_json_env_vars({"DSH_HOME": "/x"}, DSH_FREEHAND_TOOL_SPEC)
        assert "Warning" not in capsys.readouterr().out


class TestVersionOutput:
    """Tests for version command output."""

    def test_version_flag_works(self):
        """--version flag should print version info."""
        result = run_cli(["--version"])
        assert result.returncode == 0
        assert "ocframework version:" in result.stdout

    def test_version_short_flag_works(self):
        """-v flag should print version info."""
        result = run_cli(["-v"])
        assert result.returncode == 0
        assert "ocframework version:" in result.stdout

    def test_bare_command_shows_version(self):
        """Running ocframework without args should show version."""
        result = run_cli()
        assert result.returncode == 0
        assert "ocframework version:" in result.stdout

    def test_version_shows_framework_path(self):
        """Version output should show framework repo path."""
        result = run_cli(["--version"])
        assert result.returncode == 0
        assert "framework repo path:" in result.stdout

    def test_version_shows_global_config_detection(self):
        """Version output should show global config detection status."""
        result = run_cli(["--version"])
        assert result.returncode == 0
        assert "global config found:" in result.stdout

    def test_version_shows_global_auth_detection(self):
        """Version output should show global auth.json detection status."""
        result = run_cli(["--version"])
        assert result.returncode == 0
        assert "global auth.json found:" in result.stdout

    def test_version_shows_global_config_path_or_expected(self):
        """Version output should show actual or expected global config path."""
        result = run_cli(["--version"])
        assert result.returncode == 0
        assert (
            "global config path:" in result.stdout
            or "expected global config path:" in result.stdout
        )

    def test_version_shows_global_auth_path_or_expected(self):
        """Version output should show actual or expected global auth.json path."""
        result = run_cli(["--version"])
        assert result.returncode == 0
        assert (
            "global auth.json path:" in result.stdout
            or "expected global auth.json path:" in result.stdout
        )

    def test_version_shows_qwen_settings_detection(self):
        """Version output should show qwen global settings detection status."""
        result = run_cli(["--version"])
        assert result.returncode == 0
        assert "qwen global settings found:" in result.stdout

    def test_version_shows_dsh_freehand_detection(self):
        """Version output should show dsh-freehand settings detection."""
        result = run_cli(["--version"])
        assert result.returncode == 0
        assert "dsh-freehand global settings found:" in result.stdout
        assert "dsh-freehand credentials found:" in result.stdout
        assert (
            "dsh-freehand global settings path:" in result.stdout
            or "expected dsh-freehand global settings path:" in result.stdout
        )
        assert (
            "dsh-freehand credentials path:" in result.stdout
            or "expected dsh-freehand credentials path:" in result.stdout
        )


class TestHelpOutput:
    """Tests for help output."""

    def test_help_flag_works(self):
        """--help should show usage information."""
        result = run_cli(["--help"])
        assert result.returncode == 0
        assert "opencode_framework" in result.stdout or "init" in result.stdout


class TestInitCommand:
    """Tests for init command."""

    def test_init_requires_git_repo(self, tmp_path: Path):
        """init should fail outside a git repo or when preflight fails."""
        result = subprocess.run(
            [sys.executable, "-m", "opencode_framework", "init", "--tool", "opencode"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode != 0
        assert (
            "not inside a Git working tree" in result.stdout
            or "not inside a Git working tree" in result.stderr
            or "Preflight failed" in result.stderr
        )


class TestLaunchCommand:
    """Tests for launch command."""

    def test_launch_requires_git_repo(self, tmp_path: Path):
        """launch should fail outside a git repo."""
        result = subprocess.run(
            [sys.executable, "-m", "opencode_framework", "launch"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode != 0
        assert (
            "not inside a Git working tree" in result.stdout
            or "not inside a Git working tree" in result.stderr
        )

    def test_launch_requires_repo_root(self, tmp_path: Path):
        """launch should fail when not at repo root."""
        subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "Test"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "--allow-empty", "-m", "init"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )

        subdir = tmp_path / "subdir"
        subdir.mkdir()

        result = subprocess.run(
            [sys.executable, "-m", "opencode_framework", "launch"],
            cwd=subdir,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode != 0
        assert (
            "not the repository root" in result.stdout
            or "not the repository root" in result.stderr
        )

    def test_launch_requires_opencode_dir(self, tmp_path: Path):
        """launch should fail when .opencode doesn't exist."""
        subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "Test"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "--allow-empty", "-m", "init"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )

        result = subprocess.run(
            [sys.executable, "-m", "opencode_framework", "launch"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode != 0
        assert ".opencode" in result.stdout or ".opencode" in result.stderr

    def test_launch_requires_devcontainer_json(self, tmp_path: Path):
        """launch should fail when devcontainer.json doesn't exist."""
        subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "Test"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "--allow-empty", "-m", "init"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )

        (tmp_path / ".opencode").mkdir()
        (tmp_path / ".opencode" / ".env").write_text("OCF_AGENT_TOOL=opencode\n")
        # The real framework repo ships an opencode project template, so
        # launch's mandatory-project-layer check fires before the
        # devcontainer.json check this test targets; satisfy it.
        (tmp_path / ".opencode" / ".ocf-template.lock").write_text(
            '{"framework_commit": "0"}\n'
        )

        result = subprocess.run(
            [sys.executable, "-m", "opencode_framework", "launch"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode != 0
        assert (
            "devcontainer.json" in result.stdout or "devcontainer.json" in result.stderr
        )

    def test_launch_requires_env_file(self, tmp_path: Path):
        """launch should fail when .env doesn't exist."""
        subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "Test"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "--allow-empty", "-m", "init"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )

        opencode_dir = tmp_path / ".opencode"
        opencode_dir.mkdir()
        (opencode_dir / "devcontainer.json").write_text("{}")

        result = subprocess.run(
            [sys.executable, "-m", "opencode_framework", "launch"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode != 0
        assert ".env" in result.stdout or ".env" in result.stderr


class TestReconfigure:
    """Tests that ``ocframework reconfigure`` wires into feature management.

    Heavy runtime/docker dependencies are monkeypatched so the wiring can be
    exercised without Docker or the devcontainer CLI.
    """

    def _setup_repo(self, tmp_path: Path) -> Path:
        opencode = tmp_path / ".opencode"
        opencode.mkdir()
        (opencode / "docker-compose.yaml").write_text(
            "services:\n  opencode:\n    container_name: ocf_repo\n"
        )
        (opencode / ".env").write_text("REMOTE_USER=root\nOCF_AGENT_TOOL=opencode\n")
        return opencode

    def _patch_launch_deps(self, monkeypatch, tmp_path: Path, attach_rc=0):
        import importlib

        app_module = importlib.import_module("opencode_framework.cli.app")

        def mock_run(*args, **kw):
            cmd = list(args[0]) if args else args[1].get("args", [])
            result = type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

            if cmd[:2] == ["docker", "attach"]:
                result.returncode = attach_rc
            elif cmd[:2] == ["docker", "compose"]:
                result.returncode = 0

            return result

        monkeypatch.setattr(
            app_module,
            "validate_runtime_context",
            lambda cwd, config_dirname, repo_root=None: (True, ""),
        )
        monkeypatch.setattr(app_module, "get_repo_root", lambda cwd: tmp_path.resolve())
        monkeypatch.setattr(app_module, "load_env_with_overrides", lambda **kw: {})
        monkeypatch.setattr(app_module, "build_docker_env", lambda env, ctx: {})
        monkeypatch.setattr(app_module, "load_image_id", lambda d: None)
        monkeypatch.setattr(
            app_module, "_inspect_image_id", lambda ref, env: "sha256:ok"
        )
        monkeypatch.setattr(app_module, "_build_image", lambda *a, **kw: "sha256:fake")
        monkeypatch.setattr(app_module, "save_image_id", lambda *a, **kw: None)
        monkeypatch.setattr(app_module.subprocess, "run", mock_run)
        monkeypatch.chdir(tmp_path)
        return app_module

    def test_reconfigure_invokes_update_features(self, tmp_path: Path, monkeypatch):
        """reconfigure must call update_features before building."""
        self._setup_repo(tmp_path)
        app_module = self._patch_launch_deps(monkeypatch, tmp_path)

        calls = {}

        def fake_update(
            config_dir, repo_name, agent_tool, docker_caps=False, same=False
        ):
            calls["args"] = (config_dir, repo_name, agent_tool)
            return False

        monkeypatch.setattr(app_module, "update_features", fake_update)

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["reconfigure"])

        assert result.exit_code == 0
        assert "args" in calls
        assert calls["args"][0].name == ".opencode"
        assert calls["args"][1] == tmp_path.name
        assert calls["args"][2] == "opencode"

    def test_reconfigure_same_flag_forwarded(self, tmp_path: Path, monkeypatch):
        """reconfigure --same must reach update_features as same=True."""
        self._setup_repo(tmp_path)
        app_module = self._patch_launch_deps(monkeypatch, tmp_path)

        calls: dict = {}

        def fake_update(
            config_dir, repo_name, agent_tool, docker_caps=False, same=False
        ):
            calls["same"] = same
            return False

        monkeypatch.setattr(app_module, "update_features", fake_update)

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["reconfigure", "--same"])

        assert result.exit_code == 0
        assert calls["same"] is True

    def test_reconfigure_same_skips_tty_tool_prompt(self, tmp_path: Path, monkeypatch):
        """reconfigure --same with several harnesses hard-errors even on
        a TTY — the selection prompt is replaced by the --tool
        remediation, exactly like a redirected stdin."""
        self._setup_repo(tmp_path)
        qwen = tmp_path / ".qwen"
        qwen.mkdir()
        (qwen / "docker-compose.yaml").write_text(
            "services:\n  qwen:\n    container_name: ocf_repo_qwen\n"
        )
        (qwen / ".env").write_text("REMOTE_USER=root\nOCF_AGENT_TOOL=qwen\n")
        app_module = self._patch_launch_deps(monkeypatch, tmp_path)
        monkeypatch.setattr(app_module, "is_interactive", lambda: True)

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["reconfigure", "--same"])

        assert result.exit_code == 1
        assert "multiple framework config directories found" in result.output
        assert "pass --tool (opencode | qwen | dsh-freehand)" in result.output

    def test_reconfigure_builds_and_saves_image_id(self, tmp_path: Path, monkeypatch):
        """reconfigure always rebuilds and persists the image ID."""
        self._setup_repo(tmp_path)
        app_module = self._patch_launch_deps(monkeypatch, tmp_path)
        saved: list = []
        monkeypatch.setattr(app_module, "update_features", lambda *a, **kw: False)
        monkeypatch.setattr(app_module, "_build_image", lambda *a, **kw: "sha256:fresh")
        monkeypatch.setattr(
            app_module, "save_image_id", lambda d, image_id: saved.append(image_id)
        )

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["reconfigure"])

        assert result.exit_code == 0
        assert saved == ["sha256:fresh"]
        assert "Reconfiguration complete!" in result.output
        assert "ocframework launch" in result.output

    def test_reconfigure_never_runs_containers(self, tmp_path: Path, monkeypatch):
        """reconfigure must not invoke docker compose run."""
        self._setup_repo(tmp_path)
        app_module = self._patch_launch_deps(monkeypatch, tmp_path)
        monkeypatch.setattr(app_module, "update_features", lambda *a, **kw: False)

        compose_calls: list = []

        real_run = app_module.subprocess.run

        def recording_run(*args, **kw):
            cmd = list(args[0]) if args else args[1].get("args", [])
            if cmd[:2] == ["docker", "compose"]:
                compose_calls.append(cmd)
            return real_run(*args, **kw)

        monkeypatch.setattr(app_module.subprocess, "run", recording_run)

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["reconfigure"])

        assert result.exit_code == 0
        assert compose_calls == []

    def test_reconfigure_removes_stale_container(self, tmp_path: Path, monkeypatch):
        """After a successful build, the tool's existing container is removed."""
        self._setup_repo(tmp_path)
        app_module = self._patch_launch_deps(monkeypatch, tmp_path)
        monkeypatch.setattr(app_module, "update_features", lambda *a, **kw: False)
        monkeypatch.setattr(
            app_module,
            "_get_container_status",
            lambda name, env: "running",
        )
        removed: list = []
        monkeypatch.setattr(
            app_module,
            "_remove_container",
            lambda name, env: removed.append(name) or True,
        )

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["reconfigure"])

        assert result.exit_code == 0
        assert removed == ["ocf_repo"]
        assert "Removed container 'ocf_repo'" in result.output

    def test_reconfigure_container_removal_failure_is_not_fatal(
        self, tmp_path: Path, monkeypatch
    ):
        """A failed stale-container removal only warns; exit code stays 0."""
        self._setup_repo(tmp_path)
        app_module = self._patch_launch_deps(monkeypatch, tmp_path)
        monkeypatch.setattr(app_module, "update_features", lambda *a, **kw: False)
        monkeypatch.setattr(
            app_module,
            "_get_container_status",
            lambda name, env: "running",
        )
        monkeypatch.setattr(app_module, "_remove_container", lambda name, env: False)

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["reconfigure"])

        assert result.exit_code == 0
        assert "failed to remove container" in result.output
        assert "Reconfiguration complete!" in result.output

    def test_reconfigure_tool_flag_selects_config(self, tmp_path: Path, monkeypatch):
        """--tool selects the config worktree like launch does."""
        qwen = tmp_path / ".qwen"
        qwen.mkdir()
        (qwen / "docker-compose.yaml").write_text(
            "services:\n  qwen:\n    container_name: ocf_repo_qwen\n"
        )
        (qwen / ".env").write_text("REMOTE_USER=root\nOCF_AGENT_TOOL=qwen\n")
        app_module = self._patch_launch_deps(monkeypatch, tmp_path)

        calls = {}

        def fake_update(
            config_dir, repo_name, agent_tool, docker_caps=False, same=False
        ):
            calls["args"] = (config_dir, repo_name, agent_tool)
            return False

        monkeypatch.setattr(app_module, "update_features", fake_update)

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["reconfigure", "--tool", "qwen"])

        assert result.exit_code == 0
        assert calls["args"][0].name == ".qwen"
        assert calls["args"][2] == "qwen"

    def test_reconfigure_skips_build_when_devcontainer_unchanged(
        self, tmp_path: Path, monkeypatch
    ):
        """An unchanged devcontainer.json with a live cached image skips the build."""
        self._setup_repo(tmp_path)
        (tmp_path / ".opencode" / "devcontainer.json").write_text("{}\n")
        app_module = self._patch_launch_deps(monkeypatch, tmp_path)
        monkeypatch.setattr(app_module, "load_image_id", lambda d: "sha256:cached")

        builds: list = []
        monkeypatch.setattr(
            app_module, "_build_image", lambda *a, **kw: builds.append(a) or "sha256:x"
        )
        saved: list = []
        monkeypatch.setattr(
            app_module, "save_image_id", lambda d, image_id: saved.append(image_id)
        )
        monkeypatch.setattr(app_module, "update_features", lambda *a, **kw: False)

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["reconfigure"])

        assert result.exit_code == 0
        assert builds == []
        assert saved == []
        assert "Keeping existing image: sha256:cached" in result.output
        assert "Image kept: sha256:cached" in result.output

    def test_reconfigure_rebuilds_when_devcontainer_changes(
        self, tmp_path: Path, monkeypatch
    ):
        """A devcontainer.json change during the reconcile forces a rebuild."""

        def fake_update(config_dir, *args, **kwargs):
            (config_dir / "devcontainer.json").write_text(
                '{"features": {"ghcr.io/devcontainers/features/python:1": {}}}\n'
            )
            return True

        self._setup_repo(tmp_path)
        (tmp_path / ".opencode" / "devcontainer.json").write_text("{}\n")
        app_module = self._patch_launch_deps(monkeypatch, tmp_path)
        monkeypatch.setattr(app_module, "load_image_id", lambda d: "sha256:cached")
        monkeypatch.setattr(app_module, "update_features", fake_update)

        builds: list = []
        monkeypatch.setattr(
            app_module, "_build_image", lambda *a, **kw: builds.append(1) or "sha256:x"
        )
        saved: list = []
        monkeypatch.setattr(
            app_module, "save_image_id", lambda d, image_id: saved.append(image_id)
        )

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["reconfigure"])

        assert result.exit_code == 0
        assert builds == [1]
        assert saved == ["sha256:x"]
        assert "devcontainer.json changed" in result.output
        assert "Image rebuilt: sha256:x" in result.output

    def test_reconfigure_rebuilds_when_cached_image_missing(
        self, tmp_path: Path, monkeypatch
    ):
        """Unchanged devcontainer.json but no cached image ID: rebuild."""
        self._setup_repo(tmp_path)
        (tmp_path / ".opencode" / "devcontainer.json").write_text("{}\n")
        app_module = self._patch_launch_deps(monkeypatch, tmp_path)

        builds: list = []
        monkeypatch.setattr(
            app_module, "_build_image", lambda *a, **kw: builds.append(1) or "sha256:x"
        )
        monkeypatch.setattr(app_module, "update_features", lambda *a, **kw: False)

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["reconfigure"])

        assert result.exit_code == 0
        assert builds == [1]
        assert "no cached image ID" in result.output

    def test_reconfigure_rebuilds_when_devcontainer_invalid(
        self, tmp_path: Path, monkeypatch
    ):
        """An unparseable devcontainer.json keeps the loud rebuild path."""
        self._setup_repo(tmp_path)
        (tmp_path / ".opencode" / "devcontainer.json").write_text("{not json\n")
        app_module = self._patch_launch_deps(monkeypatch, tmp_path)
        monkeypatch.setattr(app_module, "load_image_id", lambda d: "sha256:cached")

        builds: list = []
        monkeypatch.setattr(
            app_module, "_build_image", lambda *a, **kw: builds.append(1) or "sha256:x"
        )
        monkeypatch.setattr(app_module, "update_features", lambda *a, **kw: False)

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["reconfigure"])

        assert result.exit_code == 0
        assert builds == [1]
        assert "devcontainer.json is invalid" in result.output

    def test_reconfigure_skip_still_removes_stale_container(
        self, tmp_path: Path, monkeypatch
    ):
        """A skipped build must still remove the running container."""
        self._setup_repo(tmp_path)
        (tmp_path / ".opencode" / "devcontainer.json").write_text("{}\n")
        app_module = self._patch_launch_deps(monkeypatch, tmp_path)
        monkeypatch.setattr(app_module, "load_image_id", lambda d: "sha256:cached")
        monkeypatch.setattr(
            app_module,
            "_get_container_status",
            lambda name, env: "running",
        )
        removed: list = []
        monkeypatch.setattr(
            app_module,
            "_remove_container",
            lambda name, env: removed.append(name) or True,
        )
        monkeypatch.setattr(app_module, "update_features", lambda *a, **kw: False)
        monkeypatch.setattr(app_module, "_build_image", lambda *a, **kw: "sha256:x")

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["reconfigure"])

        assert result.exit_code == 0
        assert removed == ["ocf_repo"]
        assert "Image kept" in result.output

    def test_launch_does_not_call_update_features(self, tmp_path: Path, monkeypatch):
        """Plain launch must never trigger the interactive feature prompt."""
        self._setup_repo(tmp_path)
        app_module = self._patch_launch_deps(monkeypatch, tmp_path)
        monkeypatch.setattr(app_module, "load_image_id", lambda d: "sha256:cached")
        monkeypatch.setattr(
            app_module,
            "update_features",
            lambda *a, **kw: (_ for _ in ()).throw(
                AssertionError("should not be called")
            ),
        )

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch"])

        assert result.exit_code == 0

    def test_launch_handles_keyboard_interrupt_in_attach(
        self, tmp_path: Path, monkeypatch
    ):
        """launch must exit silently with code 130 on SIGINT during attach."""
        self._setup_repo(tmp_path)
        attach_rc = 130
        app_module = self._patch_launch_deps(monkeypatch, tmp_path, attach_rc=attach_rc)
        monkeypatch.setattr(app_module, "load_image_id", lambda d: "sha256:cached")
        monkeypatch.setattr(app_module, "get_repo_root", lambda cwd: tmp_path.resolve())

        # Track subprocess calls
        subprocess_calls = []

        def fake_run(*args, **kwargs):
            subprocess_calls.append(("run", args, kwargs))
            cmd = list(args[0]) if args else args[1].get("args", [])
            result = type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

            if cmd[:2] == ["docker", "attach"]:
                result.returncode = attach_rc
            elif cmd[:2] == ["docker", "inspect"] and "--format" in cmd:
                result.stdout = "running"
            elif cmd[:2] == ["docker", "compose"]:
                result.returncode = 0

            return result

        monkeypatch.setattr("subprocess.run", fake_run)

        from typer.testing import CliRunner

        result = CliRunner().invoke(
            app_module.app,
            ["launch", "--serve", "--port", "33050", "--hostname", "0.0.0.0"],
        )

        assert result.exit_code == 130  # Standard SIGINT exit code
        # Only docker invocations count (git worktree queries are internal)
        docker_calls = [c for c in subprocess_calls if c[1][0][0] == "docker"]
        assert len(docker_calls) == 3  # docker inspect, docker port, docker attach

        # Verify attach was called (not docker compose run or cleanup)
        attach_call = docker_calls[2]
        assert "attach" in attach_call[1][0]  # args[0] is the command list


class TestLaunchAttachRemoveFeature:
    """Tests for attach/remove behavior when container already exists."""

    def _setup_repo(self, tmp_path: Path) -> Path:
        opencode = tmp_path / ".opencode"
        opencode.mkdir()
        (opencode / "docker-compose.yaml").write_text(
            "services:\n  opencode:\n    container_name: ocf_repo\n"
        )
        (opencode / ".env").write_text("REMOTE_USER=root\nOCF_AGENT_TOOL=opencode\n")
        return opencode

    def _patch_launch_deps(
        self,
        monkeypatch,
        tmp_path: Path,
        attach_rc=0,
        inspect_status="running",
        port_output="",
    ):
        import importlib

        app_module = importlib.import_module("opencode_framework.cli.app")

        def mock_run(*args, **kw):
            cmd = list(args[0]) if args else args[1].get("args", [])
            result = type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

            if cmd[:2] == ["docker", "inspect"] and "--format" in cmd:
                result.stdout = inspect_status if inspect_status else "running"
            elif cmd[:2] == ["docker", "port"]:
                result.stdout = port_output
            elif cmd[:2] == ["docker", "attach"]:
                result.returncode = attach_rc
            elif cmd[:2] == ["docker", "rm"] and "-f" in cmd:
                result.returncode = 0
            elif cmd[:2] == ["docker", "compose"]:
                result.returncode = 0

            return result

        monkeypatch.setattr(
            app_module,
            "validate_runtime_context",
            lambda cwd, config_dirname, repo_root=None: (True, ""),
        )
        monkeypatch.setattr(app_module, "get_repo_root", lambda cwd: tmp_path.resolve())
        monkeypatch.setattr(app_module, "load_env_with_overrides", lambda **kw: {})
        monkeypatch.setattr(app_module, "build_docker_env", lambda env, ctx: {})
        monkeypatch.setattr(app_module, "load_image_id", lambda d: None)
        monkeypatch.setattr(app_module, "_build_image", lambda *a, **kw: "sha256:fake")
        monkeypatch.setattr(app_module, "save_image_id", lambda *a, **kw: None)
        monkeypatch.setattr(app_module.subprocess, "run", mock_run)
        monkeypatch.chdir(tmp_path)
        return app_module

    def test_launch_attaches_when_running(self, tmp_path: Path, monkeypatch):
        """launch must attach to running container instead of starting new one."""
        self._setup_repo(tmp_path)
        app_module = self._patch_launch_deps(
            monkeypatch, tmp_path, attach_rc=0, inspect_status="running"
        )

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch"])

        assert result.exit_code == 0
        assert "attaching" in result.output.lower()

    def test_launch_attach_failure_prints_force_hint(self, tmp_path: Path, monkeypatch):
        """When attach fails, print error and --force hint."""
        self._setup_repo(tmp_path)
        app_module = self._patch_launch_deps(
            monkeypatch, tmp_path, attach_rc=1, inspect_status="running"
        )

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch"])

        assert result.exit_code == 1
        assert "Failed to attach" in result.output
        assert "--force" in result.output

    def test_launch_attach_interrupted_silent(self, tmp_path: Path, monkeypatch):
        """When attach exits with SIGINT (130), exit silently with code 130."""
        self._setup_repo(tmp_path)
        app_module = self._patch_launch_deps(
            monkeypatch, tmp_path, attach_rc=130, inspect_status="running"
        )

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch"])

        assert result.exit_code == 130
        assert "Failed to attach" not in result.output
        assert "--force" not in result.output

    def test_launch_removes_stopped_container(self, tmp_path: Path, monkeypatch):
        """Stopped container must be removed before starting new one."""
        self._setup_repo(tmp_path)
        app_module = self._patch_launch_deps(
            monkeypatch, tmp_path, attach_rc=125, inspect_status="exited"
        )

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch"])

        assert result.exit_code == 0

    def test_launch_force_removes_running_container(self, tmp_path: Path, monkeypatch):
        """--force must remove running container before starting new one."""
        self._setup_repo(tmp_path)
        app_module = self._patch_launch_deps(
            monkeypatch, tmp_path, attach_rc=0, inspect_status="running"
        )

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch", "--force"])

        assert result.exit_code == 0

    def test_launch_no_container_runs_normally(self, tmp_path: Path, monkeypatch):
        """When no container exists, launch runs normally."""
        self._setup_repo(tmp_path)
        app_module = self._patch_launch_deps(
            monkeypatch, tmp_path, attach_rc=0, inspect_status=None
        )

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch"])

        assert result.exit_code == 0

    def test_launch_force_removes_image_id(self, tmp_path: Path, monkeypatch):
        """--force must delete .image_id and trigger a rebuild."""
        self._setup_repo(tmp_path)
        image_id_path = tmp_path / ".opencode" / "runtime_data" / ".image_id"
        image_id_path.parent.mkdir(parents=True, exist_ok=True)
        image_id_path.write_text("sha256:stale")

        build_calls = []
        app_module = self._patch_launch_deps(
            monkeypatch, tmp_path, attach_rc=0, inspect_status=None
        )
        monkeypatch.setattr(
            app_module,
            "_build_image",
            lambda *a, **kw: build_calls.append(True) or "sha256:new",
        )
        # real load_image_id so it reflects the deleted file
        import opencode_framework.sandbox.runtime as rt_module

        monkeypatch.setattr(app_module, "load_image_id", rt_module.load_image_id)

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch", "--force"])

        assert result.exit_code == 0
        assert not image_id_path.exists()
        assert "Removed cached image ID" in result.output
        assert "Building devcontainer image" in result.output
        assert len(build_calls) == 1

    def test_launch_force_skips_update_features(self, tmp_path: Path, monkeypatch):
        """--force must not invoke the interactive feature reselection prompt."""
        self._setup_repo(tmp_path)
        app_module = self._patch_launch_deps(
            monkeypatch, tmp_path, attach_rc=0, inspect_status=None
        )
        monkeypatch.setattr(
            app_module,
            "update_features",
            lambda *a, **kw: (_ for _ in ()).throw(
                AssertionError("update_features must not be called with --force")
            ),
        )

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch", "--force"])

        assert result.exit_code == 0

    def test_launch_force_removes_devcontainer_lock(self, tmp_path: Path, monkeypatch):
        """--force must delete devcontainer-lock.json before the build.

        While the lock exists, the devcontainer CLI resolves features by
        the locked digests instead of the version tags, so a forced
        rebuild must remove it first.
        """
        self._setup_repo(tmp_path)
        lock_path = tmp_path / ".opencode" / "devcontainer-lock.json"
        lock_path.write_text('{"features": {}}\n')

        lock_state_at_build = {}
        app_module = self._patch_launch_deps(
            monkeypatch, tmp_path, attach_rc=0, inspect_status=None
        )
        monkeypatch.setattr(
            app_module,
            "_build_image",
            lambda *a, **kw: (
                lock_state_at_build.update(exists=lock_path.exists()) or "sha256:new"
            ),
        )

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch", "--force"])

        assert result.exit_code == 0
        assert not lock_path.exists()
        assert lock_state_at_build == {"exists": False}
        assert "Removed devcontainer-lock.json" in result.output

    def test_launch_force_without_lock_proceeds(self, tmp_path: Path, monkeypatch):
        """--force on a harness without a lock file must not fail."""
        self._setup_repo(tmp_path)
        app_module = self._patch_launch_deps(
            monkeypatch, tmp_path, attach_rc=0, inspect_status=None
        )

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch", "--force"])

        assert result.exit_code == 0
        assert "Removed devcontainer-lock.json" not in result.output

    def test_launch_without_force_keeps_devcontainer_lock(
        self, tmp_path: Path, monkeypatch
    ):
        """A plain launch must never touch the lock file."""
        self._setup_repo(tmp_path)
        lock_path = tmp_path / ".opencode" / "devcontainer-lock.json"
        lock_content = '{"features": {}}\n'
        lock_path.write_text(lock_content)

        app_module = self._patch_launch_deps(
            monkeypatch, tmp_path, attach_rc=0, inspect_status=None
        )

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch"])

        assert result.exit_code == 0
        assert lock_path.read_text() == lock_content
        assert "Removed devcontainer-lock.json" not in result.output

    def test_launch_missing_cached_image_rebuilds(self, tmp_path: Path, monkeypatch):
        """A cached image absent from Docker must trigger an automatic rebuild."""
        self._setup_repo(tmp_path)
        image_id_path = tmp_path / ".opencode" / "runtime_data" / ".image_id"
        image_id_path.parent.mkdir(parents=True, exist_ok=True)
        image_id_path.write_text("ocf-myrepo-opencode:latest")

        build_calls = []
        app_module = self._patch_launch_deps(
            monkeypatch, tmp_path, attach_rc=0, inspect_status=None
        )
        monkeypatch.setattr(
            app_module,
            "_inspect_image_id",
            lambda ref, env: None,  # image no longer exists
        )
        # real load/save_image_id so they reflect the seeded stale file
        import opencode_framework.sandbox.runtime as rt_module

        monkeypatch.setattr(app_module, "load_image_id", rt_module.load_image_id)
        monkeypatch.setattr(app_module, "save_image_id", rt_module.save_image_id)
        monkeypatch.setattr(
            app_module,
            "_build_image",
            lambda *a, **kw: build_calls.append(True) or "sha256:new",
        )

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch"])

        assert result.exit_code == 0
        assert "not found in Docker; rebuilding" in result.output
        assert len(build_calls) == 1
        assert image_id_path.read_text() == "sha256:new"

    def test_launch_present_cached_image_skips_build(self, tmp_path: Path, monkeypatch):
        """A cached image that still exists must not trigger a rebuild."""
        self._setup_repo(tmp_path)
        app_module = self._patch_launch_deps(
            monkeypatch, tmp_path, attach_rc=0, inspect_status=None
        )
        monkeypatch.setattr(app_module, "load_image_id", lambda d: "sha256:cached")
        monkeypatch.setattr(
            app_module,
            "_inspect_image_id",
            lambda ref, env: "sha256:cached",
        )
        monkeypatch.setattr(
            app_module,
            "_build_image",
            lambda *a, **kw: (_ for _ in ()).throw(
                AssertionError("must not rebuild when the image exists")
            ),
        )

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch"])

        assert result.exit_code == 0
        assert "Using existing image: sha256:cached" in result.output

    def test_launch_attach_prints_port_mappings(self, tmp_path: Path, monkeypatch):
        """Port mappings must be shown when attaching to a running container."""
        self._setup_repo(tmp_path)
        port_output = "4096/tcp -> 0.0.0.0:4096\n8080/tcp -> 0.0.0.0:8080"
        app_module = self._patch_launch_deps(
            monkeypatch,
            tmp_path,
            attach_rc=0,
            inspect_status="running",
            port_output=port_output,
        )

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch"])

        assert result.exit_code == 0
        assert "Port mappings:" in result.output
        assert "4096/tcp -> 0.0.0.0:4096" in result.output
        assert "8080/tcp -> 0.0.0.0:8080" in result.output

    def test_launch_attach_no_ports_skips_mapping_section(
        self, tmp_path: Path, monkeypatch
    ):
        """No port mapping section when the running container has no published ports."""
        self._setup_repo(tmp_path)
        app_module = self._patch_launch_deps(
            monkeypatch,
            tmp_path,
            attach_rc=0,
            inspect_status="running",
            port_output="",
        )

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch"])

        assert result.exit_code == 0
        assert "Port mappings:" not in result.output
        assert "attaching" in result.output.lower()


class TestLaunchServer:
    """Tests for the --server option of ``ocframework launch``."""

    def _setup_repo(self, tmp_path: Path, ports_block: str = "") -> Path:
        opencode = tmp_path / ".opencode"
        opencode.mkdir()
        compose = "services:\n  opencode:\n    container_name: ocf_repo\n"
        if ports_block:
            compose += ports_block
        (opencode / "docker-compose.yaml").write_text(compose)
        (opencode / ".env").write_text("REMOTE_USER=root\nOCF_AGENT_TOOL=opencode\n")
        return opencode

    def _patch_launch_deps(self, monkeypatch, tmp_path: Path):
        import importlib

        app_module = importlib.import_module("opencode_framework.cli.app")
        captured: list = []

        def mock_run(*args, **kw):
            cmd = list(args[0]) if args else args[1].get("args", [])
            result = type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
            if cmd[:2] == ["docker", "inspect"] and "--format" in cmd:
                result.stdout = ""  # no container
            elif cmd[:2] == ["docker", "compose"] and "run" in cmd:
                captured.append(cmd)
                result.returncode = 0
            return result

        monkeypatch.setattr(
            app_module,
            "validate_runtime_context",
            lambda cwd, config_dirname, repo_root=None: (True, ""),
        )
        monkeypatch.setattr(app_module, "get_repo_root", lambda cwd: tmp_path.resolve())
        monkeypatch.setattr(app_module, "load_env_with_overrides", lambda **kw: {})
        monkeypatch.setattr(app_module, "build_docker_env", lambda env, ctx: {})
        monkeypatch.setattr(app_module, "load_image_id", lambda d: "sha256:cached")
        monkeypatch.setattr(
            app_module, "_inspect_image_id", lambda ref, env: "sha256:ok"
        )
        monkeypatch.setattr(app_module, "_build_image", lambda *a, **kw: "sha256:fake")
        monkeypatch.setattr(app_module, "save_image_id", lambda *a, **kw: None)
        monkeypatch.setattr(app_module.subprocess, "run", mock_run)
        monkeypatch.chdir(tmp_path)
        return app_module, captured

    def test_launch_without_server_uses_opencode_tui(self, tmp_path: Path, monkeypatch):
        """Without --server, launch runs the opencode TUI (no --publish).

        A bare TUI launch appends the spec's tui_args: opencode v2 runs
        --standalone so the sandbox gets a private server that dies with
        the container instead of a shared background service.
        """
        self._setup_repo(tmp_path)
        app_module, captured = self._patch_launch_deps(monkeypatch, tmp_path)

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch"])

        assert result.exit_code == 0
        assert len(captured) == 1
        assert captured[0][-2:] == ["opencode", "--standalone"]
        assert "--publish" not in captured[0]

    def test_launch_with_user_args_skips_tui_args(self, tmp_path: Path, monkeypatch):
        """Args after `--` pass through untouched; no tui_args injection.

        The user may be running a subcommand (serve, run, auth) whose
        flag placement --standalone would corrupt.
        """
        self._setup_repo(tmp_path)
        app_module, captured = self._patch_launch_deps(monkeypatch, tmp_path)

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch", "--", "run", "x"])

        assert result.exit_code == 0
        assert captured[0][-3:] == ["opencode", "run", "x"]
        assert "--standalone" not in captured[0]

    def test_launch_server_bare_picks_free_port(self, tmp_path: Path, monkeypatch):
        """Bare --server picks the first free port and runs opencode serve."""
        self._setup_repo(tmp_path)
        app_module, captured = self._patch_launch_deps(monkeypatch, tmp_path)
        monkeypatch.setattr(
            app_module, "find_free_port", lambda s, e, reserved=None: 4096
        )

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch", "--server"])

        assert result.exit_code == 0
        assert "Auto-assigned server port: 4096" in result.output
        assert len(captured) == 1
        cmd = captured[0]
        assert "--publish" in cmd
        idx = cmd.index("--publish")
        assert cmd[idx + 1] == "4096:4096"
        tail = cmd[-6:]
        assert tail == ["opencode", "serve", "--hostname", "0.0.0.0", "--port", "4096"]

    def test_launch_server_explicit_port_eq(self, tmp_path: Path, monkeypatch):
        """--server=N forces host port N."""
        self._setup_repo(tmp_path)
        app_module, captured = self._patch_launch_deps(monkeypatch, tmp_path)

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch", "--server=5000"])

        assert result.exit_code == 0
        assert len(captured) == 1
        cmd = captured[0]
        idx = cmd.index("--publish")
        assert cmd[idx + 1] == "5000:4096"

    def test_launch_server_explicit_port_space(self, tmp_path: Path, monkeypatch):
        """--server N (space-separated) forces host port N."""
        self._setup_repo(tmp_path)
        app_module, captured = self._patch_launch_deps(monkeypatch, tmp_path)

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch", "--server", "5000"])

        assert result.exit_code == 0
        assert len(captured) == 1
        cmd = captured[0]
        idx = cmd.index("--publish")
        assert cmd[idx + 1] == "5000:4096"

    def test_launch_server_invalid_port_string(self, tmp_path: Path, monkeypatch):
        """--server=notanumber exits 1 with an error message."""
        self._setup_repo(tmp_path)
        app_module, captured = self._patch_launch_deps(monkeypatch, tmp_path)

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch", "--server=notanumber"])

        assert result.exit_code == 1
        assert "invalid --server port" in result.output

    def test_launch_server_out_of_range(self, tmp_path: Path, monkeypatch):
        """--server=99999 exits 1 (port out of range)."""
        self._setup_repo(tmp_path)
        app_module, captured = self._patch_launch_deps(monkeypatch, tmp_path)

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch", "--server=99999"])

        assert result.exit_code == 1

    def test_launch_server_no_free_port(self, tmp_path: Path, monkeypatch):
        """Bare --server exits 1 when no free port is available."""
        self._setup_repo(tmp_path)
        app_module, captured = self._patch_launch_deps(monkeypatch, tmp_path)

        def raise_no_port(s, e, reserved=None):
            raise PortAllocationError(message="no free port", remediation="free some")

        monkeypatch.setattr(app_module, "find_free_port", raise_no_port)

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch", "--server"])

        assert result.exit_code == 1
        assert "free some" in result.output

    def test_launch_server_conflicts_with_pass_through_serve(
        self, tmp_path: Path, monkeypatch
    ):
        """--server conflicts with explicit 'serve' in pass-through args."""
        self._setup_repo(tmp_path)
        app_module, captured = self._patch_launch_deps(monkeypatch, tmp_path)

        from typer.testing import CliRunner

        result = CliRunner().invoke(
            app_module.app, ["launch", "--server", "--", "serve"]
        )

        assert result.exit_code == 1
        assert "conflicts with 'serve'" in result.output

    def test_launch_server_republishes_wizard_ports(self, tmp_path: Path, monkeypatch):
        """--server republishes wizard ports individually instead of --service-ports."""
        self._setup_repo(tmp_path, ports_block="    ports:\n      - 8080:8080\n")
        app_module, captured = self._patch_launch_deps(monkeypatch, tmp_path)

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch", "--server=5000"])

        assert result.exit_code == 0
        assert len(captured) == 1
        cmd = captured[0]
        assert "--service-ports" not in cmd
        publish_pairs = [cmd[i + 1] for i, t in enumerate(cmd) if t == "--publish"]
        assert "8080:8080" in publish_pairs
        assert "5000:4096" in publish_pairs

    def test_launch_server_republishes_wizard_ports_with_protocol(
        self, tmp_path: Path, monkeypatch
    ):
        """--server preserves protocol suffix on republished wizard ports."""
        self._setup_repo(tmp_path, ports_block="    ports:\n      - 8443:443/tcp\n")
        app_module, captured = self._patch_launch_deps(monkeypatch, tmp_path)

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch", "--server=5000"])

        assert result.exit_code == 0
        cmd = captured[0]
        assert "--service-ports" not in cmd
        publish_pairs = [cmd[i + 1] for i, t in enumerate(cmd) if t == "--publish"]
        assert "8443:443/tcp" in publish_pairs
        assert "5000:4096" in publish_pairs

    def test_launch_server_without_wizard_ports_emits_only_server_publish(
        self, tmp_path: Path, monkeypatch
    ):
        """--server with no wizard ports emits only the server --publish."""
        self._setup_repo(tmp_path)
        app_module, captured = self._patch_launch_deps(monkeypatch, tmp_path)

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch", "--server=5000"])

        assert result.exit_code == 0
        cmd = captured[0]
        assert "--service-ports" not in cmd
        publish_pairs = [cmd[i + 1] for i, t in enumerate(cmd) if t == "--publish"]
        assert publish_pairs == ["5000:4096"]

    def test_launch_server_explicit_port_conflicts_with_wizard_port(
        self, tmp_path: Path, monkeypatch
    ):
        """--server=N exits 1 with a clear message when N matches a wizard port."""
        self._setup_repo(tmp_path, ports_block="    ports:\n      - 5000:5000\n")
        app_module, _ = self._patch_launch_deps(monkeypatch, tmp_path)

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch", "--server=5000"])

        assert result.exit_code == 1
        assert "conflicts with a compose port mapping" in result.output

    def test_launch_server_bare_skips_wizard_ports_when_auto_picking(
        self, tmp_path: Path, monkeypatch
    ):
        """Bare --server passes wizard host ports as reserved to find_free_port."""
        self._setup_repo(tmp_path, ports_block="    ports:\n      - 4096:4096\n")
        app_module, captured = self._patch_launch_deps(monkeypatch, tmp_path)

        reserved_received: list = []

        def capture_reserved(s, e, reserved=None):
            reserved_received.extend(reserved or [])
            return 4097

        monkeypatch.setattr(app_module, "find_free_port", capture_reserved)

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch", "--server"])

        assert result.exit_code == 0
        assert 4096 in reserved_received
        cmd = captured[0]
        publish_pairs = [cmd[i + 1] for i, t in enumerate(cmd) if t == "--publish"]
        assert "4097:4096" in publish_pairs

    def test_launch_server_echoes_url(self, tmp_path: Path, monkeypatch):
        """--server echoes the URL where opencode serve will be available."""
        self._setup_repo(tmp_path)
        app_module, captured = self._patch_launch_deps(monkeypatch, tmp_path)

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch", "--server=5000"])

        assert result.exit_code == 0
        assert "http://127.0.0.1:5000" in result.output
        assert "Auto-assigned" not in result.output

    def test_launch_serve_typo_not_matched_as_server(self, tmp_path: Path, monkeypatch):
        """--serve (typo) must not be consumed as --server."""
        self._setup_repo(tmp_path)
        app_module, captured = self._patch_launch_deps(monkeypatch, tmp_path)

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch", "--", "--serve"])

        assert result.exit_code == 0
        assert len(captured) == 1
        # --server not detected → no --publish
        assert "--publish" not in captured[0]
        # --serve leaked to container command as pass-through
        assert "--serve" in captured[0]

    def test_launch_server_port_zero_rejected(self, tmp_path: Path, monkeypatch):
        """--server=0 exits 1 (port 0 not allowed; must echo a real URL)."""
        self._setup_repo(tmp_path)
        app_module, _ = self._patch_launch_deps(monkeypatch, tmp_path)

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch", "--server=0"])

        assert result.exit_code == 1
        assert "invalid --server port" in result.output

    def test_launch_server_tokens_do_not_leak_to_container(
        self, tmp_path: Path, monkeypatch
    ):
        """Consumed --server and its value must not appear in container command."""
        self._setup_repo(tmp_path)
        app_module, captured = self._patch_launch_deps(monkeypatch, tmp_path)

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch", "--server", "5000"])

        assert result.exit_code == 0
        assert len(captured) == 1
        cmd = captured[0]
        opencode_idx = cmd.index("opencode")
        container_cmd = cmd[opencode_idx:]
        assert "--server" not in container_cmd
        assert "5000" not in container_cmd

    def test_launch_server_bare_before_other_flag(self, tmp_path: Path, monkeypatch):
        """--server followed by a non-numeric flag treats --server as bare."""
        self._setup_repo(tmp_path)
        app_module, captured = self._patch_launch_deps(monkeypatch, tmp_path)
        monkeypatch.setattr(
            app_module, "find_free_port", lambda s, e, reserved=None: 4096
        )

        from typer.testing import CliRunner

        result = CliRunner().invoke(
            app_module.app, ["launch", "--server", "--", "--other-flag"]
        )

        assert result.exit_code == 0
        assert len(captured) == 1
        cmd = captured[0]
        idx = cmd.index("--publish")
        assert cmd[idx + 1] == "4096:4096"
        # --other-flag leaks through as pass-through arg
        assert "--other-flag" in cmd


class _InterruptingReader(io.BytesIO):
    """BytesIO whose readline raises KeyboardInterrupt (simulates Ctrl+C)."""

    def readline(self, *args, **kwargs):
        raise KeyboardInterrupt


class _FakeAcpChild:
    """Minimal subprocess.Popen stand-in for ACP launch tests."""

    def __init__(
        self,
        stdout: bytes = b"",
        returncode: int = 0,
        interrupt_on_read: bool = False,
    ):
        if interrupt_on_read:
            self.stdout: io.BytesIO = _InterruptingReader(stdout)
        else:
            self.stdout = io.BytesIO(stdout)
        self._returncode = returncode
        self.terminated = False

    def poll(self):
        return None

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.terminated = True

    def wait(self, timeout=None):
        return self._returncode

    @property
    def returncode(self):
        return self._returncode


class _BlockingAcpStdout:
    """stdout stand-in that blocks on readline until the child is signaled."""

    def __init__(self, done: threading.Event):
        self._done = done

    def readline(self) -> bytes:
        self._done.wait(timeout=10)
        return b""


class _HungAcpChild(_FakeAcpChild):
    """ACP child whose stdout never reaches EOF until it is signaled.

    Simulates a hung ``docker compose run`` client: the ACP pump blocks
    on readline forever unless the watchdog terminates the child.
    """

    def __init__(self):
        super().__init__(stdout=b"", returncode=0)
        self._done = threading.Event()
        self.stdout = _BlockingAcpStdout(self._done)
        self.terminated = False

    def poll(self):
        return None

    def terminate(self):
        self.terminated = True
        self._done.set()

    def kill(self):
        self.terminated = True
        self._done.set()


class TestLaunchAcp:
    """Tests for the --acp option of ``ocframework launch``."""

    def _setup_repo(
        self,
        tmp_path: Path,
        tool: str = "opencode",
        ports_block: str = "",
    ) -> Path:
        dirname = {"dsh-freehand": ".dsh", "qwen": ".qwen"}.get(tool, ".opencode")
        config = tmp_path / dirname
        config.mkdir()
        compose = f"services:\n  {tool}:\n    container_name: ocf_repo\n"
        if ports_block:
            compose += ports_block
        (config / "docker-compose.yaml").write_text(compose)
        (config / ".env").write_text(f"REMOTE_USER=root\nOCF_AGENT_TOOL={tool}\n")
        if tool == "dsh-freehand":
            # External tools carry a mandatory project layer: the lock
            # makes the synthetic harness launchable.
            (config / ".ocf-template.lock").write_text(
                '{"source_commit": "' + "0" * 40 + '"}\n'
            )
        return config

    def _patch_launch_deps(
        self,
        monkeypatch,
        tmp_path: Path,
        tool: str = "opencode",
        child: _FakeAcpChild = None,
        container_status: str = "",
        container_status_sequence: list | None = None,
    ):
        import importlib

        app_module = importlib.import_module("opencode_framework.cli.app")
        captured: list = []
        cleanups: list = []
        redirected: list = []
        popen_envs: list = []
        child = child if child is not None else _FakeAcpChild()
        inspect_calls = {"count": 0}

        def fake_popen(cmd, **kw):
            captured.append(list(cmd))
            popen_envs.append(kw.get("env", {}))
            return child

        def mock_run(*args, **kw):
            cmd = list(args[0]) if args else args[1].get("args", [])
            result = type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
            if cmd[:2] == ["docker", "inspect"] and "--format" in cmd:
                if container_status_sequence is not None:
                    idx = min(
                        inspect_calls["count"], len(container_status_sequence) - 1
                    )
                    inspect_calls["count"] += 1
                    result.stdout = container_status_sequence[idx]
                else:
                    result.stdout = container_status
            return result

        def fake_redirect():
            redirected.append(True)
            return io.BytesIO()

        monkeypatch.setattr(
            app_module,
            "validate_runtime_context",
            lambda cwd, config_dirname, repo_root=None: (True, ""),
        )
        monkeypatch.setattr(app_module, "get_repo_root", lambda cwd: tmp_path.resolve())
        monkeypatch.setattr(
            app_module,
            "load_env_with_overrides",
            lambda **kw: {"OCF_AGENT_TOOL": tool},
        )
        monkeypatch.setattr(app_module, "build_docker_env", lambda env, ctx: {})
        monkeypatch.setattr(app_module, "load_image_id", lambda d: "sha256:cached")
        monkeypatch.setattr(
            app_module, "_inspect_image_id", lambda ref, env: "sha256:ok"
        )
        monkeypatch.setattr(app_module, "_build_image", lambda *a, **kw: "sha256:fake")
        monkeypatch.setattr(app_module, "save_image_id", lambda *a, **kw: None)
        monkeypatch.setattr(app_module.subprocess, "run", mock_run)
        monkeypatch.setattr(app_module.subprocess, "Popen", fake_popen)
        monkeypatch.setattr(app_module, "_acp_redirect_stdout_to_stderr", fake_redirect)
        real_cleanup = app_module._compose_cleanup

        def recording_cleanup(name, compose_path, env, **kw):
            cleanups.append(name)
            real_cleanup(name, compose_path, env, **kw)

        monkeypatch.setattr(app_module, "_compose_cleanup", recording_cleanup)
        monkeypatch.chdir(tmp_path)
        return app_module, captured, cleanups, redirected, popen_envs

    def _invoke(self, app_module, args: list):
        from typer.testing import CliRunner

        return CliRunner().invoke(app_module.app, args)

    def test_acp_command_shape(self, tmp_path: Path, monkeypatch):
        """--acp runs opencode acp with -T, no TTY flags, and no publishing."""
        self._setup_repo(tmp_path)
        app_module, captured, _, redirected, _ = self._patch_launch_deps(
            monkeypatch, tmp_path
        )

        result = self._invoke(app_module, ["launch", "--acp", "zed"])

        assert result.exit_code == 0
        assert redirected == [True]
        assert len(captured) == 1
        cmd = captured[0]
        assert cmd[:6] == ["docker", "compose", "-f", cmd[3], "run", "--rm"]
        assert "-T" in cmd
        name_idx = cmd.index("--name")
        assert cmd[name_idx + 1] == "ocf_repo_zed"
        assert "--service-ports" not in cmd
        assert "--publish" not in cmd
        assert cmd[-2:] == ["opencode", "acp"]

    def test_acp_qwen_command_tail(self, tmp_path: Path, monkeypatch):
        """--acp with qwen appends the qwen --acp flag."""
        self._setup_repo(tmp_path, tool="qwen")
        app_module, captured, _, _, _ = self._patch_launch_deps(
            monkeypatch, tmp_path, tool="qwen"
        )

        result = self._invoke(app_module, ["launch", "--acp", "zed"])

        assert result.exit_code == 0
        assert captured[0][-2:] == ["qwen", "--acp"]

    def test_acp_pass_through_args_reach_container(self, tmp_path: Path, monkeypatch):
        """Args after -- pass through to the ACP agent command."""
        self._setup_repo(tmp_path)
        app_module, captured, _, _, _ = self._patch_launch_deps(monkeypatch, tmp_path)

        result = self._invoke(
            app_module, ["launch", "--acp", "zed", "--", "debug", "config"]
        )

        assert result.exit_code == 0
        assert captured[0][-4:] == ["opencode", "acp", "debug", "config"]

    def test_acp_sets_session_suffix_env(self, tmp_path: Path, monkeypatch):
        """ACP launch exports OCF_SESSION_SUFFIX=_<postfix> to the child."""
        self._setup_repo(tmp_path)
        app_module, _, _, _, popen_envs = self._patch_launch_deps(monkeypatch, tmp_path)

        result = self._invoke(app_module, ["launch", "--acp", "zed"])

        assert result.exit_code == 0
        assert popen_envs
        assert popen_envs[0]["OCF_SESSION_SUFFIX"] == "_zed"

    def test_plain_launch_omits_session_suffix_env(self, tmp_path: Path, monkeypatch):
        """Plain launch strips OCF_SESSION_SUFFIX so shared volumes stay bare."""
        self._setup_repo(tmp_path)
        app_module, captured, _, _, _ = self._patch_launch_deps(monkeypatch, tmp_path)
        run_envs: list = []
        real_mock_run = app_module.subprocess.run

        def recording_run(*args, **kw):
            cmd = list(args[0]) if args else []
            if cmd[:2] == ["docker", "compose"] and "run" in cmd:
                run_envs.append(dict(kw.get("env", {})))
                captured.append(cmd)
            return real_mock_run(*args, **kw)

        monkeypatch.setattr(app_module.subprocess, "run", recording_run)

        result = self._invoke(app_module, ["launch"])

        assert result.exit_code == 0
        assert run_envs
        assert "OCF_SESSION_SUFFIX" not in run_envs[0]

    def test_acp_publishes_wizard_ports_via_service_ports(
        self, tmp_path: Path, monkeypatch
    ):
        """--acp publishes wizard ports via --service-ports like plain mode."""
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("0.0.0.0", 0))
            port = probe.getsockname()[1]
        self._setup_repo(tmp_path, ports_block=f"    ports:\n      - {port}:{port}\n")
        app_module, captured, _, _, _ = self._patch_launch_deps(monkeypatch, tmp_path)

        result = self._invoke(app_module, ["launch", "--acp", "zed"])

        assert result.exit_code == 0
        cmd = captured[0]
        assert "--service-ports" in cmd
        assert "--publish" not in cmd

    def test_acp_fails_fast_when_host_port_taken(self, tmp_path: Path, monkeypatch):
        """--acp exits with remediation when a wizard host port is taken."""
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.bind(("0.0.0.0", 0))
        blocker.listen(1)
        port = blocker.getsockname()[1]
        try:
            self._setup_repo(
                tmp_path, ports_block=f"    ports:\n      - {port}:{port}\n"
            )
            app_module, captured, _, _, _ = self._patch_launch_deps(
                monkeypatch, tmp_path
            )

            result = self._invoke(app_module, ["launch", "--acp", "zed"])
        finally:
            blocker.close()

        assert result.exit_code == 1
        assert captured == []
        assert f"already in use: {port}" in result.output
        assert "reconfigure" in result.output

    def test_acp_exit_code_forwarded(self, tmp_path: Path, monkeypatch):
        """launch exits with the ACP session's exit code."""
        self._setup_repo(tmp_path)
        child = _FakeAcpChild(returncode=7)
        app_module, captured, _, _, _ = self._patch_launch_deps(
            monkeypatch, tmp_path, child=child
        )

        result = self._invoke(app_module, ["launch", "--acp", "zed"])

        assert result.exit_code == 7
        assert len(captured) == 1

    def test_acp_signal_death_maps_to_143(self, tmp_path: Path, monkeypatch):
        """A child killed by SIGTERM (-15) exits 143 and cleans up."""
        self._setup_repo(tmp_path)
        child = _FakeAcpChild(returncode=-15)
        app_module, captured, cleanups, _, _ = self._patch_launch_deps(
            monkeypatch, tmp_path, child=child
        )

        result = self._invoke(app_module, ["launch", "--acp", "zed"])

        assert result.exit_code == 143
        assert cleanups == ["ocf_repo_zed"]
        assert len(captured) == 1

    def test_acp_keyboard_interrupt_terminates_and_cleans_up(
        self, tmp_path: Path, monkeypatch
    ):
        """Ctrl+C during the ACP session terminates the child and exits 130."""
        self._setup_repo(tmp_path)
        child = _FakeAcpChild(interrupt_on_read=True)
        app_module, captured, cleanups, _, _ = self._patch_launch_deps(
            monkeypatch, tmp_path, child=child
        )

        result = self._invoke(app_module, ["launch", "--acp", "zed"])

        assert result.exit_code == 130
        assert child.terminated
        assert cleanups == ["ocf_repo_zed"]
        assert len(captured) == 1

    def test_acp_replaces_running_container(self, tmp_path: Path, monkeypatch):
        """--acp never attaches: existing container is removed for a fresh run."""
        self._setup_repo(tmp_path)
        app_module, captured, cleanups, redirected, _ = self._patch_launch_deps(
            monkeypatch, tmp_path, container_status="running"
        )

        result = self._invoke(app_module, ["launch", "--acp", "zed"])

        assert result.exit_code == 0
        assert redirected == [True]
        assert len(captured) == 1
        assert "Removing existing container 'ocf_repo_zed'" in result.output
        assert "Removed container 'ocf_repo_zed'" in result.output
        assert cleanups == []

    def test_acp_replaces_stopped_container(self, tmp_path: Path, monkeypatch):
        """--acp removes a stopped container too and starts a session."""
        self._setup_repo(tmp_path)
        app_module, captured, _, redirected, _ = self._patch_launch_deps(
            monkeypatch, tmp_path, container_status="exited"
        )

        result = self._invoke(app_module, ["launch", "--acp", "zed"])

        assert result.exit_code == 0
        assert redirected == [True]
        assert len(captured) == 1
        assert "Removing existing container 'ocf_repo_zed'" in result.output

    def test_acp_watchdog_exits_137_when_container_removed(
        self, tmp_path: Path, monkeypatch
    ):
        """External container removal ends a hung ACP session with exit 137."""
        from opencode_framework.sandbox.watchdog import WatchdogConfig

        self._setup_repo(tmp_path)
        child = _HungAcpChild()
        app_module, captured, cleanups, _, _ = self._patch_launch_deps(
            monkeypatch,
            tmp_path,
            child=child,
            # inspect calls: pre-launch check, watchdog arm, watchdog trigger
            container_status_sequence=["running", "running", "removed"],
        )
        real_watchdog = app_module.ContainerExitWatchdog

        def fast_watchdog(**kw):
            return real_watchdog(
                config=WatchdogConfig(
                    poll_interval=0.05, grace_period=0.2, terminate_grace=0.1
                ),
                **kw,
            )

        monkeypatch.setattr(app_module, "ContainerExitWatchdog", fast_watchdog)

        result = self._invoke(app_module, ["launch", "--acp", "zed"])

        assert result.exit_code == 137
        assert child.terminated
        assert cleanups == ["ocf_repo_zed"]
        assert "stopped or removed externally" in result.output
        assert len(captured) == 1

    def test_acp_watchdog_quiet_while_container_running(
        self, tmp_path: Path, monkeypatch
    ):
        """A running container never triggers the watchdog exit path."""
        from opencode_framework.sandbox.watchdog import WatchdogConfig

        self._setup_repo(tmp_path)
        app_module, captured, cleanups, _, _ = self._patch_launch_deps(
            monkeypatch,
            tmp_path,
            container_status_sequence=["running"],
        )
        real_watchdog = app_module.ContainerExitWatchdog

        def fast_watchdog(**kw):
            return real_watchdog(
                config=WatchdogConfig(
                    poll_interval=0.05, grace_period=0.2, terminate_grace=0.1
                ),
                **kw,
            )

        monkeypatch.setattr(app_module, "ContainerExitWatchdog", fast_watchdog)

        result = self._invoke(app_module, ["launch", "--acp", "zed"])

        assert result.exit_code == 0
        assert "stopped or removed externally" not in result.output
        assert cleanups == []
        assert len(captured) == 1

    def test_acp_removal_failure_is_fatal(self, tmp_path: Path, monkeypatch):
        """--acp aborts when the existing container cannot be removed."""
        self._setup_repo(tmp_path)
        app_module, captured, cleanups, _, _ = self._patch_launch_deps(
            monkeypatch, tmp_path, container_status="running"
        )
        monkeypatch.setattr(app_module, "_remove_container", lambda name, env: False)

        result = self._invoke(app_module, ["launch", "--acp", "zed"])

        assert result.exit_code == 1
        assert "failed to remove container 'ocf_repo_zed'" in result.output
        assert "docker rm -f ocf_repo_zed" in result.output
        assert captured == []
        assert cleanups == []

    def test_acp_force_removes_running_container(self, tmp_path: Path, monkeypatch):
        """--acp --force removes the running container and starts a session."""
        self._setup_repo(tmp_path)
        app_module, captured, _, redirected, _ = self._patch_launch_deps(
            monkeypatch, tmp_path, container_status="running"
        )

        result = self._invoke(app_module, ["launch", "--acp", "zed", "--force"])

        assert result.exit_code == 0
        assert redirected == [True]
        assert len(captured) == 1

    def test_acp_requires_postfix(self, tmp_path: Path, monkeypatch):
        """Bare --acp is a usage error: the postfix value is required."""
        self._setup_repo(tmp_path)
        app_module, captured, _, _, _ = self._patch_launch_deps(monkeypatch, tmp_path)

        result = self._invoke(app_module, ["launch", "--acp"])

        assert result.exit_code == 2
        assert "requires an argument" in result.output
        assert captured == []

    def test_acp_rejects_invalid_postfix(self, tmp_path: Path, monkeypatch):
        """A postfix outside the docker name charset is rejected."""
        self._setup_repo(tmp_path)
        app_module, captured, _, _, _ = self._patch_launch_deps(monkeypatch, tmp_path)

        result = self._invoke(app_module, ["launch", "--acp", "bad postfix!"])

        assert result.exit_code == 1
        assert "invalid --acp postfix" in result.output
        assert captured == []

    def test_acp_leading_flag_becomes_invalid_postfix(
        self, tmp_path: Path, monkeypatch
    ):
        """--acp --server: click consumes the flag as the value; rejected."""
        self._setup_repo(tmp_path)
        app_module, captured, _, _, _ = self._patch_launch_deps(monkeypatch, tmp_path)

        result = self._invoke(app_module, ["launch", "--acp", "--server"])

        assert result.exit_code == 1
        assert "invalid --acp postfix" in result.output
        assert captured == []

    def test_acp_requires_container_name_in_compose(self, tmp_path: Path, monkeypatch):
        """ACP needs a deterministic base name: missing container_name is fatal."""
        config = tmp_path / ".opencode"
        config.mkdir()
        (config / "docker-compose.yaml").write_text(
            "services:\n  opencode:\n    image: busybox\n"
        )
        (config / ".env").write_text("REMOTE_USER=root\nOCF_AGENT_TOOL=opencode\n")
        app_module, captured, _, _, _ = self._patch_launch_deps(monkeypatch, tmp_path)

        result = self._invoke(app_module, ["launch", "--acp", "zed"])

        assert result.exit_code == 1
        assert "container_name" in result.output
        assert "init --force" in result.output
        assert captured == []

    def test_acp_supported_for_dsh_freehand(self, tmp_path: Path, monkeypatch):
        """dsh-freehand ACP mode runs the root router command; no
        remediation. The acp subcommand plus the cwd-relative project
        patch is the whole argv (no --profile: root.patch.yml mounts
        the router over the shipped acp profile)."""
        self._setup_repo(tmp_path, tool="dsh-freehand")
        app_module, captured, _, _, _ = self._patch_launch_deps(
            monkeypatch, tmp_path, tool="dsh-freehand"
        )

        result = self._invoke(app_module, ["launch", "--acp", "zed"])

        assert result.exit_code == 0
        assert "does not support ACP mode" not in result.output
        assert captured  # the docker compose run happened
        run_args = captured[0] if isinstance(captured[0], list) else []
        assert "acp" in run_args
        assert ".dsh/root.patch.yml" in run_args
        assert "--profile" not in run_args

    def test_acp_rejects_server_combination(self, tmp_path: Path, monkeypatch):
        """--acp and --server are mutually exclusive."""
        self._setup_repo(tmp_path)
        app_module, captured, _, _, _ = self._patch_launch_deps(monkeypatch, tmp_path)

        result = self._invoke(app_module, ["launch", "--acp", "zed", "--server"])

        assert result.exit_code == 1
        assert "mutually exclusive" in result.output
        assert captured == []

    def test_plain_launch_keyboard_interrupt_cleans_up(
        self, tmp_path: Path, monkeypatch
    ):
        """Regression: plain launch Ctrl+C still cleans up and exits 130."""
        self._setup_repo(tmp_path)
        app_module, captured, cleanups, _, _ = self._patch_launch_deps(
            monkeypatch, tmp_path
        )
        cleanups.clear()  # reuse the recorder, not the Popen path

        def raising_run(*args, **kw):
            cmd = list(args[0]) if args else []
            if cmd[:2] == ["docker", "compose"] and "run" in cmd:
                raise KeyboardInterrupt
            result = type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
            return result

        monkeypatch.setattr(app_module.subprocess, "run", raising_run)

        result = self._invoke(app_module, ["launch"])

        assert result.exit_code == 130
        assert "Interrupted. Cleaning up container..." in result.output
        assert "Cleanup complete." in result.output

    def test_pump_routes_envelope_and_chatter(self):
        """_pump_acp_stdout sends JSON-RPC envelopes to stdout, chatter to stderr."""
        import importlib

        app_module = importlib.import_module("opencode_framework.cli.app")
        child = _FakeAcpChild(
            stdout=(
                b'  {"jsonrpc":"2.0","id":1}\n'
                b"[cost-guard] Active\n"
                b'{"jsonrpc":"2.0","id":2}\n'
            )
        )
        out = io.BytesIO()
        err = io.BytesIO()

        app_module._pump_acp_stdout(child, out, err)

        assert out.getvalue() == (
            b'  {"jsonrpc":"2.0","id":1}\n{"jsonrpc":"2.0","id":2}\n'
        )
        assert err.getvalue() == b"[cost-guard] Active\n"

    def test_session_forwards_exit_code(self, monkeypatch):
        """_run_acp_session exits with the child's return code, no cleanup."""
        import importlib

        app_module = importlib.import_module("opencode_framework.cli.app")
        cleanups: list = []
        monkeypatch.setattr(
            app_module, "_compose_cleanup", lambda *a: cleanups.append(a[0])
        )
        child = _FakeAcpChild(stdout=b'{"jsonrpc":"2.0"}\n', returncode=7)

        with pytest.raises(typer.Exit) as exc_info:
            app_module._run_acp_session(
                child, io.BytesIO(), Path("docker-compose.yaml"), "ocf_repo", {}
            )

        assert exc_info.value.exit_code == 7
        assert cleanups == []
        assert not child.terminated

    def test_session_sigterm_terminates_child(self, monkeypatch):
        """The SIGTERM handler installed by _run_acp_session stops the child."""
        import importlib

        app_module = importlib.import_module("opencode_framework.cli.app")
        terminated: list = []
        cleanups: list = []
        monkeypatch.setattr(
            app_module, "_terminate_acp_child", lambda p: terminated.append(p)
        )
        monkeypatch.setattr(
            app_module, "_compose_cleanup", lambda *a: cleanups.append(a)
        )
        child = _FakeAcpChild()

        def pump_then_sigterm(process, out, err):
            os.kill(os.getpid(), signal.SIGTERM)

        monkeypatch.setattr(app_module, "_pump_acp_stdout", pump_then_sigterm)
        previous = signal.getsignal(signal.SIGTERM)
        try:
            with pytest.raises(typer.Exit) as exc_info:
                app_module._run_acp_session(
                    child, io.BytesIO(), Path("docker-compose.yaml"), "ocf_repo", {}
                )
        finally:
            signal.signal(signal.SIGTERM, previous)

        assert exc_info.value.exit_code == 0
        assert terminated == [child]
        assert cleanups == []

    def test_session_interrupt_cleans_up(self, monkeypatch):
        """A KeyboardInterrupt inside the session exits 130 after cleanup."""
        import importlib

        app_module = importlib.import_module("opencode_framework.cli.app")
        cleanups: list = []
        monkeypatch.setattr(
            app_module, "_compose_cleanup", lambda *a: cleanups.append(a[0])
        )
        child = _FakeAcpChild(interrupt_on_read=True)

        with pytest.raises(typer.Exit) as exc_info:
            app_module._run_acp_session(
                child, io.BytesIO(), Path("docker-compose.yaml"), "ocf_repo", {}
            )

        assert exc_info.value.exit_code == 130
        assert cleanups == ["ocf_repo"]
        assert child.terminated


class TestInitToolOption:
    """Tests for the init --tool option."""

    def test_init_rejects_unknown_tool(self):
        """init --tool bogus exits 1 with remediation before preflight."""
        import importlib

        from typer.testing import CliRunner

        app_module = importlib.import_module("opencode_framework.cli.app")
        result = CliRunner().invoke(app_module.app, ["init", "--tool", "bogus"])

        assert result.exit_code == 1
        assert "Unsupported agent tool" in result.output
        assert "dsh-freehand, opencode, qwen" in result.output
        assert "Preflight" not in result.output


class TestLaunchToolSpec:
    """Tests for per-tool launch behavior driven by OCF_AGENT_TOOL."""

    def _setup_repo(self, tmp_path: Path, service: str = "opencode") -> Path:
        dirname = {"dsh-freehand": ".dsh", "qwen": ".qwen"}.get(service, ".opencode")
        config = tmp_path / dirname
        config.mkdir()
        (config / "docker-compose.yaml").write_text(
            f"services:\n  {service}:\n    container_name: ocf_repo\n"
        )
        (config / ".env").write_text(f"REMOTE_USER=root\nOCF_AGENT_TOOL={service}\n")
        if service == "dsh-freehand":
            (config / ".ocf-template.lock").write_text(
                '{"source_commit": "' + "0" * 40 + '"}\n'
            )
        return config

    def _patch_launch_deps(self, monkeypatch, tmp_path: Path, tool_env=None):
        import importlib

        app_module = importlib.import_module("opencode_framework.cli.app")
        captured: list = []

        def mock_run(*args, **kw):
            cmd = list(args[0]) if args else args[1].get("args", [])
            result = type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
            if cmd[:2] == ["docker", "inspect"] and "--format" in cmd:
                result.stdout = ""  # no container
            elif cmd[:2] == ["docker", "compose"] and "run" in cmd:
                captured.append(cmd)
                result.returncode = 0
            return result

        monkeypatch.setattr(
            app_module,
            "validate_runtime_context",
            lambda cwd, config_dirname, repo_root=None: (True, ""),
        )
        monkeypatch.setattr(app_module, "get_repo_root", lambda cwd: tmp_path.resolve())
        monkeypatch.setattr(
            app_module,
            "load_env_with_overrides",
            lambda **kw: dict(tool_env or {}),
        )
        monkeypatch.setattr(app_module, "build_docker_env", lambda env, ctx: {})
        monkeypatch.setattr(app_module, "load_image_id", lambda d: "sha256:cached")
        monkeypatch.setattr(
            app_module, "_inspect_image_id", lambda ref, env: "sha256:ok"
        )
        monkeypatch.setattr(app_module, "_build_image", lambda *a, **kw: "sha256:fake")
        monkeypatch.setattr(app_module, "save_image_id", lambda *a, **kw: None)
        monkeypatch.setattr(app_module.subprocess, "run", mock_run)
        monkeypatch.chdir(tmp_path)
        return app_module, captured

    @staticmethod
    def _env_pairs(cmd: list) -> list:
        return [cmd[i + 1] for i, t in enumerate(cmd) if t == "--env"]

    def _invoke(self, app_module, args: list):
        from typer.testing import CliRunner

        return CliRunner().invoke(app_module.app, args)

    def test_qwen_tui_uses_qwen_binary(self, tmp_path: Path, monkeypatch):
        """OCF_AGENT_TOOL=qwen runs the qwen binary."""
        self._setup_repo(tmp_path, service="qwen")
        app_module, captured = self._patch_launch_deps(
            monkeypatch, tmp_path, {"OCF_AGENT_TOOL": "qwen"}
        )

        result = self._invoke(app_module, ["launch"])

        assert result.exit_code == 0
        assert len(captured) == 1
        assert captured[0][-1] == "qwen"
        assert "--publish" not in captured[0]

    def test_qwen_server_command_and_port(self, tmp_path: Path, monkeypatch):
        """--server with qwen publishes to 4170 and runs 'qwen serve'."""
        self._setup_repo(tmp_path, service="qwen")
        app_module, captured = self._patch_launch_deps(
            monkeypatch, tmp_path, {"OCF_AGENT_TOOL": "qwen"}
        )

        result = self._invoke(app_module, ["launch", "--server=5000"])

        assert result.exit_code == 0
        cmd = captured[0]
        publish_pairs = [cmd[i + 1] for i, t in enumerate(cmd) if t == "--publish"]
        assert "5000:4170" in publish_pairs
        tail = cmd[-6:]
        assert tail == ["qwen", "serve", "--hostname", "0.0.0.0", "--port", "4170"]

    def test_qwen_server_generates_and_injects_token(self, tmp_path: Path, monkeypatch):
        """qwen --server generates a 64-hex token, injects and echoes it."""
        self._setup_repo(tmp_path, service="qwen")
        app_module, captured = self._patch_launch_deps(
            monkeypatch, tmp_path, {"OCF_AGENT_TOOL": "qwen"}
        )

        result = self._invoke(app_module, ["launch", "--server=5000"])

        assert result.exit_code == 0
        cmd = captured[0]
        token_pairs = [
            p for p in self._env_pairs(cmd) if p.startswith("QWEN_SERVER_TOKEN=")
        ]
        assert len(token_pairs) == 1
        token = token_pairs[0].split("=", 1)[1]
        assert len(token) == 64
        assert all(c in "0123456789abcdef" for c in token)
        assert "Web Shell token (QWEN_SERVER_TOKEN)" in result.output
        # The token must not leak into the container command tail
        container_cmd = cmd[cmd.index("qwen") :]
        assert token not in container_cmd

    def test_opencode_server_generates_no_token(self, tmp_path: Path, monkeypatch):
        """opencode (no token_required) gets no auto-generated password."""
        self._setup_repo(tmp_path)
        app_module, captured = self._patch_launch_deps(monkeypatch, tmp_path)

        result = self._invoke(app_module, ["launch", "--server=5000"])

        assert result.exit_code == 0
        assert not any(
            p.startswith("OPENCODE_SERVER_PASSWORD=")
            for p in self._env_pairs(captured[0])
        )

    def test_user_supplied_token_preserved(self, tmp_path: Path, monkeypatch):
        """A user-provided QWEN_SERVER_TOKEN is used verbatim, not regenerated."""
        self._setup_repo(tmp_path, service="qwen")
        app_module, captured = self._patch_launch_deps(
            monkeypatch,
            tmp_path,
            {"OCF_AGENT_TOOL": "qwen", "QWEN_SERVER_TOKEN": "user-token"},
        )

        result = self._invoke(app_module, ["launch", "--server=5000"])

        assert result.exit_code == 0
        assert "QWEN_SERVER_TOKEN=user-token" in self._env_pairs(captured[0])
        assert "Web Shell token" not in result.output

    def test_invalid_agent_tool_env_exits(self, tmp_path: Path, monkeypatch):
        """A .env contradicting its directory exits 1 with a re-init remediation."""
        self._setup_repo(tmp_path)
        opencode = tmp_path / ".opencode"
        (opencode / ".env").write_text("REMOTE_USER=root\nOCF_AGENT_TOOL=nope\n")
        app_module, captured = self._patch_launch_deps(monkeypatch, tmp_path)

        result = self._invoke(app_module, ["launch"])

        assert result.exit_code == 1
        assert "OCF_AGENT_TOOL='nope'" in result.output
        assert ".opencode/ is the opencode config directory" in result.output
        assert "init --force --tool opencode" in result.output
        assert captured == []

    def test_missing_agent_tool_env_exits(self, tmp_path: Path, monkeypatch):
        """A .env without OCF_AGENT_TOOL exits 1 with a re-init remediation."""
        self._setup_repo(tmp_path)
        opencode = tmp_path / ".opencode"
        (opencode / ".env").write_text("REMOTE_USER=root\n")
        app_module, captured = self._patch_launch_deps(monkeypatch, tmp_path)

        result = self._invoke(app_module, ["launch"])

        assert result.exit_code == 1
        assert "does not set OCF_AGENT_TOOL" in result.output
        assert "init --force --tool opencode" in result.output
        assert captured == []

    def test_global_env_path_follows_opencode_tool(self, tmp_path: Path, monkeypatch):
        """launch loads the global .env from the opencode tool's path."""
        self._setup_repo(tmp_path)
        app_module, _ = self._patch_launch_deps(monkeypatch, tmp_path)
        load_calls: list = []

        def fake_load(**kw):
            load_calls.append(kw)
            return {"REMOTE_USER": "root"}

        monkeypatch.setattr(app_module, "load_env_with_overrides", fake_load)

        result = self._invoke(app_module, ["launch"])

        assert result.exit_code == 0
        assert len(load_calls) == 1
        assert str(load_calls[0]["global_env_path"]).endswith("opencode/.env")

    def test_global_env_path_follows_qwen_tool(self, tmp_path: Path, monkeypatch):
        """launch loads the global .env from the qwen tool's path."""
        self._setup_repo(tmp_path, service="qwen")
        app_module, _ = self._patch_launch_deps(monkeypatch, tmp_path)
        load_calls: list = []

        def fake_load(**kw):
            load_calls.append(kw)
            return {"REMOTE_USER": "root"}

        monkeypatch.setattr(app_module, "load_env_with_overrides", fake_load)

        result = self._invoke(app_module, ["launch"])

        assert result.exit_code == 0
        assert len(load_calls) == 1
        assert str(load_calls[0]["global_env_path"]).endswith(".qwen/.env")

    def test_qwen_server_url_wording(self, tmp_path: Path, monkeypatch):
        """--server with qwen echoes the qwen serve URL."""
        self._setup_repo(tmp_path, service="qwen")
        app_module, captured = self._patch_launch_deps(
            monkeypatch, tmp_path, {"OCF_AGENT_TOOL": "qwen"}
        )

        result = self._invoke(app_module, ["launch", "--server=5000"])

        assert result.exit_code == 0
        assert "qwen serve will be available at http://127.0.0.1:5000" in result.output

    def test_dsh_bare_launch_runs_bare_binary(self, tmp_path: Path, monkeypatch):
        """Plain dsh-freehand launch targets the compose service (the
        tool name); the bare `dsh` binary comes from the entrypoint
        (documented usage-error dead end)."""
        self._setup_repo(tmp_path, service="dsh-freehand")
        app_module, captured = self._patch_launch_deps(
            monkeypatch, tmp_path, {"OCF_AGENT_TOOL": "dsh-freehand"}
        )

        result = self._invoke(app_module, ["launch"])

        assert result.exit_code == 0
        assert len(captured) == 1
        # The service is the tool name, never the binary (compose run
        # resolves the service; the entrypoint supplies `dsh`).
        assert captured[0][-1] == "dsh-freehand"
        assert "--publish" not in captured[0]

    def test_dsh_server_command_and_port(self, tmp_path: Path, monkeypatch):
        """--server with dsh publishes to 3080 and runs the web serve args."""
        self._setup_repo(tmp_path, service="dsh-freehand")
        app_module, captured = self._patch_launch_deps(
            monkeypatch, tmp_path, {"OCF_AGENT_TOOL": "dsh-freehand"}
        )

        result = self._invoke(app_module, ["launch", "--server=5000"])

        assert result.exit_code == 0
        cmd = captured[0]
        publish_pairs = [cmd[i + 1] for i, t in enumerate(cmd) if t == "--publish"]
        assert "5000:3080" in publish_pairs
        tail = cmd[-7:]
        assert tail == [
            "dsh-freehand",
            "web",
            "--patch",
            "/opt/ocframework/config/dsh/web-bind-all.patch.yml",
            "--no-open",
            "--port",
            "3080",
        ]
        # The service is the tool name; the entrypoint supplies `dsh`.

    def test_dsh_server_generates_no_token(self, tmp_path: Path, monkeypatch):
        """dsh manages its own one-time URL token; the framework injects none."""
        self._setup_repo(tmp_path, service="dsh-freehand")
        app_module, captured = self._patch_launch_deps(
            monkeypatch, tmp_path, {"OCF_AGENT_TOOL": "dsh-freehand"}
        )

        result = self._invoke(app_module, ["launch", "--server=5000"])

        assert result.exit_code == 0
        assert "Web Shell token" not in result.output
        assert not any(p.startswith("=") for p in self._env_pairs(captured[0]))

    def test_dsh_server_url_wording(self, tmp_path: Path, monkeypatch):
        """--server with dsh echoes the dsh serve URL."""
        self._setup_repo(tmp_path, service="dsh-freehand")
        app_module, captured = self._patch_launch_deps(
            monkeypatch, tmp_path, {"OCF_AGENT_TOOL": "dsh-freehand"}
        )

        result = self._invoke(app_module, ["launch", "--server=5000"])

        assert result.exit_code == 0
        assert (
            "dsh-freehand serve will be available at http://127.0.0.1:5000"
            in result.output
        )

    def test_global_env_path_follows_dsh_tool(self, tmp_path: Path, monkeypatch):
        """launch loads the global .env from the dsh tool's path."""
        self._setup_repo(tmp_path, service="dsh-freehand")
        app_module, _ = self._patch_launch_deps(monkeypatch, tmp_path)
        load_calls: list = []

        def fake_load(**kw):
            load_calls.append(kw)
            return {"REMOTE_USER": "root"}

        monkeypatch.setattr(app_module, "load_env_with_overrides", fake_load)

        result = self._invoke(app_module, ["launch"])

        assert result.exit_code == 0
        assert len(load_calls) == 1
        assert str(load_calls[0]["global_env_path"]).endswith(".dsh/.env")


class TestLaunchToolSelection:
    """Tests for launch config-directory selection (--tool / auto-detect)."""

    def _make_config(self, tmp_path: Path, tool: str) -> Path:
        dirname = {"dsh-freehand": ".dsh", "qwen": ".qwen"}.get(tool, ".opencode")
        config = tmp_path / dirname
        config.mkdir()
        (config / "docker-compose.yaml").write_text(
            f"services:\n  {tool}:\n    container_name: ocf_repo\n"
        )
        (config / ".env").write_text(f"REMOTE_USER=root\nOCF_AGENT_TOOL={tool}\n")
        if tool == "dsh-freehand":
            # External tools carry a mandatory project layer: the lock
            # makes the synthetic harness launchable.
            (config / ".ocf-template.lock").write_text(
                '{"source_commit": "' + "0" * 40 + '"}\n'
            )
        return config

    def _patch_launch_deps(self, monkeypatch, tmp_path: Path):
        import importlib

        app_module = importlib.import_module("opencode_framework.cli.app")
        captured: list = []

        def mock_run(*args, **kw):
            cmd = list(args[0]) if args else args[1].get("args", [])
            result = type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
            if cmd[:2] == ["docker", "inspect"] and "--format" in cmd:
                result.stdout = ""  # no container
            elif cmd[:2] == ["docker", "compose"] and "run" in cmd:
                captured.append(cmd)
                result.returncode = 0
            return result

        monkeypatch.setattr(
            app_module,
            "validate_runtime_context",
            lambda cwd, config_dirname, repo_root=None: (True, ""),
        )
        monkeypatch.setattr(app_module, "get_repo_root", lambda cwd: tmp_path.resolve())
        monkeypatch.setattr(app_module, "load_env_with_overrides", lambda **kw: {})
        monkeypatch.setattr(app_module, "build_docker_env", lambda env, ctx: {})
        monkeypatch.setattr(app_module, "load_image_id", lambda d: "sha256:cached")
        monkeypatch.setattr(
            app_module, "_inspect_image_id", lambda ref, env: "sha256:ok"
        )
        monkeypatch.setattr(app_module, "_build_image", lambda *a, **kw: "sha256:fake")
        monkeypatch.setattr(app_module, "save_image_id", lambda *a, **kw: None)
        monkeypatch.setattr(app_module.subprocess, "run", mock_run)
        monkeypatch.chdir(tmp_path)
        return app_module, captured

    def _invoke(self, app_module, args: list):
        from typer.testing import CliRunner

        return CliRunner().invoke(app_module.app, args)

    def test_tool_flag_wins_over_auto_detect(self, tmp_path: Path, monkeypatch):
        """--tool qwen selects .qwen/ even when .opencode/ is also valid."""
        self._make_config(tmp_path, "opencode")
        self._make_config(tmp_path, "qwen")
        app_module, captured = self._patch_launch_deps(monkeypatch, tmp_path)

        result = self._invoke(app_module, ["launch", "--tool", "qwen"])

        assert result.exit_code == 0
        assert "Using qwen config at .qwen/" in result.output
        assert captured[0][-1] == "qwen"

    def test_auto_selects_single_valid_config(self, tmp_path: Path, monkeypatch):
        """With only .opencode/ valid, launch auto-selects it without --tool."""
        self._make_config(tmp_path, "opencode")
        app_module, _ = self._patch_launch_deps(monkeypatch, tmp_path)

        result = self._invoke(app_module, ["launch"])

        assert result.exit_code == 0
        assert "Using opencode config at .opencode/" in result.output

    def test_multiple_valid_configs_non_interactive_error(
        self, tmp_path: Path, monkeypatch
    ):
        """Two valid configs without --tool exit 1 in non-interactive mode."""
        self._make_config(tmp_path, "opencode")
        self._make_config(tmp_path, "qwen")
        app_module, captured = self._patch_launch_deps(monkeypatch, tmp_path)

        result = self._invoke(app_module, ["launch"])

        assert result.exit_code == 1
        assert "multiple framework config directories found" in result.output
        assert ".opencode, .qwen" in result.output
        assert "pass --tool (opencode | qwen | dsh-freehand)" in result.output
        assert captured == []

    def test_three_valid_configs_non_interactive_error(
        self, tmp_path: Path, monkeypatch
    ):
        """Three valid configs list every dir in tool-sorted order."""
        self._make_config(tmp_path, "opencode")
        self._make_config(tmp_path, "qwen")
        self._make_config(tmp_path, "dsh-freehand")
        app_module, captured = self._patch_launch_deps(monkeypatch, tmp_path)

        result = self._invoke(app_module, ["launch"])

        assert result.exit_code == 1
        assert ".dsh, .opencode, .qwen" in result.output  # tool-sorted dirnames
        assert "pass --tool (opencode | qwen | dsh-freehand)" in result.output
        assert captured == []

    def test_tool_flag_with_missing_config_errors(self, tmp_path: Path, monkeypatch):
        """--tool qwen without .qwen/ exits 1 with an init remediation."""
        self._make_config(tmp_path, "opencode")
        app_module, captured = self._patch_launch_deps(monkeypatch, tmp_path)

        result = self._invoke(app_module, ["launch", "--tool", "qwen"])

        assert result.exit_code == 1
        assert "no .qwen/ framework config directory" in result.output
        assert "init --tool qwen" in result.output
        assert captured == []

    def test_mismatched_env_tool_never_launched(self, tmp_path: Path, monkeypatch):
        """.opencode/.env naming another tool blocks launch with re-init remediation."""
        self._make_config(tmp_path, "opencode")
        (tmp_path / ".opencode" / ".env").write_text(
            "REMOTE_USER=root\nOCF_AGENT_TOOL=qwen\n"
        )
        app_module, captured = self._patch_launch_deps(monkeypatch, tmp_path)

        result = self._invoke(app_module, ["launch"])

        assert result.exit_code == 1
        assert "OCF_AGENT_TOOL='qwen'" in result.output
        assert ".opencode/ is the opencode config directory" in result.output
        assert "init --force --tool opencode" in result.output
        assert captured == []

    def test_env_override_conflicting_with_tool_flag_warns(
        self, tmp_path: Path, monkeypatch
    ):
        """-e OCF_AGENT_TOOL conflicting with --tool launches but warns."""
        self._make_config(tmp_path, "opencode")
        app_module, captured = self._patch_launch_deps(monkeypatch, tmp_path)

        result = self._invoke(
            app_module, ["launch", "--tool", "opencode", "-e", "OCF_AGENT_TOOL=qwen"]
        )

        assert result.exit_code == 0
        assert "Using opencode config at .opencode/" in result.output
        assert "Warning: OCF_AGENT_TOOL='qwen'" in result.output


class TestLaunchDirtyConfig:
    """Tests for the uncommitted-changes guard on the config worktree."""

    def _make_config(self, tmp_path: Path, tool: str = "opencode") -> Path:
        dirname = {"dsh-freehand": ".dsh", "qwen": ".qwen"}.get(tool, ".opencode")
        config = tmp_path / dirname
        config.mkdir()
        (config / "docker-compose.yaml").write_text(
            f"services:\n  {tool}:\n    container_name: ocf_repo\n"
        )
        (config / ".env").write_text(f"REMOTE_USER=root\nOCF_AGENT_TOOL={tool}\n")
        if tool == "dsh-freehand":
            # External tools carry a mandatory project layer: the lock
            # makes the synthetic harness launchable.
            (config / ".ocf-template.lock").write_text(
                '{"source_commit": "' + "0" * 40 + '"}\n'
            )
        return config

    def _patch_launch_deps(
        self,
        monkeypatch,
        tmp_path: Path,
        dirty_lines: list[str] | None = None,
        worktrees: list[Path] | None = None,
    ):
        import importlib

        app_module = importlib.import_module("opencode_framework.cli.app")
        captured: list = []

        def mock_run(*args, **kw):
            cmd = list(args[0]) if args else args[1].get("args", [])
            result = type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
            if cmd[:2] == ["docker", "inspect"] and "--format" in cmd:
                result.stdout = ""  # no container
            elif cmd[:2] == ["docker", "compose"] and "run" in cmd:
                captured.append(cmd)
                result.returncode = 0
            return result

        monkeypatch.setattr(
            app_module,
            "validate_runtime_context",
            lambda cwd, config_dirname, repo_root=None: (True, ""),
        )
        monkeypatch.setattr(app_module, "get_repo_root", lambda cwd: tmp_path.resolve())
        monkeypatch.setattr(app_module, "load_env_with_overrides", lambda **kw: {})
        monkeypatch.setattr(app_module, "build_docker_env", lambda env, ctx: {})
        monkeypatch.setattr(app_module, "load_image_id", lambda d: "sha256:cached")
        monkeypatch.setattr(
            app_module, "_inspect_image_id", lambda ref, env: "sha256:ok"
        )
        monkeypatch.setattr(app_module, "_build_image", lambda *a, **kw: "sha256:fake")
        monkeypatch.setattr(app_module, "save_image_id", lambda *a, **kw: None)
        monkeypatch.setattr(
            app_module,
            "list_worktrees",
            lambda root: (
                worktrees if worktrees is not None else [tmp_path / ".opencode"]
            ),
        )
        monkeypatch.setattr(
            app_module,
            "uncommitted_changes",
            lambda path: list(dirty_lines or []),
        )
        monkeypatch.setattr(app_module.subprocess, "run", mock_run)
        monkeypatch.chdir(tmp_path)
        return app_module, captured

    def _invoke(self, app_module, args: list):
        from typer.testing import CliRunner

        return CliRunner().invoke(app_module.app, args)

    def test_clean_worktree_launches(self, tmp_path: Path, monkeypatch):
        """A clean registered worktree launches without warnings."""
        self._make_config(tmp_path)
        app_module, captured = self._patch_launch_deps(monkeypatch, tmp_path)

        result = self._invoke(app_module, ["launch"])

        assert result.exit_code == 0
        assert "uncommitted changes" not in result.output
        assert captured

    def test_dirty_worktree_errors(self, tmp_path: Path, monkeypatch):
        """Uncommitted changes hard-error with the file list and remediation."""
        self._make_config(tmp_path)
        app_module, captured = self._patch_launch_deps(
            monkeypatch,
            tmp_path,
            dirty_lines=["M  .env", "?? notes.txt"],
        )

        result = self._invoke(app_module, ["launch"])

        assert result.exit_code == 1
        assert "uncommitted changes in .opencode/ (config worktree)" in result.output
        assert "M  .env" in result.output
        assert "?? notes.txt" in result.output
        assert "--allow-dirty" in result.output
        assert captured == []

    def test_dirty_worktree_truncates_long_listing(self, tmp_path: Path, monkeypatch):
        """More than 20 dirty files collapse into an 'and N more' line."""
        self._make_config(tmp_path)
        lines = [f"??  file_{i}.txt" for i in range(25)]
        app_module, captured = self._patch_launch_deps(
            monkeypatch, tmp_path, dirty_lines=lines
        )

        result = self._invoke(app_module, ["launch"])

        assert result.exit_code == 1
        assert "file_19.txt" in result.output
        assert "file_20.txt" not in result.output
        assert "... and 5 more" in result.output

    def test_allow_dirty_flag_launches_with_warning(self, tmp_path: Path, monkeypatch):
        """--allow-dirty skips the hard error and warns instead."""
        self._make_config(tmp_path)
        app_module, captured = self._patch_launch_deps(
            monkeypatch, tmp_path, dirty_lines=["M  .env"]
        )

        result = self._invoke(app_module, ["launch", "--allow-dirty"])

        assert result.exit_code == 0
        assert "Warning: launching with uncommitted changes in .opencode/" in (
            result.output
        )
        assert "1 file(s)" in result.output
        assert captured

    def test_unregistered_config_dir_skips_check(self, tmp_path: Path, monkeypatch):
        """A config dir outside `git worktree list` bypasses the check."""
        self._make_config(tmp_path)
        app_module, captured = self._patch_launch_deps(
            monkeypatch,
            tmp_path,
            dirty_lines=["M  .env"],
            worktrees=[tmp_path],
        )

        result = self._invoke(app_module, ["launch"])

        assert result.exit_code == 0
        assert "uncommitted changes" not in result.output
        assert captured

    def test_acp_with_dirty_worktree_errors(self, tmp_path: Path, monkeypatch):
        """ACP launches get the same hard error (no prompting on stdio)."""
        self._make_config(tmp_path)
        app_module, captured = self._patch_launch_deps(
            monkeypatch, tmp_path, dirty_lines=["M  .env"]
        )

        result = self._invoke(app_module, ["launch", "--acp", "zed"])

        assert result.exit_code == 1
        assert "uncommitted changes in .opencode/" in result.output
        assert captured == []

    def test_dirty_lock_error_shows_hint(self, tmp_path: Path, monkeypatch):
        """A dirty devcontainer-lock.json gets the build-artifact hint."""
        self._make_config(tmp_path)
        app_module, captured = self._patch_launch_deps(
            monkeypatch,
            tmp_path,
            dirty_lines=[" D devcontainer-lock.json"],
        )

        result = self._invoke(app_module, ["launch"])

        assert result.exit_code == 1
        assert " D devcontainer-lock.json" in result.output
        assert "pins the feature digests" in result.output
        assert "git checkout -- .opencode/devcontainer-lock.json" in result.output
        assert captured == []

    def test_dirty_untracked_lock_shows_hint(self, tmp_path: Path, monkeypatch):
        """An untracked (first-build) lock gets the same hint."""
        self._make_config(tmp_path)
        app_module, captured = self._patch_launch_deps(
            monkeypatch,
            tmp_path,
            dirty_lines=["?? devcontainer-lock.json"],
        )

        result = self._invoke(app_module, ["launch"])

        assert result.exit_code == 1
        assert "?? devcontainer-lock.json" in result.output
        assert "pins the feature digests" in result.output

    def test_dirty_lock_with_other_changes_shows_hint(
        self, tmp_path: Path, monkeypatch
    ):
        """The hint fires alongside unrelated dirty files."""
        self._make_config(tmp_path)
        app_module, captured = self._patch_launch_deps(
            monkeypatch,
            tmp_path,
            dirty_lines=["M  .env", " D devcontainer-lock.json"],
        )

        result = self._invoke(app_module, ["launch"])

        assert result.exit_code == 1
        assert "M  .env" in result.output
        assert "pins the feature digests" in result.output

    def test_dirty_without_lock_no_hint(self, tmp_path: Path, monkeypatch):
        """Dirty files other than the lock do not get the lock hint."""
        self._make_config(tmp_path)
        app_module, captured = self._patch_launch_deps(
            monkeypatch,
            tmp_path,
            dirty_lines=["M  .env", "?? notes.txt"],
        )

        result = self._invoke(app_module, ["launch"])

        assert result.exit_code == 1
        assert "--allow-dirty" in result.output
        assert "pins the feature digests" not in result.output


class TestUsageCommandsHint:
    """Tests for the commit-or-flag hint printed by _echo_usage_commands."""

    def _app_module(self):
        import importlib

        return importlib.import_module("opencode_framework.cli.app")

    def test_hint_printed_when_dirty(self, tmp_path: Path, monkeypatch, capsys):
        """Dirty config worktree gets the commit-or---allow-dirty note."""
        app_module = self._app_module()
        config = tmp_path / ".opencode"
        config.mkdir()
        monkeypatch.setattr(app_module, "uncommitted_changes", lambda path: ["M  .env"])

        app_module._echo_usage_commands("opencode", config)

        out = capsys.readouterr().out
        assert "uncommitted changes in .opencode/" in out
        assert "--allow-dirty" in out

    def test_hint_absent_when_clean(self, tmp_path: Path, monkeypatch, capsys):
        """A clean worktree prints commands only, no note."""
        app_module = self._app_module()
        config = tmp_path / ".opencode"
        config.mkdir()
        monkeypatch.setattr(app_module, "uncommitted_changes", lambda path: [])

        app_module._echo_usage_commands("opencode", config)

        out = capsys.readouterr().out
        assert "Launch:" in out
        assert "uncommitted changes" not in out

    def test_hint_absent_without_config_dir(self, capsys):
        """No config_dir given (None) prints no note."""
        app_module = self._app_module()

        app_module._echo_usage_commands("opencode")

        out = capsys.readouterr().out
        assert "Launch:" in out
        assert "uncommitted changes" not in out

    def test_ssh_agent_command_printed(self, tmp_path, monkeypatch, capsys):
        """The configuration result always shows the stable-path
        ssh-agent start command (launch env override honored)."""
        app_module = self._app_module()

        app_module._echo_usage_commands(
            "opencode", env={"OCF_SSH_AGENT_DIR": str(tmp_path / "custom")}
        )

        out = capsys.readouterr().out
        assert "SSH agent:" in out
        socket_path = tmp_path / "custom" / "ssh-auth.sock"
        # Idempotent script: export, reuse-or-replace, load keys.
        assert f"export SSH_AUTH_SOCK={socket_path}" in out
        assert "ssh-add -l >/dev/null 2>&1; [ $? -eq 2 ]" in out
        assert 'eval "$(rm -f "$SSH_AUTH_SOCK"; ssh-agent -a "$SSH_AUTH_SOCK")"' in out
        assert "\n               ssh-add" in out
        assert "without a restart" in out
        # Stop hint
        assert f"Stop agent:  SSH_AUTH_SOCK={socket_path} ssh-agent -k" in out

    def test_ssh_agent_command_defaults_to_fixed_home_path(
        self, tmp_path, monkeypatch, capsys
    ):
        """Without the .env key the script names the fixed default
        path (~/.ocframework/ssh-agent)."""
        app_module = self._app_module()
        monkeypatch.setattr(
            "opencode_framework.sandbox.runtime.get_local_home",
            lambda: tmp_path,
        )

        app_module._echo_usage_commands("opencode")

        out = capsys.readouterr().out
        assert (
            f"export SSH_AUTH_SOCK="
            f"{tmp_path / '.ocframework' / 'ssh-agent' / 'ssh-auth.sock'}" in out
        )

    def test_ssh_agent_command_uses_launch_env_override(
        self, tmp_path, monkeypatch, capsys
    ):
        app_module = self._app_module()
        monkeypatch.setenv("OCF_SSH_AGENT_DIR", str(tmp_path / "process"))

        app_module._echo_usage_commands(
            "opencode", env={"OCF_SSH_AGENT_DIR": str(tmp_path / "launch")}
        )

        out = capsys.readouterr().out
        assert f"export SSH_AUTH_SOCK={tmp_path / 'launch' / 'ssh-auth.sock'}" in out


class _FakeProcess:
    """Minimal subprocess.Popen stand-in for devcontainer commands."""

    def __init__(self, lines, returncode=0):
        self.stdout = lines
        self.returncode = returncode

    def wait(self):
        return self.returncode


class TestPerToolImageTag:
    """Tests for per-tool image tag construction."""

    @pytest.mark.parametrize("tool", ["opencode", "qwen", "dsh-freehand"])
    def test_tag_format(self, tool):
        assert _per_tool_image_tag("myrepo", tool) == f"ocf-myrepo-{tool}:latest"

    def test_tags_differ_per_tool(self):
        assert _per_tool_image_tag("myrepo", "opencode") != _per_tool_image_tag(
            "myrepo", "qwen"
        )

    @pytest.mark.parametrize(
        "raw,slug",
        [
            ("myrepo", "myrepo"),
            ("My.Repo_1", "my.repo_1"),
            ("My Repo!", "my-repo"),
            ("-leading_trailing-", "leading_trailing"),
            ("...", "repo"),
        ],
    )
    def test_slugification(self, raw, slug):
        assert _per_tool_image_tag(raw, "opencode") == f"ocf-{slug}-opencode:latest"


class TestParseImageNameFromBuildJson:
    """Tests for imageName parsing from devcontainer build output."""

    def test_parses_list_image_name(self):
        output = '{"outcome":"success","imageName":["ocf-x-opencode:latest"]}\n'
        assert _parse_image_name_from_build_json(output) == "ocf-x-opencode:latest"

    def test_parses_string_image_name(self):
        output = '{"outcome":"success","imageName":"vsc-x"}\n'
        assert _parse_image_name_from_build_json(output) == "vsc-x"

    def test_ignores_failure_outcome_and_garbage(self):
        output = 'some log line\n{"outcome":"error","imageName":["x"]}\n'
        assert _parse_image_name_from_build_json(output) is None

    def test_ignores_missing_image_name(self):
        output = '{"outcome":"success"}\n'
        assert _parse_image_name_from_build_json(output) is None


class TestGetContainerState:
    """Tests for _get_container_state removal/status/failure distinction."""

    def _patch_docker(
        self,
        monkeypatch,
        returncode: int = 0,
        stdout: str = "",
        stderr: str = "",
    ):
        import importlib

        app_module = importlib.import_module("opencode_framework.cli.app")
        calls: list = []

        def fake_docker(args, env=None, timeout=30):
            calls.append((list(args), timeout))
            return subprocess.CompletedProcess(args, returncode, stdout, stderr)

        monkeypatch.setattr(app_module, "_docker", fake_docker)
        return app_module, calls

    def test_returns_removed_on_no_such_container(self, monkeypatch):
        app_module, calls = self._patch_docker(
            monkeypatch, returncode=1, stderr="Error: No such container: ocf_x"
        )
        assert app_module._get_container_state("ocf_x", {}) == "removed"
        assert calls[0][1] == 5

    def test_returns_removed_on_no_such_object(self, monkeypatch):
        app_module, _ = self._patch_docker(
            monkeypatch,
            returncode=1,
            stderr="Error response from daemon: No such object: ocf_x",
        )
        assert app_module._get_container_state("ocf_x", {}) == "removed"

    def test_returns_status_when_container_exists(self, monkeypatch):
        app_module, _ = self._patch_docker(monkeypatch, stdout="running\n")
        assert app_module._get_container_state("ocf_x", {}) == "running"

    def test_returns_none_on_daemon_error(self, monkeypatch):
        app_module, _ = self._patch_docker(
            monkeypatch,
            returncode=1,
            stderr="Cannot connect to the Docker daemon at unix:///x.sock",
        )
        assert app_module._get_container_state("ocf_x", {}) is None

    def test_returns_none_when_docker_unavailable(self, monkeypatch):
        import importlib

        app_module = importlib.import_module("opencode_framework.cli.app")
        monkeypatch.setattr(app_module, "_docker", lambda *a, **kw: None)
        assert app_module._get_container_state("ocf_x", {}) is None


class TestBuildImageTwoStep:
    """Tests for the up → build --image-name flow in _build_image."""

    def _patch_subprocess(
        self,
        monkeypatch,
        tmp_path: Path,
        tool: str = "opencode",
        old_id=None,
        new_id="sha256:new",
        build_rc=0,
    ):
        """Fake Popen (devcontainer) and run (docker) for _build_image."""
        import importlib

        app_module = importlib.import_module("opencode_framework.cli.app")

        commands: list = []
        rmi_calls: list = []
        expected_tag = _per_tool_image_tag(tmp_path.name, tool)

        def fake_popen(cmd, **kw):
            commands.append(list(cmd))
            if "up" in cmd:
                lines = ['{"outcome":"success","containerId":"c1"}\n']
            else:
                lines = [f'{{"outcome":"success","imageName":["{expected_tag}"]}}\n']
            return _FakeProcess(lines, returncode=build_rc if "build" in cmd else 0)

        def fake_run(cmd, **kw):
            cmd = list(cmd)
            result = type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
            if cmd[:2] == ["docker", "inspect"] and "--format={{.Config.Image}}" in cmd:
                result.stdout = "vsc-old-image\n"
            elif cmd[:2] == ["docker", "images"] and "--filter" in cmd:
                result.stdout = f"{old_id}\n" if old_id else ""
            elif cmd[:3] == ["docker", "image", "inspect"] and "{{.Id}}" in cmd:
                result.stdout = f"{new_id}\n"
            elif cmd[:2] == ["docker", "rmi"]:
                rmi_calls.append(cmd)
            return result

        monkeypatch.setattr(app_module.subprocess, "Popen", fake_popen)
        monkeypatch.setattr(app_module.subprocess, "run", fake_run)
        return app_module, commands, rmi_calls, expected_tag

    def _make_config(self, tmp_path: Path, tool: str) -> Path:
        config_dir = tmp_path / ("." + tool)
        config_dir.mkdir()
        (config_dir / "devcontainer.json").write_text("{}")
        return config_dir

    def test_up_then_build_with_per_tool_tag(self, tmp_path: Path, monkeypatch):
        """_build_image runs `up` first, then `build` with the per-tool tag."""
        tool = "opencode"
        config_dir = self._make_config(tmp_path, tool)
        app_module, commands, _, expected_tag = self._patch_subprocess(
            monkeypatch, tmp_path, tool=tool
        )

        tag = _build_image(config_dir, tmp_path, {}, tool)

        assert commands[0][:2] == ["devcontainer", "up"]
        assert commands[1][:2] == ["devcontainer", "build"]
        assert "--image-name" in commands[1]
        assert commands[1][commands[1].index("--image-name") + 1] == expected_tag
        assert tag == expected_tag

    @pytest.mark.parametrize("tool", ["opencode", "qwen", "dsh-freehand"])
    def test_tag_is_per_tool(self, tmp_path: Path, monkeypatch, tool):
        """The applied tag carries the tool name."""
        config_dir = self._make_config(tmp_path, tool)
        self._patch_subprocess(monkeypatch, tmp_path, tool=tool)

        tag = _build_image(config_dir, tmp_path, {}, tool)

        assert tag == f"ocf-{tmp_path.name}-{tool}:latest"

    def test_previous_image_removed_when_changed(self, tmp_path: Path, monkeypatch):
        """A previous image behind the tag is removed after the tag moves."""
        config_dir = self._make_config(tmp_path, "opencode")
        _, _, rmi_calls, _ = self._patch_subprocess(
            monkeypatch, tmp_path, old_id="sha256:old", new_id="sha256:new"
        )

        _build_image(config_dir, tmp_path, {}, "opencode")

        assert rmi_calls == [["docker", "rmi", "sha256:old"]]

    def test_same_image_not_removed(self, tmp_path: Path, monkeypatch):
        """Cache replay producing the same image triggers no cleanup."""
        config_dir = self._make_config(tmp_path, "opencode")
        _, _, rmi_calls, _ = self._patch_subprocess(
            monkeypatch, tmp_path, old_id="sha256:same", new_id="sha256:same"
        )

        _build_image(config_dir, tmp_path, {}, "opencode")

        assert rmi_calls == []

    def test_first_build_no_cleanup(self, tmp_path: Path, monkeypatch):
        """No previous tag → nothing to clean up."""
        config_dir = self._make_config(tmp_path, "opencode")
        _, _, rmi_calls, _ = self._patch_subprocess(
            monkeypatch, tmp_path, old_id=None, new_id="sha256:new"
        )

        _build_image(config_dir, tmp_path, {}, "opencode")

        assert rmi_calls == []

    def test_tag_step_failure_exits(self, tmp_path: Path, monkeypatch):
        """A failing `devcontainer build` step exits with code 1."""
        config_dir = self._make_config(tmp_path, "opencode")
        self._patch_subprocess(monkeypatch, tmp_path, build_rc=1)

        with pytest.raises(typer.Exit) as exc_info:
            _build_image(config_dir, tmp_path, {}, "opencode")

        assert exc_info.value.exit_code == 1


class TestLaunchBuildImageToolArg:
    """launch passes the selected tool name to _build_image."""

    def test_build_image_receives_tool_name(self, tmp_path: Path, monkeypatch):
        import importlib

        app_module = importlib.import_module("opencode_framework.cli.app")

        opencode = tmp_path / ".opencode"
        opencode.mkdir()
        (opencode / "docker-compose.yaml").write_text(
            "services:\n  opencode:\n    container_name: ocf_repo\n"
        )
        (opencode / ".env").write_text("REMOTE_USER=root\nOCF_AGENT_TOOL=opencode\n")

        build_args: list = []

        def fake_build(config_dir, repo_root, subprocess_env, agent_tool):
            build_args.append(agent_tool)
            return "sha256:fake"

        def mock_run(*args, **kw):
            result = type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
            return result

        monkeypatch.setattr(
            app_module,
            "validate_runtime_context",
            lambda cwd, config_dirname, repo_root=None: (True, ""),
        )
        monkeypatch.setattr(app_module, "get_repo_root", lambda cwd: tmp_path.resolve())
        monkeypatch.setattr(app_module, "load_env_with_overrides", lambda **kw: {})
        monkeypatch.setattr(app_module, "build_docker_env", lambda env, ctx: {})
        monkeypatch.setattr(app_module, "load_image_id", lambda d: None)
        monkeypatch.setattr(app_module, "_build_image", fake_build)
        monkeypatch.setattr(app_module, "save_image_id", lambda *a, **kw: None)
        monkeypatch.setattr(app_module.subprocess, "run", mock_run)
        monkeypatch.chdir(tmp_path)

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch"])

        assert result.exit_code == 0
        assert build_args == ["opencode"]


class TestLaunchRepoRootComputation:
    """OCF_LOCAL_REPO_ROOT derives from OCF_LOCAL_PROJECTS_DIR + repo name."""

    @staticmethod
    def _setup_repo(tmp_path: Path, projects_dir: Path) -> Path:
        """Create a fake repo under projects_dir with a minimal harness."""
        repo_root = projects_dir / "myrepo"
        opencode = repo_root / ".opencode"
        opencode.mkdir(parents=True)
        (opencode / "docker-compose.yaml").write_text(
            "services:\n  opencode:\n    container_name: ocf_repo\n"
        )
        (opencode / ".env").write_text("REMOTE_USER=root\nOCF_AGENT_TOOL=opencode\n")
        return repo_root

    def _invoke_launch(self, monkeypatch, app_module, repo_root: Path, final_env):
        """Mock the launch pipeline and run CLI launch from repo_root."""
        captured: dict = {}

        def fake_build(config_dir, repo_root, subprocess_env, agent_tool):
            captured.update(subprocess_env)
            return "sha256:fake"

        def mock_run(*args, **kw):
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

        monkeypatch.setattr(
            app_module,
            "validate_runtime_context",
            lambda cwd, config_dirname, repo_root=None: (True, ""),
        )
        monkeypatch.setattr(
            app_module, "get_repo_root", lambda cwd: repo_root.resolve()
        )
        monkeypatch.setattr(
            app_module, "load_env_with_overrides", lambda **kw: dict(final_env)
        )
        monkeypatch.setattr(app_module, "build_docker_env", lambda env, ctx: {})
        monkeypatch.setattr(app_module, "load_image_id", lambda d: None)
        monkeypatch.setattr(app_module, "save_image_id", lambda *a, **kw: None)
        monkeypatch.setattr(app_module, "_build_image", fake_build)
        monkeypatch.setattr(app_module.subprocess, "run", mock_run)
        monkeypatch.chdir(repo_root)

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch"])
        return result, captured

    def _app_module(self):
        import importlib

        return importlib.import_module("opencode_framework.cli.app")

    def test_projects_dir_setting_used(self, tmp_path: Path, monkeypatch):
        app_module = self._app_module()
        projects_dir = tmp_path / "projects"
        repo_root = self._setup_repo(tmp_path, projects_dir)

        result, env = self._invoke_launch(
            monkeypatch,
            app_module,
            repo_root,
            {"OCF_LOCAL_PROJECTS_DIR": str(projects_dir)},
        )

        assert result.exit_code == 0
        assert env["OCF_LOCAL_REPO_ROOT"] == str(projects_dir / "myrepo")
        assert "Note:" not in result.output

    def test_unset_falls_back_to_repo_parent_with_note(
        self, tmp_path: Path, monkeypatch
    ):
        app_module = self._app_module()
        repo_root = self._setup_repo(tmp_path, tmp_path)

        result, env = self._invoke_launch(monkeypatch, app_module, repo_root, {})

        assert result.exit_code == 0
        assert env["OCF_LOCAL_REPO_ROOT"] == str(repo_root)
        assert "OCF_LOCAL_PROJECTS_DIR" in result.output
        assert "Note:" in result.output

    def test_mismatched_projects_dir_hard_error(self, tmp_path: Path, monkeypatch):
        app_module = self._app_module()
        repo_root = self._setup_repo(tmp_path, tmp_path)
        elsewhere = tmp_path / "elsewhere"

        result, env = self._invoke_launch(
            monkeypatch,
            app_module,
            repo_root,
            {"OCF_LOCAL_PROJECTS_DIR": str(elsewhere)},
        )

        assert result.exit_code == 1
        assert "OCF_LOCAL_PROJECTS_DIR mismatch" in result.output
        assert "launch -e OCF_LOCAL_PROJECTS_DIR" in result.output
        assert "OCF_LOCAL_REPO_ROOT" not in env

    def test_tilde_in_projects_dir_expanded(self, tmp_path: Path, monkeypatch):
        app_module = self._app_module()
        home = tmp_path / "home"
        monkeypatch.setenv("HOME", str(home))
        repo_root = self._setup_repo(home / "code-projects", home / "code-projects")

        result, env = self._invoke_launch(
            monkeypatch,
            app_module,
            repo_root,
            {"OCF_LOCAL_PROJECTS_DIR": "~/code-projects"},
        )

        assert result.exit_code == 0
        assert env["OCF_LOCAL_REPO_ROOT"] == str(home / "code-projects" / "myrepo")

    def test_direct_repo_root_env_wins(self, tmp_path: Path, monkeypatch):
        app_module = self._app_module()
        projects_dir = tmp_path / "projects"
        repo_root = self._setup_repo(tmp_path, projects_dir)

        result, env = self._invoke_launch(
            monkeypatch,
            app_module,
            repo_root,
            {
                "OCF_LOCAL_REPO_ROOT": str(repo_root),
                "OCF_LOCAL_PROJECTS_DIR": str(projects_dir),
            },
        )

        assert result.exit_code == 0
        assert env["OCF_LOCAL_REPO_ROOT"] == str(repo_root)
        assert "Note:" not in result.output

    def test_direct_repo_root_tilde_expanded(self, tmp_path: Path, monkeypatch):
        app_module = self._app_module()
        home = tmp_path / "home"
        monkeypatch.setenv("HOME", str(home))
        repo_root = self._setup_repo(home / "code-projects", home / "code-projects")

        result, env = self._invoke_launch(
            monkeypatch,
            app_module,
            repo_root,
            {"OCF_LOCAL_REPO_ROOT": "~/code-projects/myrepo"},
        )

        assert result.exit_code == 0
        assert env["OCF_LOCAL_REPO_ROOT"] == str(home / "code-projects" / "myrepo")

    def test_direct_repo_root_mismatch_hard_error(self, tmp_path: Path, monkeypatch):
        app_module = self._app_module()
        repo_root = self._setup_repo(tmp_path, tmp_path)

        result, env = self._invoke_launch(
            monkeypatch,
            app_module,
            repo_root,
            {"OCF_LOCAL_REPO_ROOT": str(tmp_path / "elsewhere" / "myrepo")},
        )

        assert result.exit_code == 1
        assert "OCF_LOCAL_REPO_ROOT mismatch" in result.output
        assert "launch -e OCF_LOCAL_REPO_ROOT" in result.output
        assert "OCF_LOCAL_REPO_ROOT" not in env


class TestInitCapsModeDetection:
    """Tests for the caps-mode detection wiring in ``ocframework init``."""

    def _patch_init_deps(
        self,
        monkeypatch,
        tmp_path: Path,
        detected,
        features: list,
    ):
        import importlib

        app_module = importlib.import_module("opencode_framework.cli.app")
        from opencode_framework.git_ops import WorktreeResult
        from opencode_framework.preflight import PreflightResult
        from opencode_framework.wizard import WizardResult

        generated: dict = {}
        worktree_calls: list = []

        def fake_generate(self, repo_root, wizard_result, docker_caps=False):
            generated["docker_caps"] = docker_caps
            config_dir = repo_root / ".opencode"
            config_dir.mkdir(exist_ok=True)
            # Generation writes .env fresh from the template
            # (REMOTE_USER=root) — the surgical write must follow it.
            (config_dir / ".env").write_text("REMOTE_USER=root\n")
            return None

        monkeypatch.setattr(
            app_module,
            "run_preflight_checks",
            lambda cwd, force=False, agent_tool=None: PreflightResult(success=True),
        )
        monkeypatch.setattr(
            app_module,
            "run_wizard",
            lambda repo_path, tool: WizardResult(
                branch_name="codeagent-test",
                optional_features=list(features),
            ),
        )
        monkeypatch.setattr(
            app_module,
            "setup_config_worktree",
            lambda **kw: (
                worktree_calls.append(kw)
                or WorktreeResult(success=True, path=kw.get("config_dir"))
            ),
        )
        monkeypatch.setattr(
            app_module.GenerationOrchestrator, "generate", fake_generate
        )
        monkeypatch.setattr(app_module, "detect_daemon_rootless", lambda env: detected)
        monkeypatch.chdir(tmp_path)
        return app_module, generated, worktree_calls

    def _invoke(self, app_module, args: list):
        from typer.testing import CliRunner

        return CliRunner().invoke(app_module.app, args)

    def test_rootless_daemon_derives_root_and_caps(self, tmp_path, monkeypatch):
        """Rootless detection prints the caps status line, generates with
        docker_caps=True and keeps REMOTE_USER=root."""
        app_module, generated, _ = self._patch_init_deps(
            monkeypatch, tmp_path, True, ["docker"]
        )

        result = self._invoke(app_module, ["init", "--tool", "opencode"])

        assert result.exit_code == 0
        assert (
            "Docker daemon: rootless → caps mode (SYS_ADMIN, NET_ADMIN, "
            "SYS_PTRACE; docker engine inside the userns), REMOTE_USER=root"
            in result.output
        )
        assert generated["docker_caps"] is True
        env_text = (tmp_path / ".opencode" / ".env").read_text()
        assert "REMOTE_USER=root" in env_text

    def test_rootful_daemon_derives_vscode_standard(self, tmp_path, monkeypatch):
        """Rootful detection prints the standard status line, generates
        with docker_caps=False and rewrites REMOTE_USER to vscode after
        generation."""
        app_module, generated, _ = self._patch_init_deps(
            monkeypatch, tmp_path, False, ["docker"]
        )

        result = self._invoke(app_module, ["init", "--tool", "opencode"])

        assert result.exit_code == 0
        assert (
            "Docker daemon: rootful → standard mode (no caps, rootless "
            "docker as vscode), REMOTE_USER=vscode" in result.output
        )
        assert generated["docker_caps"] is False
        env_text = (tmp_path / ".opencode" / ".env").read_text()
        assert "REMOTE_USER=vscode" in env_text
        assert "REMOTE_USER=root" not in env_text
        assert "Updated .opencode/.env (REMOTE_USER=vscode)" in result.output

    def test_detection_failure_with_docker_feature_hard_error(
        self, tmp_path, monkeypatch
    ):
        """With the docker feature an undetectable daemon aborts init
        before any worktree/generation state is created."""
        app_module, generated, worktree_calls = self._patch_init_deps(
            monkeypatch, tmp_path, None, ["docker"]
        )

        result = self._invoke(app_module, ["init", "--tool", "opencode"])

        assert result.exit_code == 1
        assert "could not detect whether the Docker daemon runs" in result.output
        assert "docker context ls" in result.output
        assert worktree_calls == []
        assert generated == {}

    def test_detection_failure_without_docker_feature_warns(
        self, tmp_path, monkeypatch
    ):
        """Without the docker feature a detection failure only warns and
        keeps the REMOTE_USER=root template default (no .env write)."""
        app_module, generated, _ = self._patch_init_deps(
            monkeypatch, tmp_path, None, []
        )

        result = self._invoke(app_module, ["init", "--tool", "opencode"])

        assert result.exit_code == 0
        assert "Warning: could not detect the Docker daemon mode" in result.output
        assert generated["docker_caps"] is False
        env_text = (tmp_path / ".opencode" / ".env").read_text()
        assert "REMOTE_USER=root" in env_text
        assert "Updated .opencode/.env" not in result.output


class TestLaunchCapsModeValidation:
    """Tests for launch-time caps-mode validation of docker harnesses."""

    def _compose(self, repo_name: str, caps: bool) -> str:
        """Minimal docker-feature compose with the managed mount marker.

        ``caps=True`` renders the caps security block and the
        /var/lib/containers graph root; ``False`` renders the standard
        cap-free block and the pinned vscode graph root.
        """
        if caps:
            security = (
                "    security_opt:\n"
                "      - apparmor=unconfined\n"
                "      - seccomp=unconfined\n"
                "    cap_add:\n"
                "      - SYS_ADMIN\n"
                "      - NET_ADMIN\n"
                "      - SYS_PTRACE\n"
            )
            target = "/var/lib/containers"
        else:
            security = (
                "    security_opt:\n"
                "      - apparmor=unconfined\n"
                "      - seccomp=unconfined\n"
            )
            target = "/home/vscode/.local/share/containers"
        return (
            "services:\n"
            "  opencode:\n"
            "    container_name: ocf_repo\n"
            '    entrypoint: ["opencode"]\n'
            "    working_dir: /workspace\n" + security + "    volumes:\n"
            f"      - docker-{repo_name}-opencode:{target}\n"
        )

    def _setup_repo(self, tmp_path: Path, compose_text: str) -> Path:
        config = tmp_path / ".opencode"
        config.mkdir(exist_ok=True)
        (config / "docker-compose.yaml").write_text(compose_text)
        (config / ".env").write_text("REMOTE_USER=root\nOCF_AGENT_TOOL=opencode\n")
        return config

    def _patch_launch_deps(self, monkeypatch, tmp_path: Path, final_env, detected):
        import importlib

        app_module = importlib.import_module("opencode_framework.cli.app")

        def mock_run(*args, **kw):
            cmd = list(args[0]) if args else args[1].get("args", [])
            result = type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
            if cmd[:2] == ["docker", "inspect"] and "--format" in cmd:
                result.stdout = ""
            return result

        monkeypatch.setattr(
            app_module,
            "validate_runtime_context",
            lambda cwd, config_dirname, repo_root=None: (True, ""),
        )
        monkeypatch.setattr(app_module, "get_repo_root", lambda cwd: tmp_path.resolve())
        monkeypatch.setattr(
            app_module,
            "load_env_with_overrides",
            lambda **kw: dict(final_env),
        )
        monkeypatch.setattr(app_module, "build_docker_env", lambda env, ctx: {})
        monkeypatch.setattr(app_module, "load_image_id", lambda d: "sha256:cached")
        monkeypatch.setattr(
            app_module, "_inspect_image_id", lambda ref, env: "sha256:ok"
        )
        monkeypatch.setattr(app_module, "_build_image", lambda *a, **kw: "sha256:fake")
        monkeypatch.setattr(app_module, "save_image_id", lambda *a, **kw: None)
        monkeypatch.setattr(app_module.subprocess, "run", mock_run)
        monkeypatch.setattr(app_module, "detect_daemon_rootless", lambda env: detected)
        monkeypatch.chdir(tmp_path)
        return app_module

    def _invoke(self, app_module, args: list):
        from typer.testing import CliRunner

        return CliRunner().invoke(app_module.app, args)

    def _final_env(self, remote_user: str) -> dict:
        return {"OCF_AGENT_TOOL": "opencode", "REMOTE_USER": remote_user}

    def test_rootful_daemon_caps_harness_errors(self, tmp_path, monkeypatch):
        """Caps harness on a rootful daemon: both REMOTE_USER and the
        security block mismatch → exit 1 with two remediations."""
        repo_name = tmp_path.name
        self._setup_repo(tmp_path, self._compose(repo_name, caps=True))
        app_module = self._patch_launch_deps(
            monkeypatch, tmp_path, self._final_env("root"), False
        )

        result = self._invoke(app_module, ["launch"])

        assert result.exit_code == 1
        assert "does not match the Docker daemon mode" in result.output
        assert "harness has 'root'" in result.output
        assert "expects 'vscode'" in result.output
        assert "has SYS_ADMIN caps" in result.output
        assert "expects no caps" in result.output
        assert "docker context use" in result.output
        assert "ocframework reconfigure" in result.output

    def test_rootless_daemon_standard_harness_errors(self, tmp_path, monkeypatch):
        """Standard harness (REMOTE_USER=vscode) on a rootless daemon:
        both sides mismatch → exit 1."""
        repo_name = tmp_path.name
        self._setup_repo(tmp_path, self._compose(repo_name, caps=False))
        app_module = self._patch_launch_deps(
            monkeypatch, tmp_path, self._final_env("vscode"), True
        )

        result = self._invoke(app_module, ["launch"])

        assert result.exit_code == 1
        assert "does not match the Docker daemon mode" in result.output
        assert "expects 'root'" in result.output
        assert "expects caps" in result.output

    def test_stale_harness_on_rootless_daemon_errors(self, tmp_path, monkeypatch):
        """A pre-caps harness (REMOTE_USER=root, no caps lines) on a
        rootless daemon fails on the security-block check alone."""
        repo_name = tmp_path.name
        self._setup_repo(tmp_path, self._compose(repo_name, caps=False))
        app_module = self._patch_launch_deps(
            monkeypatch, tmp_path, self._final_env("root"), True
        )

        result = self._invoke(app_module, ["launch"])

        assert result.exit_code == 1
        assert "does not match the Docker daemon mode" in result.output
        # REMOTE_USER matches (root == root); only the security block
        # mismatch is reported.
        problems = result.output.split("does not match the Docker daemon mode:", 1)[
            1
        ].split("Remediation", 1)[0]
        assert "REMOTE_USER:" not in problems
        assert "has no caps" in problems
        assert "expects caps" in problems

    def test_fail_open_on_detection_failure(self, tmp_path, monkeypatch):
        """An undetectable daemon at launch only warns and continues."""
        repo_name = tmp_path.name
        self._setup_repo(tmp_path, self._compose(repo_name, caps=True))
        app_module = self._patch_launch_deps(
            monkeypatch, tmp_path, self._final_env("root"), None
        )

        result = self._invoke(app_module, ["launch"])

        assert result.exit_code == 0
        assert "skipping caps-mode validation" in result.output

    def test_non_docker_harness_skips_validation(self, tmp_path, monkeypatch):
        """A harness without the docker mount marker never probes the
        daemon — even a REMOTE_USER/daemon contradiction is ignored."""
        config = tmp_path / ".opencode"
        config.mkdir(exist_ok=True)
        (config / "docker-compose.yaml").write_text(
            "services:\n"
            "  opencode:\n"
            "    container_name: ocf_repo\n"
            '    entrypoint: ["opencode"]\n'
        )
        (config / ".env").write_text("REMOTE_USER=root\nOCF_AGENT_TOOL=opencode\n")
        app_module = self._patch_launch_deps(
            monkeypatch, tmp_path, self._final_env("root"), False
        )

        result = self._invoke(app_module, ["launch"])

        assert result.exit_code == 0
        assert "does not match the Docker daemon mode" not in result.output

    def test_matching_caps_harness_passes(self, tmp_path, monkeypatch):
        """A caps harness on a rootless daemon launches normally."""
        repo_name = tmp_path.name
        self._setup_repo(tmp_path, self._compose(repo_name, caps=True))
        app_module = self._patch_launch_deps(
            monkeypatch, tmp_path, self._final_env("root"), True
        )

        result = self._invoke(app_module, ["launch"])

        assert result.exit_code == 0
        assert "does not match the Docker daemon mode" not in result.output


class TestLaunchSshMounts:
    """launch: ssh-feature validation and host agent forwarding.

    The legacy whole-directory ~/.ssh mount and missing allowlisted
    files are hard errors; the stable agent socket directory is mounted
    unconditionally with a managed SSH_AUTH_SOCK env entry; a missing
    agent is fail-open with start instructions.
    """

    def _setup_repo(self, tmp_path: Path, compose_text: str) -> Path:
        opencode = tmp_path / ".opencode"
        opencode.mkdir()
        (opencode / "docker-compose.yaml").write_text(compose_text)
        (opencode / ".env").write_text("REMOTE_USER=root\nOCF_AGENT_TOOL=opencode\n")
        return opencode

    def _patch_launch(
        self,
        monkeypatch,
        tmp_path: Path,
        final_env=None,
        captured=None,
        agent_live=True,
        dir_ready=True,
    ):
        import importlib

        app_module = importlib.import_module("opencode_framework.cli.app")
        agent_dir = tmp_path / "agentdir"

        def mock_run(cmd, *args, **kw):
            if captured is not None:
                captured.append(list(cmd))
            result = type("R", (), {"returncode": 1, "stdout": "", "stderr": ""})()
            if cmd[:2] == ["docker", "compose"]:
                result.returncode = 0
            return result

        monkeypatch.setattr(
            app_module,
            "validate_runtime_context",
            lambda cwd, config_dirname, repo_root=None: (True, ""),
        )
        monkeypatch.setattr(app_module, "get_repo_root", lambda cwd: tmp_path.resolve())
        monkeypatch.setattr(
            app_module, "load_env_with_overrides", lambda **kw: dict(final_env or {})
        )
        monkeypatch.setattr(app_module, "build_docker_env", lambda env, ctx: {})
        monkeypatch.setattr(app_module, "load_image_id", lambda d: "sha256:cached")
        monkeypatch.setattr(
            app_module, "_inspect_image_id", lambda ref, env: "sha256:cached"
        )
        monkeypatch.setattr(app_module, "save_image_id", lambda *a, **kw: None)
        monkeypatch.setattr(app_module.subprocess, "run", mock_run)
        monkeypatch.setattr(
            app_module, "host_ssh_agent_dir", lambda env=None: agent_dir
        )
        monkeypatch.setattr(
            app_module,
            "host_ssh_agent_socket",
            lambda env=None: agent_dir / "ssh-auth.sock",
        )
        monkeypatch.setattr(
            app_module,
            "prepare_ssh_agent_dir",
            lambda agent_dir: dir_ready,
        )
        monkeypatch.setattr(
            app_module,
            "is_live_ssh_agent_socket",
            lambda path: agent_live,
        )
        monkeypatch.chdir(tmp_path)
        return app_module, agent_dir

    def _final_env(self, tmp_path: Path, ssh_home: Path = None) -> dict:
        env = {
            "REMOTE_USER": "root",
            "OCF_LOCAL_REPO_ROOT": str(tmp_path),
            "OCF_SSH_AGENT_DIR": str(tmp_path / "agentdir"),
        }
        if ssh_home is not None:
            env["OCF_SSH_DIR_PATH"] = str(ssh_home)
        return env

    _AGENT_FOOTPRINT = (
        "    environment:\n"
        "      - SSH_AUTH_SOCK=/run/host-services/ssh-auth.sock\n"
        "    volumes:\n"
        "      - ${OCF_SSH_AGENT_DIR}:/run/host-services:ro\n"
    )

    def test_legacy_ssh_dir_mount_is_hard_error(self, tmp_path: Path, monkeypatch):
        compose = (
            "services:\n"
            "  opencode:\n"
            "    container_name: ocf_repo\n"
            "    volumes:\n"
            "      - ${OCF_SSH_DIR_PATH}:/home/${REMOTE_USER}/.ssh:ro\n"
        )
        self._setup_repo(tmp_path, compose)
        captured: list = []
        app_module, _ = self._patch_launch(
            monkeypatch,
            tmp_path,
            final_env=self._final_env(tmp_path),
            captured=captured,
        )

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch"])

        assert result.exit_code == 1
        assert "legacy" in result.output
        assert "reconfigure" in result.output
        assert [cmd for cmd in captured if cmd[:2] == ["docker", "compose"]] == []

    def test_missing_ssh_file_is_hard_error(self, tmp_path: Path, monkeypatch):
        compose = (
            "services:\n"
            "  opencode:\n"
            "    container_name: ocf_repo\n"
            "    volumes:\n"
            "      - ${OCF_SSH_DIR_PATH}/config:/home/${REMOTE_USER}/.ssh/config:ro\n"
        )
        self._setup_repo(tmp_path, compose)
        ssh_home = tmp_path / "home" / ".ssh"
        ssh_home.mkdir(parents=True)  # dir exists, config does not
        captured: list = []
        app_module, _ = self._patch_launch(
            monkeypatch,
            tmp_path,
            final_env=self._final_env(tmp_path, ssh_home),
            captured=captured,
        )

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch"])

        assert result.exit_code == 1
        assert "missing on the host: config" in result.output
        assert [cmd for cmd in captured if cmd[:2] == ["docker", "compose"]] == []

    def test_ssh_files_and_agent_socket_forwarded(self, tmp_path: Path, monkeypatch):
        compose = (
            "services:\n"
            "  opencode:\n"
            "    container_name: ocf_repo\n"
            "    volumes:\n"
            "      - ${OCF_SSH_DIR_PATH}/config:/home/${REMOTE_USER}/.ssh/config:ro\n"
            "      - ${OCF_SSH_AGENT_DIR}:/run/host-services:ro\n"
            "    environment:\n"
            "      - SSH_AUTH_SOCK=/run/host-services/ssh-auth.sock\n"
        )
        self._setup_repo(tmp_path, compose)
        ssh_home = tmp_path / "home" / ".ssh"
        ssh_home.mkdir(parents=True)
        (ssh_home / "config").write_text("Host *\n")
        captured: list = []
        app_module, _ = self._patch_launch(
            monkeypatch,
            tmp_path,
            final_env=self._final_env(tmp_path, ssh_home),
            captured=captured,
            agent_live=True,
        )

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch"])

        assert result.exit_code == 0
        assert "SSH: ~/.ssh mounted read-only (1 file(s)); agent forwarded" in (
            result.output
        )
        # The agent mount is a static compose line: launch adds no
        # per-run --volume/--env for it.
        flat = [item for cmd in captured for item in cmd]
        assert "--volume" not in flat
        assert "SSH_AUTH_SOCK" not in flat

    def test_no_agent_fail_open_with_start_instructions(
        self, tmp_path: Path, monkeypatch
    ):
        """No live agent is fail-open: the static mount stays, and the
        warning names the stable socket path with the start command."""
        compose = (
            "services:\n"
            "  opencode:\n"
            "    container_name: ocf_repo\n"
            f"{self._AGENT_FOOTPRINT}"
        )
        self._setup_repo(tmp_path, compose)
        captured: list = []
        app_module, agent_dir = self._patch_launch(
            monkeypatch,
            tmp_path,
            final_env=self._final_env(tmp_path),
            captured=captured,
            agent_live=False,
        )

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch"])

        assert result.exit_code == 0
        assert "SSH:" not in result.output
        assert f"no ssh-agent is listening at {agent_dir}/ssh-auth.sock" in (
            result.output
        )
        # The idempotent start script (export, reuse-or-replace, keys).
        assert f"export SSH_AUTH_SOCK={agent_dir}/ssh-auth.sock" in result.output
        assert "ssh-add -l >/dev/null 2>&1; [ $? -eq 2 ]" in result.output
        assert 'eval "$(rm -f "$SSH_AUTH_SOCK"; ssh-agent -a "$SSH_AUTH_SOCK")"' in (
            result.output
        )
        flat = [item for cmd in captured for item in cmd]
        assert "--volume" not in flat
        assert "SSH_AUTH_SOCK" not in flat

    def test_dir_preparation_failure_is_fail_open(self, tmp_path: Path, monkeypatch):
        compose = (
            "services:\n"
            "  opencode:\n"
            "    container_name: ocf_repo\n"
            f"{self._AGENT_FOOTPRINT}"
        )
        self._setup_repo(tmp_path, compose)
        captured: list = []
        app_module, _ = self._patch_launch(
            monkeypatch,
            tmp_path,
            final_env=self._final_env(tmp_path),
            captured=captured,
            agent_live=True,
            dir_ready=False,
        )

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch"])

        assert result.exit_code == 0
        assert "could not create the ssh-agent socket directory" in result.output
        assert "agent forwarded" not in result.output

    def test_missing_footprint_notes_reconfigure(self, tmp_path: Path, monkeypatch):
        """A harness without the managed agent lines (pre-change) runs,
        with a fail-open note; no agent forwarding is claimed."""
        compose = "services:\n  opencode:\n    container_name: ocf_repo\n"
        self._setup_repo(tmp_path, compose)
        app_module, _ = self._patch_launch(
            monkeypatch,
            tmp_path,
            final_env=self._final_env(tmp_path),
            agent_live=True,
        )

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch"])

        assert result.exit_code == 0
        assert "lacks the ssh-agent socket mount" in result.output
        assert "ocframework reconfigure" in result.output
        assert "agent forwarded" not in result.output

    def test_agent_mount_without_env_key_is_hard_error(
        self, tmp_path: Path, monkeypatch
    ):
        """The mount line interpolates ${OCF_SSH_AGENT_DIR}: an empty
        value would break every compose invocation — hard error."""
        compose = (
            "services:\n"
            "  opencode:\n"
            "    container_name: ocf_repo\n"
            f"{self._AGENT_FOOTPRINT}"
        )
        self._setup_repo(tmp_path, compose)
        env = self._final_env(tmp_path)
        env.pop("OCF_SSH_AGENT_DIR")
        captured: list = []
        app_module, _ = self._patch_launch(
            monkeypatch,
            tmp_path,
            final_env=env,
            captured=captured,
        )

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch"])

        assert result.exit_code == 1
        assert "OCF_SSH_AGENT_DIR is not set" in result.output
        assert [cmd for cmd in captured if cmd[:2] == ["docker", "compose"]] == []

    def test_files_without_agent_summary(self, tmp_path: Path, monkeypatch):
        compose = (
            "services:\n"
            "  opencode:\n"
            "    container_name: ocf_repo\n"
            "    volumes:\n"
            "      - ${OCF_SSH_DIR_PATH}/config:/home/${REMOTE_USER}/.ssh/config:ro\n"
            "      - ${OCF_SSH_AGENT_DIR}:/run/host-services:ro\n"
            "    environment:\n"
            "      - SSH_AUTH_SOCK=/run/host-services/ssh-auth.sock\n"
        )
        self._setup_repo(tmp_path, compose)
        ssh_home = tmp_path / "home" / ".ssh"
        ssh_home.mkdir(parents=True)
        (ssh_home / "config").write_text("")
        app_module, _ = self._patch_launch(
            monkeypatch,
            tmp_path,
            final_env=self._final_env(tmp_path, ssh_home),
            agent_live=False,
        )

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch"])

        assert result.exit_code == 0
        assert "SSH: ~/.ssh mounted read-only (1 file(s))" in result.output
        assert "agent forwarded" not in result.output


class TestProjectLayer:
    """Tests for the mandatory project layer (template materialize/sync).

    These tests monkeypatch ``_framework_repo_path`` to a fixture
    framework repo shipping an opencode project template, overriding the
    autouse disable fixture.
    """

    TEMPLATE_CONFIG = '{"model": "glm-5.3"}\n'

    @pytest.fixture
    def framework_repo(self, tmp_path: Path) -> Path:
        """Framework repo shipping an opencode project template."""
        import subprocess as sp

        repo = tmp_path / "framework-repo"
        repo.mkdir()
        template = repo / "framework-config" / "opencode" / "project-template"
        template.mkdir(parents=True)
        (template / "config.json").write_text(self.TEMPLATE_CONFIG)
        for args in (
            ["init"],
            ["config", "user.email", "test@example.com"],
            ["config", "user.name", "Test"],
            ["add", "-A"],
            ["-c", "commit.gpgsign=false", "commit", "-m", "t"],
        ):
            sp.run(["git", *args], cwd=repo, check=True, capture_output=True)
        return repo

    @pytest.fixture
    def harness(self, tmp_path: Path) -> Path:
        """A minimal opencode config worktree (no lock)."""
        config = tmp_path / ".opencode"
        config.mkdir()
        (config / "docker-compose.yaml").write_text(
            "services:\n  opencode:\n    container_name: ocf_repo\n"
        )
        (config / ".env").write_text("REMOTE_USER=root\nOCF_AGENT_TOOL=opencode\n")
        return config

    def _patch_repo(self, monkeypatch, framework_repo: Path) -> None:
        import importlib

        app_module = importlib.import_module("opencode_framework.cli.app")
        monkeypatch.setattr(app_module, "_framework_repo_path", lambda: framework_repo)
        return app_module

    def test_validate_hard_errors_without_lock(
        self, tmp_path, monkeypatch, framework_repo, harness
    ):
        app_module = self._patch_repo(monkeypatch, framework_repo)
        with pytest.raises(typer.Exit):
            app_module._validate_project_layer(harness, OPENCODE_TOOL_SPEC)

    def test_validate_passes_with_lock(
        self, tmp_path, monkeypatch, framework_repo, harness
    ):
        app_module = self._patch_repo(monkeypatch, framework_repo)
        (harness / ".ocf-template.lock").write_text('{"framework_commit": "0"}\n')
        app_module._validate_project_layer(harness, OPENCODE_TOOL_SPEC)

    def test_validate_noop_without_template(self, tmp_path, monkeypatch, harness):
        app_module = self._patch_repo(monkeypatch, tmp_path)  # no template
        app_module._validate_project_layer(harness, OPENCODE_TOOL_SPEC)

    def test_sync_materializes_and_hints_commit(
        self, tmp_path, monkeypatch, framework_repo, harness, capsys
    ):
        app_module = self._patch_repo(monkeypatch, framework_repo)
        app_module._sync_project_layer(harness, OPENCODE_TOOL_SPEC)
        out = capsys.readouterr().out
        assert "config.json: added" in out
        assert "git -C .opencode add -A" in out
        assert (harness / "config.json").read_text() == self.TEMPLATE_CONFIG
        assert read_template_lock(harness) is not None

    def test_sync_noop_without_template(self, tmp_path, monkeypatch, harness, capsys):
        app_module = self._patch_repo(monkeypatch, tmp_path)  # no template
        app_module._sync_project_layer(harness, OPENCODE_TOOL_SPEC)
        assert capsys.readouterr().out == ""

    def test_reconfigure_syncs_project_layer(
        self, tmp_path, monkeypatch, framework_repo, harness
    ):
        """``reconfigure`` runs the template sync (materializes the layer)."""

        app_module = self._patch_repo(monkeypatch, framework_repo)
        monkeypatch.setattr(
            app_module,
            "validate_runtime_context",
            lambda cwd, config_dirname, repo_root=None: (True, ""),
        )
        monkeypatch.setattr(app_module, "get_repo_root", lambda cwd: tmp_path)
        monkeypatch.setattr(app_module, "load_env_with_overrides", lambda **kw: {})
        monkeypatch.setattr(app_module, "build_docker_env", lambda env, ctx: {})
        monkeypatch.setattr(app_module, "load_image_id", lambda d: None)
        monkeypatch.setattr(app_module, "_build_image", lambda *a, **kw: "sha256:fake")
        monkeypatch.setattr(app_module, "save_image_id", lambda *a, **kw: None)
        monkeypatch.setattr(
            app_module,
            "update_features",
            lambda *a, **kw: None,
        )
        # Surgical patches: leave the real subprocess.run intact so the
        # template sync's git operations (HEAD lookup, git show) work.
        monkeypatch.setattr(
            app_module, "_detect_docker_caps_or_exit", lambda *a, **kw: (False, "root")
        )
        monkeypatch.setattr(app_module, "_get_container_status", lambda *a, **kw: None)
        monkeypatch.setattr(app_module, "_image_rebuild_reason", lambda *a, **kw: None)
        monkeypatch.chdir(tmp_path)

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["reconfigure", "--same"])
        assert result.exit_code == 0, result.output
        assert (harness / "config.json").read_text() == self.TEMPLATE_CONFIG
        assert read_template_lock(harness) is not None

    def test_warn_stale_template_prints_warning(
        self, tmp_path, monkeypatch, framework_repo, harness, capsys
    ):
        app_module = self._patch_repo(monkeypatch, framework_repo)
        app_module._sync_project_layer(harness, OPENCODE_TOOL_SPEC)
        # Template drifts after the lock was written.
        template_config = (
            framework_repo
            / "framework-config"
            / "opencode"
            / "project-template"
            / "config.json"
        )
        template_config.write_text('{"model": "glm-5.4"}\n')
        import subprocess as sp

        sp.run(
            ["git", "add", "-A"],
            cwd=framework_repo,
            check=True,
            capture_output=True,
        )
        sp.run(
            ["git", "-c", "commit.gpgsign=false", "commit", "-m", "drift"],
            cwd=framework_repo,
            check=True,
            capture_output=True,
        )

        app_module._warn_stale_project_template(harness, OPENCODE_TOOL_SPEC)

        out = capsys.readouterr().out
        assert "differ from the locked version" in out
        assert "config.json" in out
        assert "ocframework reconfigure" in out

    def test_warn_stale_template_silent_when_fresh(
        self, tmp_path, monkeypatch, framework_repo, harness, capsys
    ):
        app_module = self._patch_repo(monkeypatch, framework_repo)
        app_module._sync_project_layer(harness, OPENCODE_TOOL_SPEC)
        app_module._warn_stale_project_template(harness, OPENCODE_TOOL_SPEC)
        assert "differ from the locked version" not in capsys.readouterr().out

    def test_warn_stale_template_silent_without_framework_repo(
        self, tmp_path, monkeypatch, harness, capsys
    ):
        app_module = self._patch_repo(monkeypatch, tmp_path)  # no template
        app_module._warn_stale_project_template(harness, OPENCODE_TOOL_SPEC)
        assert capsys.readouterr().out == ""

    def test_diff_reports_drift_without_writing(
        self, tmp_path, monkeypatch, framework_repo, harness
    ):
        app_module = self._patch_repo(monkeypatch, framework_repo)
        app_module._sync_project_layer(harness, OPENCODE_TOOL_SPEC)
        # Template drifts after the lock was written.
        template_config = (
            framework_repo
            / "framework-config"
            / "opencode"
            / "project-template"
            / "config.json"
        )
        template_config.write_text('{"model": "glm-5.4"}\n')
        import subprocess as sp

        sp.run(
            ["git", "add", "-A"],
            cwd=framework_repo,
            check=True,
            capture_output=True,
        )
        sp.run(
            ["git", "-c", "commit.gpgsign=false", "commit", "-m", "drift"],
            cwd=framework_repo,
            check=True,
            capture_output=True,
        )
        import importlib

        app_module = importlib.import_module("opencode_framework.cli.app")
        monkeypatch.setattr(app_module, "get_repo_root", lambda cwd: tmp_path)
        monkeypatch.chdir(tmp_path)

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["diff", "--tool", "opencode"])
        assert result.exit_code == 0, result.output
        assert "fast-forward" in result.output
        # Read-only: the worktree file and the lock are untouched.
        assert (harness / "config.json").read_text() == self.TEMPLATE_CONFIG


class TestExternalToolLayer:
    """Tests for external flavors (dsh-freehand): spec-declared content.

    These tests do NOT patch ``_framework_repo_path`` — external tools
    never consult it. The autouse disable fixture is irrelevant; the
    tool source is patched instead.
    """

    TOOL_FILES = {
        "cordis.patch.yml": "# preset\n- id: hmr\n  disabled: false\n",
        "root.patch.yml": "# root wiring\n- id: acp\n  disabled: true\n",
        "package.json": '{"name": "dsh-freehand-project"}\n',
    }

    @pytest.fixture
    def tool_repo(self, tmp_path: Path) -> Path:
        import subprocess as sp

        repo = tmp_path / "tool-repo"
        repo.mkdir()
        plugin = repo / "plugins" / "acp-sandbox"
        plugin.mkdir(parents=True)
        (plugin / "index.js").write_text("// router\n")
        for name, content in self.TOOL_FILES.items():
            (repo / name).write_text(content)
        (repo / "README.md").write_text("# the tool's own readme\n")
        for args in (
            ["init"],
            ["config", "user.email", "test@example.com"],
            ["config", "user.name", "Test"],
            ["add", "-A"],
            ["-c", "commit.gpgsign=false", "commit", "-m", "tool"],
        ):
            sp.run(["git", *args], cwd=repo, check=True, capture_output=True)
        return repo

    @pytest.fixture
    def dsh_harness(self, tmp_path: Path) -> Path:
        config = tmp_path / ".dsh"
        config.mkdir()
        (config / "docker-compose.yaml").write_text(
            "services:\n  dsh-freehand:\n    container_name: ocf_repo\n"
        )
        (config / ".env").write_text("REMOTE_USER=root\nOCF_AGENT_TOOL=dsh-freehand\n")
        return config

    def _patch_source(self, monkeypatch, tool_repo: Path):
        import importlib

        app_module = importlib.import_module("opencode_framework.cli.app")
        monkeypatch.setattr(
            app_module,
            "resolve_source",
            lambda spec, env=None, allow_clone=True: (tool_repo, []),
        )
        return app_module

    def test_validate_requires_lock_without_framework_repo(
        self, tmp_path, monkeypatch, dsh_harness
    ):
        """External tools carry a mandatory project layer by spec: the
        check fires even when the framework repo is unavailable (the
        autouse fixture disables it)."""
        import importlib

        app_module = importlib.import_module("opencode_framework.cli.app")
        with pytest.raises(typer.Exit):
            app_module._validate_project_layer(dsh_harness, DSH_FREEHAND_TOOL_SPEC)
        (dsh_harness / ".ocf-template.lock").write_text(
            '{"source_commit": "' + "0" * 40 + '"}\n'
        )
        app_module._validate_project_layer(dsh_harness, DSH_FREEHAND_TOOL_SPEC)

    def test_sync_materializes_declared_paths(
        self, tmp_path, monkeypatch, tool_repo, dsh_harness, capsys
    ):
        app_module = self._patch_source(monkeypatch, tool_repo)
        app_module._sync_project_layer(dsh_harness, DSH_FREEHAND_TOOL_SPEC)
        out = capsys.readouterr().out
        assert "cordis.patch.yml: added" in out
        assert "plugins/acp-sandbox/index.js: added" in out
        assert (dsh_harness / "plugins" / "acp-sandbox" / "index.js").is_file()
        # The tool repo's own files stay out of the project layer.
        assert not (dsh_harness / "README.md").exists()
        assert read_template_lock(dsh_harness) is not None

    def test_sync_hard_errors_when_source_unresolvable(
        self, tmp_path, monkeypatch, dsh_harness, capsys
    ):
        import importlib

        app_module = importlib.import_module("opencode_framework.cli.app")
        monkeypatch.setattr(
            app_module,
            "resolve_source",
            lambda spec, env=None, allow_clone=True: (None, ["no local source"]),
        )
        with pytest.raises(typer.Exit):
            app_module._sync_project_layer(dsh_harness, DSH_FREEHAND_TOOL_SPEC)
        err = capsys.readouterr().err
        assert "no local source" in err
        assert "OCF_DSH_FREEHAND_SOURCE" in err

    def test_warn_stale_external_template(
        self, tmp_path, monkeypatch, tool_repo, dsh_harness, capsys
    ):
        import subprocess as sp

        app_module = self._patch_source(monkeypatch, tool_repo)
        app_module._sync_project_layer(dsh_harness, DSH_FREEHAND_TOOL_SPEC)
        (tool_repo / "cordis.patch.yml").write_text("# preset v2\n")
        sp.run(
            ["git", "-c", "commit.gpgsign=false", "commit", "-am", "drift"],
            cwd=tool_repo,
            check=True,
            capture_output=True,
        )
        app_module._warn_stale_project_template(dsh_harness, DSH_FREEHAND_TOOL_SPEC)
        out = capsys.readouterr().out
        assert "differ from the locked version" in out
        assert "cordis.patch.yml" in out

    def test_warn_stale_external_silent_when_source_unresolvable_note_only(
        self, tmp_path, monkeypatch, dsh_harness, capsys
    ):
        """launch never clones: a missing source is a YELLOW note, not
        an error (the project layer is already materialized)."""
        import importlib

        app_module = importlib.import_module("opencode_framework.cli.app")
        monkeypatch.setattr(
            app_module,
            "resolve_source",
            lambda spec, env=None, allow_clone=False: (
                None,
                ["no local source for dsh-freehand"],
            ),
        )
        app_module._warn_stale_project_template(dsh_harness, DSH_FREEHAND_TOOL_SPEC)
        err = capsys.readouterr().err
        assert "no local source" in err
        assert "differ from the locked version" not in capsys.readouterr().out


class TestDiffSandboxDrift:
    """The diff command's shadow-reconcile section (read-only)."""

    def _harness(self, tmp_path: Path) -> Path:
        """An opencode harness whose compose lost a managed line."""

        from opencode_framework.generators.templates import TemplateHandler

        config = tmp_path / ".opencode"
        config.mkdir()
        compose = TemplateHandler.render_compose_template(
            repo_root_name=tmp_path.name,
            optional_features=[],
            agent_tool="opencode",
        )
        # Strip the managed ssh-agent env entry: a pre-change harness.
        from opencode_framework.generators.templates import SSH_AGENT_SOCK_ENV_LINE

        compose = compose.replace(f"{SSH_AGENT_SOCK_ENV_LINE}\n", "")
        (config / "docker-compose.yaml").write_text(compose)
        (config / ".env").write_text(
            "OCF_AGENT_TOOL=opencode\nREMOTE_USER=root\n"
            "OCF_LOCAL_FRAMEWORK_PATH=/nowhere\n"
            "OCF_GLOBAL_CONFIG_PATH=\nOCF_GLOBAL_AUTH_PATH=\n"
        )
        (config / "devcontainer.json").write_text(
            '{"features": {}, "initializeCommand": "echo stale"}\n'
        )
        return config

    def _patch_env(self, monkeypatch, tmp_path: Path):
        import importlib

        app_module = importlib.import_module("opencode_framework.cli.app")
        monkeypatch.setattr(app_module, "get_repo_root", lambda cwd: tmp_path)
        monkeypatch.chdir(tmp_path)
        return app_module

    def test_diff_reports_sandbox_drift(self, tmp_path: Path, monkeypatch):
        harness = self._harness(tmp_path)
        app_module = self._patch_env(monkeypatch, tmp_path)

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["diff", "--tool", "opencode"])
        assert result.exit_code == 0, result.output
        assert "Sandbox harness drift" in result.output
        assert "docker-compose.yaml: would change" in result.output
        # Read-only: the harness file is untouched.
        from opencode_framework.generators.templates import SSH_AGENT_SOCK_ENV_LINE

        assert (
            SSH_AGENT_SOCK_ENV_LINE not in (harness / "docker-compose.yaml").read_text()
        )

    def test_diff_sandbox_drift_clean_harness(self, tmp_path: Path, monkeypatch):
        harness = self._harness(tmp_path)
        app_module = self._patch_env(monkeypatch, tmp_path)
        # Reconcile for real (the same non-interactive path), making
        # the harness reconcile-clean; diff then reports up to date.
        from opencode_framework.sandbox.features import update_features

        update_features(
            harness, tmp_path.name, "opencode", docker_caps=False, same=True
        )

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["diff", "--tool", "opencode"])
        assert result.exit_code == 0, result.output
        assert "would change nothing" in result.output


class TestMachineDefaultTool:
    """The framework env file's OCF_AGENT_TOOL is the machine-default
    tool: below --tool and CLI env overrides, above auto-detection."""

    def _patch_framework_env(self, monkeypatch, values: dict):
        import importlib

        app_module = importlib.import_module("opencode_framework.cli.app")
        monkeypatch.setattr(
            app_module, "framework_env_values", lambda warnings=None: dict(values)
        )
        return app_module

    def _patch_selector_deps(self, monkeypatch, tmp_path: Path):
        import importlib

        app_module = importlib.import_module("opencode_framework.cli.app")
        monkeypatch.setattr(app_module, "get_repo_root", lambda cwd: tmp_path.resolve())
        monkeypatch.chdir(tmp_path)
        return app_module

    def test_machine_default_selects_between_two_harnesses(
        self, tmp_path: Path, monkeypatch
    ):
        """Two valid harnesses + machine default → the default is used,
        no prompt and no multiple-configs error."""
        self._patch_selector_deps(monkeypatch, tmp_path)
        app_module = self._patch_framework_env(
            monkeypatch, {"OCF_AGENT_TOOL": "dsh-freehand"}
        )
        qwen = tmp_path / ".qwen"
        qwen.mkdir()
        (qwen / ".env").write_text("REMOTE_USER=root\nOCF_AGENT_TOOL=qwen\n")
        dsh = tmp_path / ".dsh"
        dsh.mkdir()
        (dsh / ".env").write_text("REMOTE_USER=root\nOCF_AGENT_TOOL=dsh-freehand\n")

        config_dir, spec = app_module._select_launch_target(
            tmp_path, None, None, None, same=True
        )

        assert spec.name == "dsh-freehand"
        assert config_dir == dsh

    def test_machine_default_without_harness_falls_through(
        self, tmp_path: Path, monkeypatch
    ):
        """The machine file applies to every project: a tool without a
        harness here falls through to auto-detection."""
        self._patch_selector_deps(monkeypatch, tmp_path)
        app_module = self._patch_framework_env(monkeypatch, {"OCF_AGENT_TOOL": "qwen"})
        opencode = tmp_path / ".opencode"
        opencode.mkdir()
        (opencode / ".env").write_text("REMOTE_USER=root\nOCF_AGENT_TOOL=opencode\n")

        config_dir, spec = app_module._select_launch_target(
            tmp_path, None, None, None, same=True
        )

        assert spec.name == "opencode"

    def test_cli_env_override_beats_machine_default(self, tmp_path: Path, monkeypatch):
        self._patch_selector_deps(monkeypatch, tmp_path)
        app_module = self._patch_framework_env(monkeypatch, {"OCF_AGENT_TOOL": "qwen"})
        for tool, dirname in (("qwen", ".qwen"), ("opencode", ".opencode")):
            config = tmp_path / dirname
            config.mkdir()
            (config / ".env").write_text(f"REMOTE_USER=root\nOCF_AGENT_TOOL={tool}\n")

        config_dir, spec = app_module._select_launch_target(
            tmp_path, None, None, ["OCF_AGENT_TOOL=opencode"], same=True
        )

        assert spec.name == "opencode"

    def test_unsupported_machine_tool_warns_and_falls_through(
        self, tmp_path: Path, monkeypatch, capsys
    ):
        self._patch_selector_deps(monkeypatch, tmp_path)
        app_module = self._patch_framework_env(
            monkeypatch, {"OCF_AGENT_TOOL": "not-a-tool"}
        )
        opencode = tmp_path / ".opencode"
        opencode.mkdir()
        (opencode / ".env").write_text("REMOTE_USER=root\nOCF_AGENT_TOOL=opencode\n")

        warnings: list[str] = []
        assert app_module._machine_default_tool(warnings=warnings) is None
        assert any("not a supported tool" in note for note in warnings)

        config_dir, spec = app_module._select_launch_target(
            tmp_path, None, None, None, same=True
        )
        assert spec.name == "opencode"

    def test_machine_default_drives_launch_output(self, tmp_path: Path, monkeypatch):
        """launch (same wiring as reconfigure/diff) picks the machine
        default between two harnesses and says so."""
        import importlib

        app_module = importlib.import_module("opencode_framework.cli.app")
        self._patch_framework_env(monkeypatch, {"OCF_AGENT_TOOL": "dsh-freehand"})
        qwen = tmp_path / ".qwen"
        qwen.mkdir()
        (qwen / "docker-compose.yaml").write_text(
            "services:\n  qwen:\n    container_name: ocf_repo\n"
        )
        (qwen / ".env").write_text("REMOTE_USER=root\nOCF_AGENT_TOOL=qwen\n")
        dsh = tmp_path / ".dsh"
        dsh.mkdir()
        (dsh / "docker-compose.yaml").write_text(
            "services:\n  dsh-freehand:\n    container_name: ocf_repo\n"
        )
        (dsh / ".env").write_text("REMOTE_USER=root\nOCF_AGENT_TOOL=dsh-freehand\n")
        (dsh / ".ocf-template.lock").write_text(
            '{"source_commit": "' + "0" * 40 + '"}\n'
        )
        monkeypatch.setattr(app_module, "get_repo_root", lambda cwd: tmp_path.resolve())
        monkeypatch.setattr(
            app_module,
            "validate_runtime_context",
            lambda cwd, config_dirname, repo_root=None: (True, ""),
        )
        monkeypatch.setattr(app_module, "load_env_with_overrides", lambda **kw: {})
        monkeypatch.setattr(app_module, "build_docker_env", lambda env, ctx: {})
        monkeypatch.setattr(app_module, "load_image_id", lambda d: "sha256:cached")
        monkeypatch.setattr(
            app_module, "_inspect_image_id", lambda ref, env: "sha256:ok"
        )

        def mock_run(*args, **kw):
            result = type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
            return result

        monkeypatch.setattr(app_module.subprocess, "run", mock_run)
        monkeypatch.chdir(tmp_path)

        from typer.testing import CliRunner

        result = CliRunner().invoke(app_module.app, ["launch"])

        assert result.exit_code == 0, result.output
        assert "machine default" in result.output


class TestToolSourceEnvFromFile:
    """Host-side tool-source keys (OCF_TOOLS_DIR / OCF_<TOOL>_SOURCE)
    work from the framework env file; the process env wins over it."""

    def test_file_value_used_by_resolve(self, tmp_path: Path, monkeypatch):
        import importlib

        app_module = importlib.import_module("opencode_framework.cli.app")
        monkeypatch.setattr(
            app_module,
            "framework_env_values",
            lambda warnings=None: {"OCF_TOOLS_DIR": str(tmp_path)},
        )
        monkeypatch.delenv("OCF_TOOLS_DIR", raising=False)

        env, notes = app_module._tool_source_env()

        assert env["OCF_TOOLS_DIR"] == str(tmp_path)
        assert notes == []
        from opencode_framework.agent.tool_source import tools_dir

        assert tools_dir(env) == tmp_path

    def test_process_env_beats_file(self, tmp_path: Path, monkeypatch):
        import importlib

        app_module = importlib.import_module("opencode_framework.cli.app")
        monkeypatch.setattr(
            app_module,
            "framework_env_values",
            lambda warnings=None: {"OCF_TOOLS_DIR": str(tmp_path / "from-file")},
        )
        monkeypatch.setenv("OCF_TOOLS_DIR", str(tmp_path / "from-process"))

        env, _ = app_module._tool_source_env()

        assert env["OCF_TOOLS_DIR"] == str(tmp_path / "from-process")
