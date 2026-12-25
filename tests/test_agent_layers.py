"""Tests for agent config layers: discovery, stubs, project layers."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from opencode_framework.agent.layers import (
    discover_global_layer,
    expected_global_auth_path,
    expected_global_env_path,
)
from opencode_framework.agent.registry import (
    DSH_FREEHAND_TOOL_SPEC,
    OPENCODE_TOOL_SPEC,
    QWEN_TOOL_SPEC,
)
from opencode_framework.agent.template import materialize, read_template_lock, sync


class TestExpectedGlobalEnvPath:
    """Tests for per-tool global .env path resolution."""

    def test_opencode_resolves_under_config_root(self, tmp_path):
        path = expected_global_env_path(
            OPENCODE_TOOL_SPEC, config_root=tmp_path, home=tmp_path / "unused"
        )
        assert path == tmp_path / "opencode" / ".env"

    def test_qwen_resolves_under_home(self, tmp_path):
        path = expected_global_env_path(
            QWEN_TOOL_SPEC, config_root=tmp_path / "unused", home=tmp_path
        )
        assert path == tmp_path / ".qwen" / ".env"

    def test_opencode_default_follows_xdg_config_root(self, tmp_path, monkeypatch):
        monkeypatch.delenv("SUDO_USER", raising=False)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
        path = expected_global_env_path(OPENCODE_TOOL_SPEC)
        assert path == tmp_path / "xdg-config" / "opencode" / ".env"


class TestDiscoverGlobalLayerOpencode:
    """Tests for opencode global layer discovery."""

    def test_finds_config_dir_and_auth_file(self, tmp_path):
        config_root = tmp_path / "config"
        data_home = tmp_path / "data"
        (config_root / "opencode").mkdir(parents=True)
        auth = data_home / "opencode" / "auth.json"
        auth.parent.mkdir(parents=True)
        auth.write_text("{}")

        layer = discover_global_layer(
            OPENCODE_TOOL_SPEC,
            config_root=config_root,
            data_home=data_home,
        )
        assert layer.global_found is True
        assert layer.global_path == str(config_root / "opencode")
        assert layer.auth_found is True
        assert layer.auth_path == str(auth)

    def test_missing_paths_reported_not_found(self, tmp_path):
        layer = discover_global_layer(
            OPENCODE_TOOL_SPEC,
            config_root=tmp_path / "empty-config",
            data_home=tmp_path / "empty-data",
        )
        assert layer.global_found is False
        assert layer.global_path is None
        assert layer.auth_found is False
        assert layer.auth_path is None


class TestDiscoverGlobalLayerQwen:
    """Tests for qwen global layer discovery."""

    def test_finds_global_settings_file(self, tmp_path):
        home = tmp_path / "home"
        settings = home / ".qwen" / "settings.json"
        settings.parent.mkdir(parents=True)
        settings.write_text("{}")

        layer = discover_global_layer(QWEN_TOOL_SPEC, home=home)
        assert layer.global_found is True
        assert layer.global_path == str(settings)
        assert layer.auth_found is False
        assert layer.auth_path is None

    def test_missing_settings_file_not_found(self, tmp_path):
        layer = discover_global_layer(QWEN_TOOL_SPEC, home=tmp_path)
        assert layer.global_found is False
        assert layer.global_path is None

    def test_uses_host_home_by_default(self, tmp_path, monkeypatch):
        monkeypatch.delenv("SUDO_USER", raising=False)
        monkeypatch.setenv("HOME", str(tmp_path))
        settings = tmp_path / ".qwen" / "settings.json"
        settings.parent.mkdir(parents=True)
        settings.write_text("{}")
        layer = discover_global_layer(QWEN_TOOL_SPEC)
        assert layer.global_found is True
        assert layer.global_path == str(settings)


class TestStubFallback:
    """Tests for framework stub path resolution."""

    def test_opencode_stub_path_derived_from_framework_repo(self, tmp_path):
        layer = discover_global_layer(
            OPENCODE_TOOL_SPEC,
            config_root=tmp_path,
            framework_repo_path=str(tmp_path),
        )
        assert layer.stub_path == str(
            tmp_path / "framework-config" / "opencode" / "stubs" / "stub-auth.json"
        )

    def test_qwen_stub_path_derived_from_framework_repo(self, tmp_path):
        layer = discover_global_layer(
            QWEN_TOOL_SPEC,
            home=tmp_path,
            framework_repo_path=str(tmp_path),
        )
        assert layer.stub_path == str(
            tmp_path / "framework-config" / "qwen" / "stubs" / "stub-qwen-settings.json"
        )

    def test_no_stub_path_without_framework_repo(self, tmp_path):
        layer = discover_global_layer(QWEN_TOOL_SPEC, home=tmp_path)
        assert layer.stub_path is None


class TestExpectedGlobalAuthPath:
    """Tests for auth path base resolution (opencode data home, dsh home)."""

    def test_dsh_resolves_under_home(self, tmp_path):
        path = expected_global_auth_path(
            DSH_FREEHAND_TOOL_SPEC,
            data_home=tmp_path / "unused-data",
            home=tmp_path,
        )
        assert path == tmp_path / ".dsh" / ".credentials.yaml"

    def test_opencode_resolves_under_data_home(self, tmp_path):
        path = expected_global_auth_path(
            OPENCODE_TOOL_SPEC,
            data_home=tmp_path,
            home=tmp_path / "unused-home",
        )
        assert path == tmp_path / "opencode" / "auth.json"

    def test_qwen_has_no_auth_layer(self, tmp_path):
        assert expected_global_auth_path(QWEN_TOOL_SPEC, home=tmp_path) is None


class TestDiscoverGlobalLayerDsh:
    """Tests for dsh global layer discovery (home patch + credentials)."""

    def test_finds_home_patch_and_credentials(self, tmp_path):
        home = tmp_path / "home"
        home_patch = home / ".dsh" / "cordis.patch.yml"
        credentials = home / ".dsh" / ".credentials.yaml"
        home_patch.parent.mkdir(parents=True)
        home_patch.write_text("{}")
        credentials.write_text("{}")

        layer = discover_global_layer(DSH_FREEHAND_TOOL_SPEC, home=home)
        assert layer.global_found is True
        assert layer.global_path == str(home_patch)
        assert layer.auth_found is True
        assert layer.auth_path == str(credentials)

    def test_missing_paths_reported_not_found(self, tmp_path):
        layer = discover_global_layer(DSH_FREEHAND_TOOL_SPEC, home=tmp_path / "empty")
        assert layer.global_found is False
        assert layer.global_path is None
        assert layer.auth_found is False
        assert layer.auth_path is None

    def test_home_patch_only_found_auth_missing(self, tmp_path):
        home = tmp_path / "home"
        home_patch = home / ".dsh" / "cordis.patch.yml"
        home_patch.parent.mkdir(parents=True)
        home_patch.write_text("{}")

        layer = discover_global_layer(DSH_FREEHAND_TOOL_SPEC, home=home)
        assert layer.global_found is True
        assert layer.auth_found is False
        assert layer.auth_path is None

    def test_stub_path_derived_from_framework_repo(self, tmp_path):
        layer = discover_global_layer(
            DSH_FREEHAND_TOOL_SPEC,
            home=tmp_path,
            framework_repo_path=str(tmp_path),
        )
        # The config-slot stub is the home patch; the credentials stub
        # rides separately via auth_stub_relpath.
        assert layer.stub_path == str(
            tmp_path / "framework-config" / "dsh" / "stubs" / "stub-cordis.patch.yml"
        )


class TestQwenProjectLayer:
    """The qwen project layer comes from the framework's project template.

    The old ``settings.json = {}`` stub is gone: ``init`` materializes
    the template (only-if-missing), ``reconfigure`` merges template
    updates into existing files (an old "{}" stub gains every key).
    """

    pytestmark = pytest.mark.skipif(
        shutil.which("git") is None,
        reason="git not installed",
    )

    @pytest.fixture
    def framework_repo(self, tmp_path: Path) -> Path:
        repo = tmp_path / "framework"
        repo.mkdir()
        template = repo / "framework-config" / "qwen" / "project-template"
        template.mkdir(parents=True)
        (template / "settings.json").write_text(
            json.dumps(
                {
                    "model": {"name": "${OCF_MAIN_MODEL}"},
                    "telemetry": {"enabled": False},
                },
                indent=2,
            )
            + "\n"
        )
        for args in (
            ["init"],
            ["config", "user.email", "test@example.com"],
            ["config", "user.name", "Test"],
            ["add", "-A"],
            ["-c", "commit.gpgsign=false", "commit", "-m", "t"],
        ):
            subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
        return repo

    def test_init_materializes_settings(self, framework_repo: Path, tmp_path: Path):
        config_dir = tmp_path / ".qwen"
        config_dir.mkdir()
        report = materialize(framework_repo, QWEN_TOOL_SPEC, config_dir)
        settings = json.loads((config_dir / "settings.json").read_text())
        assert settings["model"]["name"] == "${OCF_MAIN_MODEL}"
        assert report.lock_written is True

    def test_reconfigure_upgrades_legacy_stub(
        self, framework_repo: Path, tmp_path: Path
    ):
        """The pre-template "{}" stub gains every template key additively."""
        config_dir = tmp_path / ".qwen"
        config_dir.mkdir()
        (config_dir / "settings.json").write_text("{}\n")
        sync(framework_repo, QWEN_TOOL_SPEC, config_dir, apply=True)
        settings = json.loads((config_dir / "settings.json").read_text())
        assert settings["model"] == {"name": "${OCF_MAIN_MODEL}"}
        assert settings["telemetry"] == {"enabled": False}
        assert read_template_lock(config_dir) is not None

    def test_custom_user_values_survive_the_merge(
        self, framework_repo: Path, tmp_path: Path
    ):
        config_dir = tmp_path / ".qwen"
        config_dir.mkdir()
        (config_dir / "settings.json").write_text(
            json.dumps({"model": {"name": "custom-model"}}) + "\n"
        )
        sync(framework_repo, QWEN_TOOL_SPEC, config_dir, apply=True)
        settings = json.loads((config_dir / "settings.json").read_text())
        assert settings["model"]["name"] == "custom-model"
        assert settings["telemetry"] == {"enabled": False}
