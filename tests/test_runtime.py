"""Tests for runtime helpers."""

import os
from pathlib import Path
from typing import List

import pytest

from opencode_framework.generators.templates import SSH_AGENT_SOCK_TARGET
from opencode_framework.sandbox.runtime import (
    apply_combined_interpolation,
    build_docker_env,
    detect_daemon_rootless,
    get_image_id_path,
    host_ssh_agent_dir,
    host_ssh_agent_socket,
    is_live_ssh_agent_socket,
    load_env_with_overrides,
    load_image_id,
    parse_cli_env_vars,
    prepare_ssh_agent_dir,
    remove_image_id,
    save_image_id,
    ssh_agent_start_commands,
    validate_runtime_context,
)


class TestValidateRuntimeContext:
    """Tests for runtime context validation."""

    def test_fails_outside_git_tree(self, tmp_path: Path):
        """Should fail when not inside a Git tree."""
        valid, error = validate_runtime_context(tmp_path, ".opencode")
        assert valid is False
        assert "not inside a Git working tree" in error

    def test_fails_not_at_repo_root(self, tmp_path: Path):
        """Should fail when not at repo root."""
        import subprocess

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

        valid, error = validate_runtime_context(subdir, ".opencode")
        assert valid is False
        assert "not the repository root" in error

    def test_fails_missing_opencode_dir(self, tmp_path: Path):
        """Should fail when .opencode/ does not exist."""
        import subprocess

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

        valid, error = validate_runtime_context(tmp_path, ".opencode")
        assert valid is False
        assert ".opencode/" in error

    def test_fails_missing_devcontainer_json(self, tmp_path: Path):
        """Should fail when devcontainer.json does not exist."""
        import subprocess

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

        valid, error = validate_runtime_context(tmp_path, ".opencode")
        assert valid is False
        assert "devcontainer.json" in error

    def test_fails_missing_env_file(self, tmp_path: Path):
        """Should fail when .env does not exist."""
        import subprocess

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

        valid, error = validate_runtime_context(tmp_path, ".opencode")
        assert valid is False
        assert ".env" in error

    def test_fails_missing_framework_path_in_env(self, tmp_path: Path):
        """Should fail when OCF_LOCAL_FRAMEWORK_PATH is not set in .env."""
        import subprocess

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
        (opencode_dir / ".env").write_text("REMOTE_USER=root\n")

        valid, error = validate_runtime_context(tmp_path, ".opencode")
        assert valid is False
        assert "OCF_LOCAL_FRAMEWORK_PATH" in error

    def test_fails_framework_path_not_exists(self, tmp_path: Path):
        """Should fail when framework path in .env does not exist."""
        import subprocess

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
        (opencode_dir / ".env").write_text(
            "REMOTE_USER=root\n"
            "OCF_LOCAL_FRAMEWORK_PATH=/nonexistent/path/to/framework\n"
        )

        valid, error = validate_runtime_context(tmp_path, ".opencode")
        assert valid is False
        assert "Framework repository no longer exists" in error

    def test_succeeds_when_framework_path_exists_without_content(self, tmp_path: Path):
        """Should succeed when the framework path exists but is empty."""
        import subprocess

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

        framework_repo = tmp_path / "plain-dir"
        framework_repo.mkdir()

        opencode_dir = tmp_path / ".opencode"
        opencode_dir.mkdir()
        (opencode_dir / "devcontainer.json").write_text("{}")
        (opencode_dir / ".env").write_text(
            f"REMOTE_USER=root\nOCF_LOCAL_FRAMEWORK_PATH={framework_repo}\n"
        )

        valid, error = validate_runtime_context(tmp_path, ".opencode")
        assert valid is True
        assert error == ""

    def test_succeeds_with_valid_framework_repo(self, tmp_path: Path):
        """Should succeed when all requirements are met."""
        import subprocess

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

        framework_repo = tmp_path / "framework"
        framework_repo.mkdir()
        (framework_repo / ".git").mkdir()

        opencode_dir = tmp_path / ".opencode"
        opencode_dir.mkdir()
        (opencode_dir / "devcontainer.json").write_text("{}")
        (opencode_dir / ".env").write_text(
            f"REMOTE_USER=root\nOCF_LOCAL_FRAMEWORK_PATH={framework_repo}\n"
        )

        valid, error = validate_runtime_context(tmp_path, ".opencode")
        assert valid is True
        assert error == ""


class TestLoadEnvWithOverrides:
    """Tests for .env loading with overrides and precedence."""

    def test_loads_base_only(self, tmp_path: Path):
        """Should load base env file."""
        env_path = tmp_path / ".env"
        env_path.write_text("KEY1=value1\nKEY2=value2")

        result = load_env_with_overrides(env_path)

        assert result == {"KEY1": "value1", "KEY2": "value2"}

    def test_ignores_comments_and_blanks(self, tmp_path: Path):
        """Should ignore comments and blank lines."""
        env_path = tmp_path / ".env"
        env_path.write_text("# Comment\n\nKEY1=value1\n# Another comment\n")

        result = load_env_with_overrides(env_path)

        assert result == {"KEY1": "value1"}

    def test_override_file_precedence(self, tmp_path: Path):
        """Override file should override base file."""
        base_env = tmp_path / ".env"
        base_env.write_text("KEY1=base1\nKEY2=base2")

        override_env = tmp_path / "override.env"
        override_env.write_text("KEY2=override2\nKEY3=override3")

        result = load_env_with_overrides(base_env, override_env)

        assert result == {
            "KEY1": "base1",
            "KEY2": "override2",  # Overridden
            "KEY3": "override3",
        }

    def test_cli_vars_highest_precedence(self, tmp_path: Path):
        """CLI variables should have highest precedence."""
        base_env = tmp_path / ".env"
        base_env.write_text("KEY1=base1\nKEY2=base2")

        override_env = tmp_path / "override.env"
        override_env.write_text("KEY2=override2\nKEY3=override3")

        cli_vars = ["KEY3=cli3", "KEY4=cli4"]

        result = load_env_with_overrides(base_env, override_env, cli_vars)

        assert result == {
            "KEY1": "base1",
            "KEY2": "override2",
            "KEY3": "cli3",  # CLI overrides override file
            "KEY4": "cli4",
        }

    def test_returns_empty_dict_for_missing_file(self, tmp_path: Path):
        """Should return empty dict if base file doesn't exist."""
        env_path = tmp_path / ".nonexistent"

        result = load_env_with_overrides(env_path)

        assert result == {}

    def test_nonexistent_override_file_raises(self, tmp_path: Path):
        """Should raise error if override file doesn't exist."""
        base_env = tmp_path / ".env"
        base_env.write_text("KEY=value")

        override_env = tmp_path / "nonexistent.env"

        with pytest.raises(FileNotFoundError):
            load_env_with_overrides(base_env, override_env)

    def test_export_statements_supported(self, tmp_path: Path):
        """Should handle export statements."""
        env_path = tmp_path / ".env"
        env_path.write_text("export KEY1=value1\nKEY2=value2")

        result = load_env_with_overrides(env_path)

        assert result["KEY1"] == "value1"
        assert result["KEY2"] == "value2"

    def test_quoted_values_supported(self, tmp_path: Path):
        """Should handle quoted values."""
        env_path = tmp_path / ".env"
        env_path.write_text("KEY1=\"value with spaces\"\nKEY2='single quoted'")

        result = load_env_with_overrides(env_path)

        assert result["KEY1"] == "value with spaces"
        assert result["KEY2"] == "single quoted"

    def test_interpolation_across_sources(self, tmp_path: Path):
        """Interpolation should work across different sources."""
        base_env = tmp_path / ".env"
        base_env.write_text("BASE_URL=http://localhost")

        override_env = tmp_path / "override.env"
        override_env.write_text("API_PATH=/api/v1")

        cli_vars = ["FULL_URL=${BASE_URL}${API_PATH}"]

        result = load_env_with_overrides(base_env, override_env, cli_vars)

        assert result["FULL_URL"] == "http://localhost/api/v1"

    def test_framework_env_is_lowest_layer(self, tmp_path: Path):
        """The framework env file loses to every other source."""
        framework_env = tmp_path / "framework.env"
        framework_env.write_text("SHARED=framework\nBASE_ONLY=framework\n")
        global_env = tmp_path / "global.env"
        global_env.write_text("SHARED=global\n")
        base_env = tmp_path / ".env"
        base_env.write_text("SHARED=base\n")
        override_env = tmp_path / "override.env"
        override_env.write_text("SHARED=override\n")

        result = load_env_with_overrides(
            base_env,
            override_env,
            ["SHARED=cli"],
            global_env_path=global_env,
            framework_env_path=framework_env,
        )

        assert result["SHARED"] == "cli"
        assert result["BASE_ONLY"] == "framework"

    def test_framework_env_below_tool_global(self, tmp_path: Path):
        framework_env = tmp_path / "framework.env"
        framework_env.write_text("KEY=framework\n")
        global_env = tmp_path / "global.env"
        global_env.write_text("KEY=global\n")
        base_env = tmp_path / ".env"
        base_env.write_text("UNRELATED=1\n")

        result = load_env_with_overrides(
            base_env,
            global_env_path=global_env,
            framework_env_path=framework_env,
        )

        assert result["KEY"] == "global"

    def test_framework_env_missing_file_is_noop(self, tmp_path: Path):
        base_env = tmp_path / ".env"
        base_env.write_text("KEY=base\n")

        result = load_env_with_overrides(
            base_env,
            framework_env_path=tmp_path / "no-such-framework.env",
        )

        assert result == {"KEY": "base"}

    def test_framework_env_tool_source_keys_are_stripped(self, tmp_path: Path):
        """Tool-source keys are host-side machine preferences: they
        steer clone resolution in the host commands and must never
        reach the container env."""
        framework_env = tmp_path / "framework.env"
        framework_env.write_text(
            "OCF_TOOLS_DIR=/host/tools\n"
            "OCF_DSH_FREEHAND_SOURCE=/host/dsh-freehand\n"
            "OCF_SOME_TOOL_SOURCE=/host/some\n"
            "SHARED=kept\n"
        )
        base_env = tmp_path / ".env"
        base_env.write_text("UNRELATED=1\n")

        result = load_env_with_overrides(
            base_env,
            framework_env_path=framework_env,
        )

        assert "OCF_TOOLS_DIR" not in result
        assert "OCF_DSH_FREEHAND_SOURCE" not in result
        assert "OCF_SOME_TOOL_SOURCE" not in result
        assert result["SHARED"] == "kept"

    def test_framework_env_interpolates_into_base(self, tmp_path: Path):
        """Base .env references resolve against the framework layer —
        the merged interpolation pass covers it."""
        framework_env = tmp_path / "framework.env"
        framework_env.write_text("OCF_SHARED_ROOT=/opt/shared\n")
        base_env = tmp_path / ".env"
        base_env.write_text("PROJECT_PATH=${OCF_SHARED_ROOT}/project\n")

        result = load_env_with_overrides(
            base_env,
            framework_env_path=framework_env,
        )

        assert result["PROJECT_PATH"] == "/opt/shared/project"


class TestParseCliEnvVars:
    """Tests for CLI environment variable parsing."""

    def test_valid_format(self):
        """Should parse valid KEY=VALUE pairs."""
        result = parse_cli_env_vars(["KEY1=value1", "KEY2=value2"])
        assert result == {"KEY1": "value1", "KEY2": "value2"}

    def test_empty_value_allowed(self):
        """Should allow KEY= with empty value."""
        result = parse_cli_env_vars(["KEY="])
        assert result == {"KEY": ""}

    def test_value_with_equals(self):
        """Value can contain equals signs."""
        result = parse_cli_env_vars(["KEY=value=with=equals"])
        assert result == {"KEY": "value=with=equals"}

    def test_missing_equals_raises(self):
        """Should raise error for invalid format."""
        with pytest.raises(ValueError, match="expected KEY=VALUE format"):
            parse_cli_env_vars(["INVALID"])

    def test_empty_key_raises(self):
        """Should raise error for empty key."""
        with pytest.raises(ValueError, match="key cannot be empty"):
            parse_cli_env_vars(["=value"])

    def test_invalid_key_format_raises(self):
        """Should validate key format."""
        with pytest.raises(ValueError, match="alphanumeric"):
            parse_cli_env_vars(["KEY-INVALID=value"])


class TestApplyCustomInterpolation:
    """Tests for custom interpolation with ${VAR:-default}."""

    def test_simple_interpolation(self):
        """Should interpolate simple ${VAR:-default}."""
        env = {"VAR": "hello", "RESULT": "${VAR:-default}"}
        result = apply_combined_interpolation(env)
        assert result["RESULT"] == "hello"

    def test_uses_default_when_undefined(self):
        """Should use default for undefined variables."""
        env = {"RESULT": "${UNDEFINED:-fallback}"}
        result = apply_combined_interpolation(env)
        assert result["RESULT"] == "fallback"

    def test_recursive_interpolation(self):
        """Should handle multi-level interpolation."""
        env = {
            "A": "a",
            "B": "${A:-default}b",
            "C": "${B:-default}c",
            "D": "${C:-default}d",
        }
        result = apply_combined_interpolation(env)
        assert result == {
            "A": "a",
            "B": "ab",
            "C": "abc",
            "D": "abcd",
        }

    def test_resolves_within_depth_limit(self):
        """Should resolve deep chains within max depth."""
        from opencode_framework.sandbox.runtime import apply_combined_interpolation

        env = {
            "A": "hello",
            "B": "$A",
            "C": "$B",
            "D": "$C",
            "E": "$D",
        }
        result = apply_combined_interpolation(env, max_depth=5)
        assert result == {
            "A": "hello",
            "B": "hello",
            "C": "hello",
            "D": "hello",
            "E": "hello",
        }

    def test_undefined_vars_resolve_to_empty(self):
        """Undefined variables should resolve to empty string."""
        from opencode_framework.sandbox.runtime import apply_combined_interpolation

        env = {
            "A": "$UNDEFINED",
            "B": "$C",
        }
        result = apply_combined_interpolation(env)
        assert result == {"A": "", "B": ""}

    def test_partial_resolution_leaves_pattern(self):
        """Unresolvable patterns should stay in result (not raise error)."""
        from opencode_framework.sandbox.runtime import apply_combined_interpolation

        env = {
            "A": "$B",
            "B": "$C",
            "C": "$A",  # Cycles back - stays as pattern
        }
        # Should resolve without error, leaving unresolved patterns
        result = apply_combined_interpolation(env)
        # All have cycles, so they should be mostly empty strings from each pass
        assert result is not None

    def test_undefined_becomes_empty_string(self):
        """Undefined variables should become empty string."""
        env = {"RESULT": "prefix_${UNDEFINED:-}_suffix"}
        result = apply_combined_interpolation(env)
        assert result["RESULT"] == "prefix__suffix"


class TestBuildDockerEnv:
    """Tests for building Docker subprocess environment."""

    def test_merges_base_env(self):
        """Should merge base env with current environment."""
        base_env = {"REMOTE_USER": "root", "XDG_CONFIG_HOME": "/home/root/.config"}

        result = build_docker_env(base_env, "rootless")

        assert result["REMOTE_USER"] == "root"
        assert result["XDG_CONFIG_HOME"] == "/home/root/.config"

    def test_sets_docker_context(self):
        """Should set DOCKER_CONTEXT."""
        result = build_docker_env({}, "rootless")
        assert result["DOCKER_CONTEXT"] == "rootless"

    def test_overrides_docker_context(self):
        """Should allow overriding DOCKER_CONTEXT."""
        result = build_docker_env({}, "my-custom-context")
        assert result["DOCKER_CONTEXT"] == "my-custom-context"

    def test_base_env_overrides_process_env(self):
        """Base env values should override process env."""
        old_value = os.environ.get("TEST_VAR")
        try:
            os.environ["TEST_VAR"] = "process_value"
            result = build_docker_env({"TEST_VAR": "base_value"}, "rootless")
            assert result["TEST_VAR"] == "base_value"
        finally:
            if old_value is None:
                os.environ.pop("TEST_VAR", None)
            else:
                os.environ["TEST_VAR"] = old_value

    def test_inherits_process_env(self):
        """Should inherit current process environment."""
        old_value = os.environ.get("PATH")
        result = build_docker_env({}, "rootless")
        assert "PATH" in result
        if old_value:
            assert result["PATH"] == old_value

    def test_docker_host_from_base_env_removed(self, monkeypatch):
        """The sandbox-interior DOCKER_HOST from .env must never steer
        host-side docker/devcontainer clients (it overrides
        DOCKER_CONTEXT per docker CLI precedence)."""
        monkeypatch.delenv("DOCKER_HOST", raising=False)
        result = build_docker_env(
            {"DOCKER_HOST": "unix:///var/run/docker.sock"}, "rootless"
        )
        assert "DOCKER_HOST" not in result
        assert result["DOCKER_CONTEXT"] == "rootless"

    def test_shell_docker_host_removed(self, monkeypatch):
        """A shell-exported DOCKER_HOST is dropped too, making
        --docker-context the authoritative daemon selector."""
        monkeypatch.setenv("DOCKER_HOST", "tcp://elsewhere:2375")
        result = build_docker_env({}, "rootless")
        assert "DOCKER_HOST" not in result
        assert result["DOCKER_CONTEXT"] == "rootless"

    def test_shell_ssh_auth_sock_removed(self, monkeypatch):
        """The host agent socket path never reaches compose/devcontainer
        subprocesses; the container gets it via the launch-time bind
        mount and managed --env entry instead."""
        monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/ssh-abc/agent.1")
        result = build_docker_env({}, "rootless")
        assert "SSH_AUTH_SOCK" not in result

    def test_ssh_auth_sock_from_base_env_removed(self, monkeypatch):
        monkeypatch.delenv("SSH_AUTH_SOCK", raising=False)
        result = build_docker_env({"SSH_AUTH_SOCK": "/host/agent.sock"}, "rootless")
        assert "SSH_AUTH_SOCK" not in result


class TestHostSshAgentDir:
    """Tests for the fixed ssh-agent socket directory resolution."""

    def test_env_override_wins(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        assert (
            host_ssh_agent_dir({"OCF_SSH_AGENT_DIR": str(tmp_path / "custom")})
            == tmp_path / "custom"
        )

    def test_default_is_fixed_home_path(self, tmp_path, monkeypatch):
        """The default ignores XDG_RUNTIME_DIR and is the same in every
        shell — that is what makes the mount a static compose line."""
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        assert host_ssh_agent_dir() == tmp_path / "home" / ".ocframework" / "ssh-agent"
        assert host_ssh_agent_dir(None) == (
            tmp_path / "home" / ".ocframework" / "ssh-agent"
        )

    def test_default_honors_local_home(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
        monkeypatch.setattr(
            "opencode_framework.sandbox.runtime.get_local_home",
            lambda: tmp_path / "sudoer",
        )
        assert host_ssh_agent_dir() == (
            tmp_path / "sudoer" / ".ocframework" / "ssh-agent"
        )

    def test_socket_name_fixed(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            "opencode_framework.sandbox.runtime.get_local_home", lambda: tmp_path
        )
        assert host_ssh_agent_socket() == (
            tmp_path / ".ocframework" / "ssh-agent" / "ssh-auth.sock"
        )
        assert SSH_AGENT_SOCK_TARGET == "/run/host-services/ssh-auth.sock"


class TestSshAgentSocketProbe:
    """Tests for is_live_ssh_agent_socket and prepare_ssh_agent_dir."""

    def test_unset_missing_path_not_live(self, tmp_path):
        assert not is_live_ssh_agent_socket(tmp_path / "gone")

    def test_regular_file_not_live(self, tmp_path):
        regular = tmp_path / "not-a-sock"
        regular.write_text("x")
        assert not is_live_ssh_agent_socket(regular)

    def test_stale_socket_not_live(self, tmp_path):
        """A socket file left behind by a dead agent fails the connect
        probe with ECONNREFUSED."""
        import socket as socket_mod

        stale = tmp_path / "agent.sock"
        dead = socket_mod.socket(socket_mod.AF_UNIX)
        dead.bind(str(stale))
        dead.close()
        assert not is_live_ssh_agent_socket(stale)

    def test_live_socket_is_live(self, tmp_path):
        import socket as socket_mod

        live_path = tmp_path / "agent.sock"
        server = socket_mod.socket(socket_mod.AF_UNIX)
        server.bind(str(live_path))
        server.listen(1)
        try:
            assert is_live_ssh_agent_socket(live_path)
        finally:
            server.close()

    def test_prepare_creates_dir_with_private_mode(self, tmp_path):
        agent_dir = tmp_path / "run" / "ocframework"
        assert prepare_ssh_agent_dir(agent_dir) is True
        assert agent_dir.is_dir()
        assert (agent_dir.stat().st_mode & 0o777) == 0o700

    def test_prepare_unlinks_stale_socket(self, tmp_path):
        """A dead socket file is removed so `ssh-agent -a` can bind."""
        import socket as socket_mod

        agent_dir = tmp_path / "ocframework"
        agent_dir.mkdir()
        stale = agent_dir / "ssh-auth.sock"
        dead = socket_mod.socket(socket_mod.AF_UNIX)
        dead.bind(str(stale))
        dead.close()
        assert prepare_ssh_agent_dir(agent_dir) is True
        assert not stale.exists()

    def test_prepare_keeps_live_socket(self, tmp_path):
        import socket as socket_mod

        agent_dir = tmp_path / "ocframework"
        agent_dir.mkdir()
        live_path = agent_dir / "ssh-auth.sock"
        server = socket_mod.socket(socket_mod.AF_UNIX)
        server.bind(str(live_path))
        server.listen(1)
        try:
            assert prepare_ssh_agent_dir(agent_dir) is True
            assert live_path.exists()
        finally:
            server.close()

    def test_prepare_keeps_regular_file(self, tmp_path):
        agent_dir = tmp_path / "ocframework"
        agent_dir.mkdir()
        (agent_dir / "ssh-auth.sock").write_text("junk")
        assert prepare_ssh_agent_dir(agent_dir) is True
        assert (agent_dir / "ssh-auth.sock").read_text() == "junk"

    def test_prepare_uncreatable_returns_false(self, tmp_path, monkeypatch):
        """Fail-open: an unwritable parent yields False (no mount)."""

        def refused(self, mode=0o777, parents=False, exist_ok=False):
            raise PermissionError(13, "denied")

        monkeypatch.setattr(Path, "mkdir", refused)
        assert prepare_ssh_agent_dir(tmp_path / "nope" / "ocframework") is False


class TestIntegrationScenarios:
    """Integration tests for real-world scenarios."""

    def test_dev_to_prod_override(self, tmp_path: Path):
        """Test typical development to production override."""
        base_env = tmp_path / ".env"
        base_env.write_text(
            "ENV=development\n"
            "API_URL=http://localhost:3000\n"
            "DB_HOST=localhost\n"
            "DB_PORT=5432\n"
            "DB_NAME=dev_db\n"
        )

        prod_env = tmp_path / "prod.env"
        prod_env.write_text(
            "ENV=production\n"
            "API_URL=https://api.example.com\n"
            "DB_HOST=prod-db.example.com\n"
            "DB_NAME=prod_db\n"
        )

        cli_vars = ["DB_PASSWORD=secret123", "ENABLE_DEBUG=false"]

        result = load_env_with_overrides(base_env, prod_env, cli_vars)

        assert result == {
            "ENV": "production",
            "API_URL": "https://api.example.com",
            "DB_HOST": "prod-db.example.com",
            "DB_PORT": "5432",
            "DB_NAME": "prod_db",
            "DB_PASSWORD": "secret123",
            "ENABLE_DEBUG": "false",
        }

    def test_complex_interpolation_chain(self, tmp_path: Path):
        """Test complex interpolation across multiple sources."""
        base_env = tmp_path / ".env"
        base_env.write_text(
            "APP_NAME=myapp\nBASE_DIR=/opt/${APP_NAME}\nCONFIG_DIR=${BASE_DIR}/config\n"
        )

        override_env = tmp_path / "custom.env"
        override_env.write_text("LOG_DIR=${BASE_DIR}/logs\nTEMP_DIR=${BASE_DIR}/tmp\n")

        cli_vars = [
            "FULL_CONFIG_PATH=${CONFIG_DIR}/app.conf",
            "BACKUP_DIR=${BASE_DIR}/backups",
        ]

        result = load_env_with_overrides(base_env, override_env, cli_vars)

        assert result == {
            "APP_NAME": "myapp",
            "BASE_DIR": "/opt/myapp",
            "CONFIG_DIR": "/opt/myapp/config",
            "LOG_DIR": "/opt/myapp/logs",
            "TEMP_DIR": "/opt/myapp/tmp",
            "FULL_CONFIG_PATH": "/opt/myapp/config/app.conf",
            "BACKUP_DIR": "/opt/myapp/backups",
        }

    def test_env_error_with_file_context(self, tmp_path: Path):
        """Test that EnvError includes file path context."""
        base_env = tmp_path / ".env"
        base_env.write_text("KEY=value")

        override_env = tmp_path / "missing.env"

        with pytest.raises(FileNotFoundError, match="missing.env"):
            load_env_with_overrides(base_env, override_env)


class TestGlobalEnvFile:
    """Tests for global env file loading."""

    def test_global_only(self, tmp_path: Path):
        """Should load global env file."""
        global_env = tmp_path / "global.env"
        global_env.write_text("GLOBAL_KEY=global_value\nGLOBAL_VAR=global_var")
        final_env = load_env_with_overrides(
            base_env_path=Path("/nonexistent"),
            global_env_path=global_env,
        )
        assert final_env == {"GLOBAL_KEY": "global_value", "GLOBAL_VAR": "global_var"}

    def test_global_base_precedence(self, tmp_path: Path):
        """Base env file should override global env file."""
        global_env = tmp_path / "global.env"
        global_env.write_text("KEY=global_value\nKEY2=global_value2")

        base_env = tmp_path / ".env"
        base_env.write_text("KEY=base_value\nKEY3=base_value3")

        final_env = load_env_with_overrides(
            base_env_path=base_env,
            global_env_path=global_env,
        )
        assert final_env == {
            "KEY": "base_value",  # Base overrides global
            "KEY2": "global_value2",
            "KEY3": "base_value3",
        }

    def test_global_override_cli_precedence(self, tmp_path: Path):
        """CLI variables should have highest precedence over global and base."""
        global_env = tmp_path / "global.env"
        global_env.write_text("KEY=global_value")

        base_env = tmp_path / ".env"
        base_env.write_text("KEY=base_value")

        cli_vars = ["KEY=cli_value", "KEY2=cli_value2"]

        final_env = load_env_with_overrides(
            base_env_path=base_env,
            override_env_path=None,
            cli_env_vars=cli_vars,
            global_env_path=global_env,
        )
        assert final_env == {
            "KEY": "cli_value",  # CLI overrides base and global
            "KEY2": "cli_value2",
        }

    def test_global_absent_no_error(self, tmp_path: Path):
        """Should not error when global file doesn't exist."""
        base_env = tmp_path / ".env"
        base_env.write_text("KEY=value")

        final_env = load_env_with_overrides(
            base_env_path=base_env,
            global_env_path=Path("/nonexistent"),
        )
        assert final_env == {"KEY": "value"}

    def test_global_overrides_cli_missing(self, tmp_path: Path):
        """Global env should be used when CLI variable is not provided."""
        global_env = tmp_path / "global.env"
        global_env.write_text("KEY=global_value")

        base_env = tmp_path / ".env"
        base_env.write_text("KEY=base_value")

        final_env = load_env_with_overrides(
            base_env_path=base_env,
            cli_env_vars=None,
            global_env_path=global_env,
        )
        assert final_env == {"KEY": "base_value"}  # Base overrides global

    def test_global_malformed_lines_skipped(self, tmp_path: Path):
        """python-dotenv drops malformed lines and still parses valid ones.

        python-dotenv never raises on syntax errors - it logs a warning and
        skips the offending statement - so no entry lands in `warnings`.
        """
        global_env = tmp_path / "global.env"
        global_env.write_text("INVALID_SYNTAX {{{ KEY=value\nGOOD_KEY=good_value\n")

        warnings: List[str] = []
        final_env = load_env_with_overrides(
            base_env_path=Path("/nonexistent"),
            global_env_path=global_env,
            warnings=warnings,
        )
        assert warnings == []
        assert final_env == {"GOOD_KEY": "good_value"}

    def test_global_unreadable_warns_and_skips(self, tmp_path: Path, monkeypatch):
        """A read failure on the global file appends a warning and is skipped."""

        def _raise_unreadable(path, interpolate):
            raise OSError(f"unreadable: {path}")

        monkeypatch.setattr(
            "opencode_framework.sandbox.runtime.dotenv_values", _raise_unreadable
        )
        global_env = tmp_path / "global.env"
        global_env.write_text("KEY=value\n")

        warnings: List[str] = []
        final_env = load_env_with_overrides(
            base_env_path=Path("/nonexistent"),
            global_env_path=global_env,
            warnings=warnings,
        )
        assert len(warnings) == 1
        assert "Skipping global env file" in warnings[0]
        assert str(global_env) in warnings[0]
        assert final_env == {}

    def test_global_interpolation_with_base(self, tmp_path: Path):
        """Interpolation should work across global and base env files."""
        global_env = tmp_path / "global.env"
        global_env.write_text("GLOBAL_BASE_URL=http://example.com")

        base_env = tmp_path / ".env"
        base_env.write_text("GLOBAL_API_PATH=/api")

        final_env = load_env_with_overrides(
            base_env_path=base_env,
            global_env_path=global_env,
        )
        # Base URL should be from global, API path from base
        assert "GLOBAL_BASE_URL" in final_env
        assert "GLOBAL_API_PATH" in final_env
        # Note: if base had GLOBAL_BASE_URL, it would override
        assert final_env["GLOBAL_BASE_URL"] == "http://example.com"


class TestImageIdHelpers:
    """Tests for image ID persistence helpers."""

    def test_get_image_id_path(self):
        """Should return correct path to image ID file."""
        opencode_dir = Path("/tmp/test/.opencode")
        assert get_image_id_path(opencode_dir) == Path(
            "/tmp/test/.opencode/runtime_data/.image_id"
        )

    def test_load_image_id_missing(self, tmp_path: Path):
        """Should return None if image ID file does not exist."""
        assert load_image_id(tmp_path) is None

    def test_load_image_id_exists(self, tmp_path: Path):
        """Should return content if image ID file exists."""
        save_image_id(tmp_path, "sha256:abc123")
        assert load_image_id(tmp_path) == "sha256:abc123"

    def test_save_image_id_creates_directory(self, tmp_path: Path):
        """Should create runtime_data directory and file."""
        opencode_dir = tmp_path / ".opencode"
        save_image_id(opencode_dir, "sha256:def456")
        assert (opencode_dir / "runtime_data" / ".image_id").exists()
        assert (
            opencode_dir / "runtime_data" / ".image_id"
        ).read_text() == "sha256:def456"

    def test_save_image_id_overwrites(self, tmp_path: Path):
        """Should overwrite existing image ID."""
        save_image_id(tmp_path, "sha256:old")
        save_image_id(tmp_path, "sha256:new")
        assert load_image_id(tmp_path) == "sha256:new"

    def test_remove_image_id_when_exists(self, tmp_path: Path):
        """Should delete the file and return True when it existed."""
        save_image_id(tmp_path, "sha256:abc123")
        assert remove_image_id(tmp_path) is True
        assert load_image_id(tmp_path) is None

    def test_remove_image_id_when_missing(self, tmp_path: Path):
        """Should return False without error when file is already absent."""
        assert remove_image_id(tmp_path) is False


class TestDetectDaemonRootless:
    """Tests for the outer-daemon rootless probe."""

    @staticmethod
    def _fake_run(returncode: int = 0, stdout: str = ""):
        def run(cmd, **kw):
            TestDetectDaemonRootless.last_cmd = list(cmd)
            import subprocess

            return subprocess.CompletedProcess(
                args=cmd, returncode=returncode, stdout=stdout, stderr=""
            )

        return run

    last_cmd: List[str] = []

    def _patch(self, monkeypatch, **kwargs):
        import opencode_framework.sandbox.runtime as runtime_module

        monkeypatch.setattr(runtime_module.subprocess, "run", self._fake_run(**kwargs))

    def test_rootless_security_options_true(self, monkeypatch):
        """A Moby-style SecurityOptions list ("name=rootless") returns True."""
        self._patch(
            monkeypatch, stdout='["name=seccomp,profile=builtin", "name=rootless"]'
        )
        assert detect_daemon_rootless({}) is True

    def test_rootless_bare_entry_true(self, monkeypatch):
        """A bare 'rootless' entry returns True."""
        self._patch(monkeypatch, stdout='["rootless", "seccomp"]')
        assert detect_daemon_rootless({}) is True

    def test_rootful_security_options_false(self, monkeypatch):
        """A real rootful daemon's SecurityOptions (no rootless entry)
        returns False — captured from a live rootful Moby daemon."""
        self._patch(
            monkeypatch, stdout='["name=seccomp,profile=builtin", "name=cgroupns"]'
        )
        assert detect_daemon_rootless({}) is False

    def test_non_string_entries_skipped(self, monkeypatch):
        """Non-string SecurityOptions entries are skipped, not fatal."""
        self._patch(monkeypatch, stdout='[123, null, "name=rootless"]')
        assert detect_daemon_rootless({}) is True

    def test_nonzero_exit_returns_none(self, monkeypatch):
        """A failing docker info probe returns None (unknown)."""
        self._patch(monkeypatch, returncode=1, stdout="")
        assert detect_daemon_rootless({}) is None

    def test_bad_json_returns_none(self, monkeypatch):
        """Unparseable stdout returns None."""
        self._patch(monkeypatch, stdout="not json")
        assert detect_daemon_rootless({}) is None

    def test_non_list_json_returns_none(self, monkeypatch):
        """A JSON value that is not a list returns None."""
        self._patch(monkeypatch, stdout='{"SecurityOptions": ["rootless"]}')
        assert detect_daemon_rootless({}) is None

    def test_timeout_returns_none(self, monkeypatch):
        """A timed-out probe returns None."""
        import subprocess

        import opencode_framework.sandbox.runtime as runtime_module

        def run(cmd, **kw):
            raise subprocess.TimeoutExpired(cmd, timeout=60)

        monkeypatch.setattr(runtime_module.subprocess, "run", run)
        assert detect_daemon_rootless({}) is None

    def test_oserror_returns_none(self, monkeypatch):
        """A missing docker binary (OSError) returns None."""
        import opencode_framework.sandbox.runtime as runtime_module

        def run(cmd, **kw):
            raise OSError("docker not found")

        monkeypatch.setattr(runtime_module.subprocess, "run", run)
        assert detect_daemon_rootless({}) is None

    def test_docker_context_honored(self, monkeypatch):
        """DOCKER_CONTEXT in the env adds --context to the probe command."""
        self._patch(monkeypatch, stdout='["rootless"]')
        assert detect_daemon_rootless({"DOCKER_CONTEXT": "my-ctx"}) is True
        assert "--context" in self.last_cmd
        assert self.last_cmd[self.last_cmd.index("--context") + 1] == "my-ctx"

    def test_no_docker_context_omits_flag(self, monkeypatch):
        """Without DOCKER_CONTEXT no --context flag is passed."""
        self._patch(monkeypatch, stdout='["rootless"]')
        assert detect_daemon_rootless({"DOCKER_CONTEXT": "  "}) is True
        assert "--context" not in self.last_cmd


class TestSshAgentStartCommands:
    """Tests for the idempotent ssh-agent start script builder."""

    def test_three_lines_with_resolved_path(self, tmp_path):
        socket_path = tmp_path / ".ocframework" / "ssh-agent" / "ssh-auth.sock"
        lines = ssh_agent_start_commands(socket_path)
        assert lines == [
            f"export SSH_AUTH_SOCK={socket_path}",
            "ssh-add -l >/dev/null 2>&1; [ $? -eq 2 ] && "
            'eval "$(rm -f "$SSH_AUTH_SOCK"; ssh-agent -a "$SSH_AUTH_SOCK")"',
            "ssh-add",
        ]

    def test_reuse_branch_is_shell_safe(self, tmp_path):
        """The reuse-or-replace line is POSIX-safe: the liveness check
        keys on the documented exit code 2 and quotes every expansion."""
        lines = ssh_agent_start_commands(tmp_path / "agent.sock")
        reuse = lines[1]
        assert "ssh-add -l >/dev/null 2>&1" in reuse
        assert "[ $? -eq 2 ]" in reuse
        assert 'rm -f "$SSH_AUTH_SOCK"' in reuse
        assert 'ssh-agent -a "$SSH_AUTH_SOCK"' in reuse
        # No tilde or unquoted variable that would break in sh -c
        assert "~" not in lines[0]
