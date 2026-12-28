"""Tests for interactive feature management and surgical config updates."""

import json
from pathlib import Path
from typing import List

import pytest

from opencode_framework.agent.registry import OPENCODE_TOOL_SPEC, get_tool_spec
from opencode_framework.config import ssh_dir_candidates
from opencode_framework.generators.templates import (
    DOCKER_ENV_COMMENT,
    DOCKER_HOST_ENV_LINE,
    DOCKER_HOST_LINE,
    GITCONFIG_MOUNT_LINE,
    GRADLE_ENV_COMMENT,
    GRADLE_OPTS_LINE,
    M2_SETTINGS_MOUNT_LINE,
    MODEL_STACK_COMMENT_LINES,
    MODEL_STACK_DEFAULTS,
    NPMRC_MOUNT_LINE,
    SSH_AGENT_MOUNT_LINE,
    SSH_AGENT_SOCK_ENV_LINE,
    SSH_MOUNT_LINE,
    TESTCONTAINERS_RYUK_ENV_LINE,
    TemplateHandler,
    managed_entrypoint,
    model_stack_env_lines,
    ssh_file_mount_line,
)
from opencode_framework.sandbox import features
from opencode_framework.sandbox.compose import ComposeGenerator
from opencode_framework.sandbox.devcontainer import DevcontainerGenerator


def _dc_with_features(*features: str) -> dict:
    """Build a devcontainer dict with the given optional features."""
    dc = {"features": {}}
    DevcontainerGenerator._add_optional_features(dc["features"], list(features))
    return dc


def _render_compose(
    repo_name: str,
    features: List[str],
    ports: List[str] = None,
    java_build_tools: List[str] = None,
    ssh_files: List[str] = None,
) -> str:
    return TemplateHandler.render_compose_template(
        repo_name, features, ports, java_build_tools, ssh_files=ssh_files
    )


def _render_compose_caps(
    repo_name: str,
    features: List[str],
    ports: List[str] = None,
    java_build_tools: List[str] = None,
) -> str:
    return TemplateHandler.render_compose_template(
        repo_name, features, ports, java_build_tools, docker_caps=True
    )


class TestDetect:
    """Tests for DevcontainerGenerator.detect."""

    def test_detects_no_features(self):
        dc = _dc_with_features()
        detected = DevcontainerGenerator.detect(dc)
        assert detected == []

    def test_detects_single_feature(self):
        for key in ("python", "nodejs", "java"):
            dc = _dc_with_features(key)
            detected = DevcontainerGenerator.detect(dc)
            assert detected == [key]

    def test_detects_docker_feature(self):
        dc = _dc_with_features("docker")
        detected = DevcontainerGenerator.detect(dc)
        assert "docker" in detected

    def test_ssh_never_detected_from_devcontainer(self):
        """The ssh feature has no devcontainer footprint (ssh ships with
        common-utils); its state lives in the compose per-file mounts,
        so detect() never reports it — even for harnesses whose apt
        entry still carries the legacy openssh-client marker."""
        dc = _dc_with_features("ssh")
        dc["features"][DevcontainerGenerator.APT_PACKAGES_FEATURE_URL] = {
            "packages": "ripgrep,openssh-client"
        }
        detected = DevcontainerGenerator.detect(dc)
        assert detected == []

    def test_ssh_not_detected_without_package(self):
        dc = _dc_with_features("python")
        detected = DevcontainerGenerator.detect(dc)
        assert "ssh" not in detected

    def test_detects_all_features(self):
        dc = _dc_with_features("docker", "python", "nodejs", "java")
        detected = DevcontainerGenerator.detect(dc)
        assert set(detected) == {"docker", "python", "nodejs", "java"}

    def test_detect_legacy_dind_as_docker(self):
        """Legacy docker-in-docker:2 URL should be reported as docker feature."""
        dc = {
            "features": {
                DevcontainerGenerator.LEGACY_DIND_FEATURE_URL: {"version": "latest"},
                DevcontainerGenerator.FEATURE_URL_MAP["python"]: {},
            }
        }
        detected = DevcontainerGenerator.detect(dc)
        assert "docker" in detected
        assert "python" in detected

    def test_detect_order_follows_catalog(self):
        dc = _dc_with_features("java", "python", "docker")
        detected = DevcontainerGenerator.detect(dc)
        assert "python" in detected
        assert "java" in detected
        assert "docker" in detected

    def test_detect_preserves_unknown_features(self):
        """Detect should ignore features it doesn't manage."""
        dc = {
            "features": {
                "ghcr.io/some/other/feature:1": {"foo": "bar"},
                DevcontainerGenerator.FEATURE_URL_MAP["python"]: {},
            }
        }
        detected = DevcontainerGenerator.detect(dc)
        assert detected == ["python"]

    def test_detect_handles_missing_features_key(self):
        detected = DevcontainerGenerator.detect({})
        assert detected == []

    def test_detect_handles_non_dict_features(self):
        detected = DevcontainerGenerator.detect({"features": "not a dict"})
        assert detected == []

    def test_detect_build_tools_maven_only(self):
        dc = _dc_with_features("java")
        dc["features"][DevcontainerGenerator.FEATURE_URL_MAP["java"]][
            "installMaven"
        ] = True
        dc["features"][DevcontainerGenerator.FEATURE_URL_MAP["java"]][
            "installGradle"
        ] = False
        tools = DevcontainerGenerator.detect_build_tools(dc)
        assert tools == ["maven"]

    def test_detect_build_tools_gradle_only(self):
        dc = _dc_with_features("java")
        dc["features"][DevcontainerGenerator.FEATURE_URL_MAP["java"]][
            "installMaven"
        ] = False
        dc["features"][DevcontainerGenerator.FEATURE_URL_MAP["java"]][
            "installGradle"
        ] = True
        tools = DevcontainerGenerator.detect_build_tools(dc)
        assert tools == ["gradle"]

    def test_detect_build_tools_both(self):
        dc = _dc_with_features("java")
        dc["features"][DevcontainerGenerator.FEATURE_URL_MAP["java"]][
            "installMaven"
        ] = True
        dc["features"][DevcontainerGenerator.FEATURE_URL_MAP["java"]][
            "installGradle"
        ] = True
        tools = DevcontainerGenerator.detect_build_tools(dc)
        assert tools == ["maven", "gradle"]

    def test_detect_build_tools_none_explicit(self):
        dc = _dc_with_features("java")
        dc["features"][DevcontainerGenerator.FEATURE_URL_MAP["java"]][
            "installMaven"
        ] = False
        dc["features"][DevcontainerGenerator.FEATURE_URL_MAP["java"]][
            "installGradle"
        ] = False
        tools = DevcontainerGenerator.detect_build_tools(dc)
        assert tools == []

    def test_detect_build_tools_no_flags_returns_empty(self):
        """Java present but no build flags → no tools (no compat default)."""
        dc = _dc_with_features("java")
        tools = DevcontainerGenerator.detect_build_tools(dc)
        assert tools == []

    def test_detect_build_tools_no_java(self):
        dc = _dc_with_features("python")
        tools = DevcontainerGenerator.detect_build_tools(dc)
        assert tools == []

    def test_detect_build_tools_mixed_features(self):
        dc = _dc_with_features("python", "java", "nodejs")
        dc["features"][DevcontainerGenerator.FEATURE_URL_MAP["java"]][
            "installGradle"
        ] = True
        tools = DevcontainerGenerator.detect_build_tools(dc)
        assert tools == ["gradle"]


class TestReconcile:
    """Tests for DevcontainerGenerator._reconcile_java_build_tools."""

    def test_reconcile_maven_only(self):
        dc = _dc_with_features("java")
        DevcontainerGenerator._reconcile_java_build_tools(dc["features"], ["maven"])
        java_url = DevcontainerGenerator.FEATURE_URL_MAP["java"]
        assert dc["features"][java_url]["installMaven"] is True
        assert dc["features"][java_url]["installGradle"] is False

    def test_reconcile_gradle_only(self):
        dc = _dc_with_features("java")
        DevcontainerGenerator._reconcile_java_build_tools(dc["features"], ["gradle"])
        java_url = DevcontainerGenerator.FEATURE_URL_MAP["java"]
        assert dc["features"][java_url]["installMaven"] is False
        assert dc["features"][java_url]["installGradle"] is True

    def test_reconcile_both(self):
        dc = _dc_with_features("java")
        DevcontainerGenerator._reconcile_java_build_tools(
            dc["features"], ["maven", "gradle"]
        )
        java_url = DevcontainerGenerator.FEATURE_URL_MAP["java"]
        assert dc["features"][java_url]["installMaven"] is True
        assert dc["features"][java_url]["installGradle"] is True

    def test_reconcile_none(self):
        dc = _dc_with_features("java")
        DevcontainerGenerator._reconcile_java_build_tools(dc["features"], [])
        java_url = DevcontainerGenerator.FEATURE_URL_MAP["java"]
        assert dc["features"][java_url]["installMaven"] is False
        assert dc["features"][java_url]["installGradle"] is False

    def test_reconcile_preserves_existing_params(self):
        dc = _dc_with_features("java")
        java_url = DevcontainerGenerator.FEATURE_URL_MAP["java"]
        dc["features"][java_url]["version"] = "21"
        dc["features"][java_url]["custom"] = "keep"
        DevcontainerGenerator._reconcile_java_build_tools(dc["features"], ["gradle"])
        assert dc["features"][java_url]["version"] == "21"
        assert dc["features"][java_url]["custom"] == "keep"
        assert dc["features"][java_url]["installMaven"] is False
        assert dc["features"][java_url]["installGradle"] is True

    def test_reconcile_none_java_not_in_features(self):
        """No change when Java feature not present."""
        dc = {"features": {}}
        DevcontainerGenerator._reconcile_java_build_tools(dc["features"], ["maven"])
        java_url = DevcontainerGenerator.FEATURE_URL_MAP["java"]
        assert java_url not in dc["features"]


class TestApplyDelta:
    """Tests for DevcontainerGenerator.apply_delta."""

    def test_add_feature(self):
        dc = {"features": {}}
        DevcontainerGenerator.apply_delta(dc, add=["python"], remove=[])
        assert DevcontainerGenerator.FEATURE_URL_MAP["python"] in dc["features"]

    def test_remove_feature(self):
        dc = _dc_with_features("python")
        DevcontainerGenerator.apply_delta(dc, add=[], remove=["python"])
        assert DevcontainerGenerator.FEATURE_URL_MAP["python"] not in dc["features"]

    def test_preserves_unrelated_features(self):
        """Custom features and params must survive a delta."""
        custom_url = "ghcr.io/some/custom:1"
        dc = {"features": {custom_url: {"token": "secret"}}}
        DevcontainerGenerator.apply_delta(dc, add=["python"], remove=[])
        assert custom_url in dc["features"]
        assert dc["features"][custom_url] == {"token": "secret"}

    def test_preserves_custom_feature_params_on_toggle(self):
        """Removing one feature must not reset another's params."""
        dc = _dc_with_features("python", "java")
        python_url = DevcontainerGenerator.FEATURE_URL_MAP["python"]
        dc["features"][python_url]["version"] = "3.11"
        DevcontainerGenerator.apply_delta(dc, add=[], remove=["java"])
        assert dc["features"][python_url]["version"] == "3.11"

    def test_apply_delta_returns_same_object(self):
        """apply_delta mutates and returns the passed-in dict."""
        dc = {"features": {}}
        result = DevcontainerGenerator.apply_delta(dc, add=["python"], remove=[])
        assert result is dc

    def test_apply_delta_creates_features_key_if_missing(self):
        dc = {}
        DevcontainerGenerator.apply_delta(dc, add=["python"], remove=[])
        assert "features" in dc
        assert DevcontainerGenerator.FEATURE_URL_MAP["python"] in dc["features"]

    def test_apply_delta_ssh_is_noop(self):
        """ssh has no devcontainer footprint: add/remove leave the
        features dict untouched (including a legacy harness's
        openssh-client marker, which stays to avoid pointless
        rebuilds)."""
        dc = _dc_with_features("docker", "ssh")
        DevcontainerGenerator._merge_apt_packages(dc["features"], ["openssh-client"])
        DevcontainerGenerator.apply_delta(dc, add=[], remove=["ssh"])
        entry = dc["features"][DevcontainerGenerator.APT_PACKAGES_FEATURE_URL]
        packages = entry["packages"].split(",")
        assert "docker.io" in packages
        assert "openssh-client" in packages


class TestRebuildFeatures:
    """Tests for ComposeGenerator.rebuild_features."""

    REPO = "myrepo"

    @pytest.fixture(autouse=True)
    def _deterministic_ssh_probe(self, monkeypatch):
        """Pin the host ~/.ssh probe for both render and reconcile paths."""
        probe = lambda enabled: "/home/alice/.ssh" if enabled else ""  # noqa: E731
        monkeypatch.setattr(
            "opencode_framework.generators.templates.host_ssh_dir_path", probe
        )
        monkeypatch.setattr(
            "opencode_framework.sandbox.compose.host_ssh_dir_path", probe
        )

    def _rebuild(
        self,
        text: str,
        features: List[str],
        java_build_tools: List[str] = None,
        ssh_files: List[str] = None,
    ) -> str:
        return ComposeGenerator.rebuild_features(
            text,
            self.REPO,
            features,
            java_build_tools=java_build_tools,
            ssh_files=ssh_files,
        )

    def assert_managed(
        self,
        text: str,
        features: List[str],
        java_build_tools: List[str] = None,
        ssh_files: List[str] = None,
    ) -> None:
        has_docker = "docker" in features
        assert ("    privileged: true" in text.split("\n")) is False
        assert ("    init: true" in text.split("\n")) is True
        assert "docker-init.sh" not in text
        assert ("seccomp=unconfined" in text) is has_docker
        assert ("/dev/fuse" in text) is has_docker
        # Managed sandbox-interior Docker API endpoint entry accompanies
        # the docker feature, as does the unprivileged-Ryuk reaper entry
        assert (DOCKER_HOST_ENV_LINE in text) is has_docker
        assert (TESTCONTAINERS_RYUK_ENV_LINE in text) is has_docker
        # The Ryuk entry rides directly after DOCKER_HOST (fresh render
        # and reconciler must agree on the position).
        if has_docker:
            host_idx = text.index(DOCKER_HOST_ENV_LINE)
            ryuk_idx = text.index(TESTCONTAINERS_RYUK_ENV_LINE)
            assert ryuk_idx > host_idx
        # Docker data-root volume is pinned at the rootless data root
        assert (
            f"docker-{self.REPO}-opencode:/home/vscode/.local/share/docker" in text
        ) is has_docker
        # Python venv volume is mounted at ${OCF_LOCAL_REPO_ROOT:-${PWD}}/.venv
        assert (
            f"venv-{self.REPO}-opencode:${{OCF_LOCAL_REPO_ROOT:-${{PWD}}}}/.venv"
            in text
        ) is ("python" in features)
        # Maven m2 volume is mounted at /home/${REMOTE_USER}/.m2
        assert (f"m2-{self.REPO}-opencode:/home/${{REMOTE_USER}}/.m2" in text) is (
            "java" in features and ("maven" in (java_build_tools or []))
        )
        # Gradle home volume is mounted at /home/${REMOTE_USER}/.gradle
        assert (
            f"gradle-{self.REPO}-opencode:/home/${{REMOTE_USER}}/.gradle" in text
        ) is ("java" in features and ("gradle" in (java_build_tools or [])))
        # Host ~/.npmrc mirror mount is tool-agnostic and always present
        assert NPMRC_MOUNT_LINE in text
        # Host ~/.gitconfig mirror mount is tool-agnostic and always present
        assert GITCONFIG_MOUNT_LINE in text
        # ssh per-file mounts accompany the ssh feature plus a
        # non-empty allowlist; the legacy whole-directory line is gone
        listed = list(ssh_files or [])
        assert (bool(listed) and "ssh" in features) is (
            bool(listed) and all(ssh_file_mount_line(rel) in text for rel in listed)
        )
        assert SSH_MOUNT_LINE not in text
        # Managed ssh-agent forwarding footprint is always present
        # (not feature-gated, static compose lines)
        assert SSH_AGENT_MOUNT_LINE in text
        assert SSH_AGENT_SOCK_ENV_LINE in text
        # The agent mount is the last managed mount, after any ssh
        # per-file lines (fresh-render order)
        if listed and "ssh" in features:
            assert text.index(ssh_file_mount_line(listed[0])) < text.index(
                SSH_AGENT_MOUNT_LINE
            )
        # Host ~/.m2/settings.xml mirror mount accompanies the Maven feature
        assert (M2_SETTINGS_MOUNT_LINE in text) is (
            "java" in features and ("maven" in (java_build_tools or []))
        )
        if (
            "python" in features
            or (
                "java" in features
                and (
                    "maven" in (java_build_tools or [])
                    or "gradle" in (java_build_tools or [])
                )
            )
            or has_docker
        ):
            assert "\nvolumes:" in text
        else:
            assert "\nvolumes:" not in text

    def test_no_change_roundtrip(self):
        for feats, ssh_files in (
            ([], None),
            (["python"], None),
            (["java"], None),
            (["docker"], None),
            (["python", "java"], None),
            (["python", "java", "docker"], None),
            (["nodejs"], None),
            (["ssh"], ["config", "known_hosts"]),
            (["python", "ssh"], ["config"]),
        ):
            text = _render_compose(self.REPO, feats, ssh_files=ssh_files)
            rebuilt = self._rebuild(text, feats, ssh_files=ssh_files)
            self.assert_managed(rebuilt, feats, ssh_files=ssh_files)

    def test_ssh_render_rebuild_byte_identical(self):
        """A fresh render with ssh files survives the reconciler
        unchanged (reconcile-clean, like the entrypoint contract)."""
        text = _render_compose(
            self.REPO, ["ssh"], ssh_files=["config", "sub/known_hosts"]
        )
        assert (
            self._rebuild(text, ["ssh"], ssh_files=["config", "sub/known_hosts"])
            == text
        )

    def test_idempotent(self):
        """Applying the same feature set twice yields identical output."""
        for feats in (
            [],
            ["python"],
            ["java"],
            ["java", "docker"],
            ["python", "java", "docker"],
        ):
            text = _render_compose(self.REPO, feats)
            once = self._rebuild(text, feats)
            twice = self._rebuild(once, feats)
            assert once == twice, f"Not idempotent for {feats}"

    def test_add_python_to_empty(self):
        text = _render_compose(self.REPO, [])
        rebuilt = self._rebuild(text, ["python"])
        self.assert_managed(rebuilt, ["python"])
        assert f"  venv-{self.REPO}-opencode:" in rebuilt.split("\n")

    def test_remove_python(self):
        text = _render_compose(self.REPO, ["python"])
        rebuilt = self._rebuild(text, [])
        self.assert_managed(rebuilt, [])
        assert f"venv-{self.REPO}-opencode:" not in rebuilt
        assert "\nvolumes:" not in rebuilt

    def test_toggle_docker_on(self):
        text = _render_compose(self.REPO, [])
        rebuilt = self._rebuild(text, ["docker"])
        assert managed_entrypoint("opencode", True) in rebuilt
        assert '["opencode"]' not in rebuilt
        assert "seccomp=unconfined" in rebuilt
        assert (
            f"docker-{self.REPO}-opencode:/home/vscode/.local/share/docker" in rebuilt
        )

    def test_docker_entrypoint_managed(self):
        """Entrypoint is a managed line: docker on installs the engine
        starter wrapper, docker off restores the plain binary, and
        legacy values are rewritten in both directions."""
        plain = json.dumps(["opencode"])
        wrapper = managed_entrypoint("opencode", True)
        assert plain in _render_compose(self.REPO, [])
        assert wrapper not in _render_compose(self.REPO, [])
        # Fresh render and rebuild agree byte-for-byte (reconcile-clean).
        text = _render_compose(self.REPO, ["docker"])
        assert wrapper in text
        assert self._rebuild(text, ["docker"]) == text
        # A legacy plain entrypoint is rewritten on rebuild with docker on.
        rebuilt = self._rebuild(_render_compose(self.REPO, []), ["docker"])
        assert wrapper in rebuilt
        # Toggling docker off restores the plain entrypoint.
        assert plain in self._rebuild(rebuilt, [])

    def test_docker_entrypoint_compose_escaping(self):
        """The wrapper doubles every runtime $ (compose interpolation
        escape) and stays a JSON flow sequence — valid YAML."""
        wrapper = managed_entrypoint("opencode", True)
        lst = json.loads(wrapper)
        assert lst[0] == "/bin/sh"
        assert lst[1] == "-c"
        assert lst[3] == "--"
        assert lst[4] == "opencode"
        # File form: $$ survives inside the JSON string.
        assert lst[2].endswith('exec "$${@:-opencode}"')
        # Runtime form (compose unescapes $$ -> $): the engine starter
        # runs before the agent, with a bare-binary fallback.
        runtime = lst[2].replace("$$", "$")
        assert 'exec "${@:-opencode}"' in runtime
        assert "/usr/local/bin/ocf-dockerd-start" in runtime

    def test_toggle_docker_off(self):
        text = _render_compose(self.REPO, ["docker"])
        rebuilt = self._rebuild(text, [])
        assert '["opencode"]' in rebuilt
        assert "seccomp=unconfined" not in rebuilt
        assert f"docker-{self.REPO}-opencode" not in rebuilt

    def test_toggle_ssh_on(self):
        text = _render_compose(self.REPO, [])
        rebuilt = self._rebuild(text, ["ssh"], ssh_files=["config"])
        assert ssh_file_mount_line("config") in rebuilt
        assert GITCONFIG_MOUNT_LINE in rebuilt

    def test_toggle_ssh_off(self):
        text = _render_compose(self.REPO, ["ssh"], ssh_files=["config"])
        rebuilt = self._rebuild(text, [], ssh_files=[])
        assert "OCF_SSH_DIR_PATH}/config" not in rebuilt
        assert SSH_MOUNT_LINE not in rebuilt

    def test_ssh_files_untouched_when_none_passed(self):
        """ssh_files=None leaves the ssh mounts as-is (ports contract)."""
        text = _render_compose(self.REPO, ["ssh"], ssh_files=["config"])
        rebuilt = self._rebuild(text, ["ssh"])
        assert ssh_file_mount_line("config") in rebuilt

    def test_ssh_files_omitted_when_host_dir_missing(self, monkeypatch):
        """No /dev/null fallback: the lines are dropped when ~/.ssh is
        absent."""
        monkeypatch.setattr(
            "opencode_framework.generators.templates.host_ssh_dir_path",
            lambda enabled: "",
        )
        monkeypatch.setattr(
            "opencode_framework.sandbox.compose.host_ssh_dir_path", lambda enabled: ""
        )
        text = _render_compose(self.REPO, ["ssh"], ssh_files=["config"])
        assert "OCF_SSH_DIR_PATH}/config" not in text
        rebuilt = self._rebuild(text, ["ssh"], ssh_files=["config"])
        assert "OCF_SSH_DIR_PATH}/config" not in rebuilt

    def test_legacy_ssh_dir_mount_stripped_on_rebuild(self):
        """A pre-change harness's whole-directory ~/.ssh mount is
        replaced by the reconciled per-file mounts."""
        text = _render_compose(self.REPO, ["python"]) + ""
        text = text.replace(
            "    entrypoint:",
            f"{SSH_MOUNT_LINE}\n    entrypoint:",
        )
        assert SSH_MOUNT_LINE in text
        rebuilt = self._rebuild(text, ["ssh"], ssh_files=["config"])
        assert SSH_MOUNT_LINE not in rebuilt
        assert ssh_file_mount_line("config") in rebuilt

    def test_legacy_ssh_dir_mount_gone_when_disabled(self):
        """Disabling ssh also removes the legacy whole-directory line."""
        text = _render_compose(self.REPO, ["python"]).replace(
            "    entrypoint:",
            f"{SSH_MOUNT_LINE}\n    entrypoint:",
        )
        rebuilt = self._rebuild(text, [], ssh_files=[])
        assert SSH_MOUNT_LINE not in rebuilt
        assert "OCF_SSH_DIR_PATH" not in rebuilt

    def test_detect_ssh_files_roundtrip(self):
        """detect_ssh_files parses the managed per-file lines back into
        the allowlist."""
        text = _render_compose(
            self.REPO, ["ssh"], ssh_files=["config", "sub/known_hosts"]
        )
        assert ComposeGenerator.detect_ssh_files(text) == [
            "config",
            "sub/known_hosts",
        ]
        assert ComposeGenerator.detect_ssh_files(_render_compose(self.REPO, [])) == []
        legacy = _render_compose(self.REPO, []).replace(
            "    entrypoint:",
            f"{SSH_MOUNT_LINE}\n    entrypoint:",
        )
        assert ComposeGenerator.detect_ssh_files(legacy) == []

    def test_legacy_harness_gains_gitconfig_mount(self):
        """A pre-gitconfig compose gains the mirror line on any rebuild."""
        text = _render_compose(self.REPO, ["python"]).replace(
            GITCONFIG_MOUNT_LINE + "\n", ""
        )
        assert GITCONFIG_MOUNT_LINE not in text
        rebuilt = self._rebuild(text, ["python"])
        assert GITCONFIG_MOUNT_LINE in rebuilt

    def test_legacy_dind_stripped_on_rebuild(self):
        """Legacy DinD footprint (privileged + docker-init entrypoint) is stripped."""
        # Simulate old compose with DinD footprint
        text = _render_compose(self.REPO, [])
        legacy_ep = '["/usr/local/share/docker-init.sh", "opencode"]'
        text = text.replace(
            '    entrypoint: ["opencode"]',
            f"    privileged: true\n    entrypoint: {legacy_ep}",
        )
        text = text.replace(
            "    entrypoint:",
            f"      - docker-{self.REPO}-opencode:/var/lib/docker\n    entrypoint:",
        )
        rebuilt = self._rebuild(text, [])
        assert "privileged" not in rebuilt
        assert "docker-init.sh" not in rebuilt
        assert f"docker-{self.REPO}-opencode:/var/lib/docker" not in rebuilt
        assert '["opencode"]' in rebuilt

    def test_legacy_remote_user_graph_root_migrated(self):
        """Pre-wrapper podman-era graph-root mount (REMOTE_USER-relative
        home) is rewritten to the current pinned /home/vscode data root."""
        text = _render_compose(self.REPO, ["docker"]).replace(
            "/home/vscode/.local/share/docker",
            "/home/${REMOTE_USER}/.local/share/containers",
        )
        rebuilt = self._rebuild(text, ["docker"])
        assert "/home/${REMOTE_USER}/.local/share/containers" not in rebuilt
        assert f"docker-{self.REPO}-opencode:/home/vscode/.local/share/docker" in (
            rebuilt
        )

    def test_all_transitions_consistent(self):
        """Every add/remove transition must match the rendered target."""
        sets = [
            [],
            ["python"],
            ["java"],
            ["docker"],
            ["python", "java"],
            ["python", "java", "docker"],
        ]
        for src in sets:
            for dst in sets:
                rebuilt = self._rebuild(_render_compose(self.REPO, src), dst)
                self.assert_managed(rebuilt, dst)

    def test_preserves_manual_env_var(self):
        """User-added environment lines must survive rebuild."""
        text = _render_compose(self.REPO, [])
        text = text.replace(
            "      - XDG_CACHE_HOME=${XDG_CACHE_HOME:-/${REMOTE_USER}/.cache}",
            "      - XDG_CACHE_HOME=${XDG_CACHE_HOME:-/${REMOTE_USER}/.cache}"
            "\n      - MY_CUSTOM=keepme",
            1,
        )
        rebuilt = self._rebuild(text, ["python", "docker"])
        assert "MY_CUSTOM=keepme" in rebuilt

    def test_preserves_user_top_level_volume(self):
        """A user-defined top-level volume must survive alongside managed ones."""
        text = _render_compose(self.REPO, ["python"])
        text = text.replace(
            "volumes:\n  venv-myrepo-opencode:",
            "volumes:\n  user-keepvol:\n  venv-myrepo-opencode:",
        )
        rebuilt = self._rebuild(
            text, ["python", "java", "docker"], java_build_tools=["maven"]
        )
        assert "  user-keepvol:" in rebuilt.split("\n")
        assert "  venv-myrepo-opencode:" in rebuilt.split("\n")
        assert "  m2-myrepo-opencode:" in rebuilt.split("\n")

    def test_volumes_header_not_duplicated(self):
        """Rebuilding must not create two top-level volumes: keys."""
        text = _render_compose(self.REPO, ["python"])
        rebuilt = self._rebuild(text, ["python", "java"])
        assert rebuilt.count("\nvolumes:") == 1

    def test_service_volumes_key_not_confused(self):
        """The indented service-level 'volumes:' key must not receive top-level keys."""
        text = _render_compose(self.REPO, [])
        rebuilt = self._rebuild(text, ["python"])
        lines = rebuilt.split("\n")
        svc_idx = next(
            i
            for i, ln in enumerate(lines)
            if ln.strip() == "volumes:" and ln.startswith(" ")
        )
        # the line after a service-level volumes: key must be a mount,
        # not a top-level key
        assert lines[svc_idx + 1].startswith("      - ")

    def test_gradle_mount_adds_gradle_volume_to_managed_lines(self):
        """Gradle mount is added to managed_lines and thus stripped/re-added."""
        # Render with gradle, then rebuild with maven only
        text = _render_compose(self.REPO, ["java"], java_build_tools=["gradle"])
        rebuilt = self._rebuild(text, ["java"], java_build_tools=["maven"])
        # gradle mount should be removed (no longer in maven set)
        assert "gradle-" not in rebuilt

    def test_gradle_rebuild_from_maven_to_gradle(self):
        """Transition from maven to gradle replaces m2 with gradle mount."""
        text = _render_compose(self.REPO, ["java"], java_build_tools=["maven"])
        rebuilt = self._rebuild(text, ["java"], java_build_tools=["gradle"])
        assert "m2-" not in rebuilt
        assert "gradle-" in rebuilt

    def test_gradle_rebuild_from_gradle_to_maven(self):
        """Transition from gradle to maven replaces gradle with m2 mount."""
        text = _render_compose(self.REPO, ["java"], java_build_tools=["gradle"])
        rebuilt = self._rebuild(text, ["java"], java_build_tools=["maven"])
        assert "gradle-" not in rebuilt
        assert "m2-" in rebuilt

    def test_gradle_rebuild_from_maven_to_both(self):
        """Adding gradle to maven keeps both mounts."""
        text = _render_compose(self.REPO, ["java"], java_build_tools=["maven"])
        rebuilt = self._rebuild(text, ["java"], java_build_tools=["maven", "gradle"])
        assert "m2-" in rebuilt
        assert "gradle-" in rebuilt

    def test_gradle_rebuild_from_gradle_to_both(self):
        """Adding maven to gradle keeps both mounts."""
        text = _render_compose(self.REPO, ["java"], java_build_tools=["gradle"])
        rebuilt = self._rebuild(text, ["java"], java_build_tools=["maven", "gradle"])
        assert "m2-" in rebuilt
        assert "gradle-" in rebuilt

    def test_java_rebuild_to_empty_tools_removes_mounts(self):
        """Rebuilding java with empty build tools strips existing tool mounts."""
        text = _render_compose(
            self.REPO, ["java"], java_build_tools=["maven", "gradle"]
        )
        rebuilt = self._rebuild(text, ["java"], java_build_tools=[])
        self.assert_managed(rebuilt, ["java"], [])
        assert f"m2-{self.REPO}-opencode:/home" not in rebuilt
        assert f"gradle-{self.REPO}-opencode:/home" not in rebuilt

    def test_rebuild_features_accepts_java_build_tools_kwarg(self):
        """rebuild_features must accept java_build_tools as a keyword argument."""
        text = _render_compose(self.REPO, ["java"])
        rebuilt = ComposeGenerator.rebuild_features(
            text, self.REPO, ["java"], java_build_tools=["gradle"]
        )
        assert "gradle-" in rebuilt

    def test_legacy_repo_relative_venv_mount_migrated(self):
        """Pre-OCF_LOCAL_REPO_ROOT files: legacy venv line stripped and re-added."""
        text = _render_compose(self.REPO, ["python"])
        legacy = text.replace(
            f"venv-{self.REPO}-opencode:${{OCF_LOCAL_REPO_ROOT:-${{PWD}}}}/.venv",
            f"venv-{self.REPO}-opencode:/{self.REPO}/.venv",
        )
        rebuilt = ComposeGenerator.rebuild_features(legacy, self.REPO, ["python"])
        assert f"venv-{self.REPO}-opencode:/{self.REPO}/.venv" not in rebuilt
        assert (
            f"venv-{self.REPO}-opencode:${{OCF_LOCAL_REPO_ROOT:-${{PWD}}}}/.venv"
            in rebuilt
        )

    def test_rebuild_upgrades_legacy_without_npmrc_mount(self):
        """Harnesses generated before the npmrc mount get it on rebuild."""
        text = _render_compose(self.REPO, ["python"])
        legacy = "\n".join(
            line for line in text.split("\n") if line != NPMRC_MOUNT_LINE
        )
        assert NPMRC_MOUNT_LINE not in legacy

        rebuilt = self._rebuild(legacy, ["python"])
        assert NPMRC_MOUNT_LINE in rebuilt
        assert rebuilt.count("OCF_NPMRC_PATH") == 1

    def test_rebuild_drops_m2_settings_mount_when_maven_removed(self):
        """Disabling Maven strips the settings.xml mirror mount."""
        text = _render_compose(self.REPO, ["java"], java_build_tools=["maven"])
        assert M2_SETTINGS_MOUNT_LINE in text

        rebuilt = self._rebuild(text, ["java"], java_build_tools=["gradle"])
        assert M2_SETTINGS_MOUNT_LINE not in rebuilt


class TestRebuildFeaturesCapsMode:
    """Tests for the docker feature's caps mode in rebuild_features.

    Both modes' managed lines are always stripped, so a mode flip
    reconciles cleanly in either direction and a stale (pre-caps)
    harness converges to caps mode on a rootless outer daemon.
    """

    REPO = "myrepo"

    def test_standard_to_caps_flip(self):
        """Rebuilding a standard harness with docker_caps=True yields the
        caps security block and the /var/lib/docker data root."""
        text = _render_compose(self.REPO, ["docker"])
        assert "SYS_ADMIN" not in text

        rebuilt = ComposeGenerator.rebuild_features(
            text, self.REPO, ["docker"], docker_caps=True
        )
        assert "      - SYS_ADMIN" in rebuilt
        assert "      - NET_ADMIN" in rebuilt
        assert "      - SYS_PTRACE" in rebuilt
        assert f"docker-{self.REPO}-opencode:/var/lib/docker" in rebuilt
        assert (
            f"docker-{self.REPO}-opencode:/home/vscode/.local/share/docker"
            not in rebuilt
        )

    def test_caps_to_standard_flip(self):
        """Rebuilding a caps harness with docker_caps=False yields the
        cap-free security block and the rootless Docker data root."""
        text = _render_compose_caps(self.REPO, ["docker"])
        assert "SYS_ADMIN" in text

        rebuilt = ComposeGenerator.rebuild_features(
            text, self.REPO, ["docker"], docker_caps=False
        )
        assert "SYS_ADMIN" not in rebuilt
        assert "NET_ADMIN" not in rebuilt
        assert "SYS_PTRACE" not in rebuilt
        assert (
            f"docker-{self.REPO}-opencode:/home/vscode/.local/share/docker" in rebuilt
        )
        assert "/var/lib/docker" not in rebuilt

    def test_stale_harness_converges_to_caps(self):
        """A pre-caps harness rebuilt with docker_caps=True converges to
        the exact fresh caps render (byte identity)."""
        stale = _render_compose(self.REPO, ["docker", "python"])
        rebuilt = ComposeGenerator.rebuild_features(
            stale, self.REPO, ["docker", "python"], docker_caps=True
        )
        fresh = _render_compose_caps(self.REPO, ["docker", "python"])
        assert rebuilt == fresh

    def test_stale_harness_converges_to_standard(self):
        """A caps harness rebuilt with docker_caps=False converges to the
        exact fresh standard render (byte identity)."""
        stale = _render_compose_caps(self.REPO, ["docker", "python"])
        rebuilt = ComposeGenerator.rebuild_features(
            stale, self.REPO, ["docker", "python"], docker_caps=False
        )
        fresh = _render_compose(self.REPO, ["docker", "python"])
        assert rebuilt == fresh

    def test_caps_mode_flip_idempotent(self):
        """Applying the same mode twice yields identical output."""
        text = _render_compose(self.REPO, ["docker"])
        once = ComposeGenerator.rebuild_features(
            text, self.REPO, ["docker"], docker_caps=True
        )
        twice = ComposeGenerator.rebuild_features(
            once, self.REPO, ["docker"], docker_caps=True
        )
        assert once == twice

    def test_legacy_remote_user_graph_root_stripped_in_caps_mode(self):
        """The pre-wrapper /home/${REMOTE_USER}/.local/share/containers
        mount is stripped and re-injected at the caps target."""
        legacy_mount = (
            f"      - docker-{self.REPO}-opencode:"
            "/home/${REMOTE_USER}/.local/share/containers"
        )
        text = _render_compose(self.REPO, ["docker"])
        assert legacy_mount not in text
        stale = text.replace(
            f"      - docker-{self.REPO}-opencode:/home/vscode/.local/share/docker",
            legacy_mount,
        )
        rebuilt = ComposeGenerator.rebuild_features(
            stale, self.REPO, ["docker"], docker_caps=True
        )
        assert legacy_mount not in rebuilt
        assert f"docker-{self.REPO}-opencode:/var/lib/docker" in rebuilt

    def test_legacy_podman_targets_stripped(self):
        """The retired podman-era mount targets (standard and caps graph
        roots) are stripped and the current targets injected instead."""
        for legacy_target in (
            "/home/vscode/.local/share/containers",
            "/var/lib/containers",
        ):
            text = _render_compose(self.REPO, ["docker"])
            stale = text.replace(
                f"      - docker-{self.REPO}-opencode:/home/vscode/.local/share/docker",
                f"      - docker-{self.REPO}-opencode:{legacy_target}",
            )
            for caps in (False, True):
                rebuilt = ComposeGenerator.rebuild_features(
                    stale, self.REPO, ["docker"], docker_caps=caps
                )
                assert f"docker-{self.REPO}-opencode:{legacy_target}" not in rebuilt
                expected = (
                    "/var/lib/docker" if caps else "/home/vscode/.local/share/docker"
                )
                assert f"docker-{self.REPO}-opencode:{expected}" in rebuilt

    def test_legacy_dind_target_equals_caps_target(self):
        """The very first Docker-in-Docker generation mounted the volume
        at /var/lib/docker — today's caps target — so a stale DinD line
        survives a caps rebuild byte-identically (it is the current
        managed line), while a standard rebuild moves it to the rootless
        data root."""
        dind_line = f"      - docker-{self.REPO}-opencode:/var/lib/docker"
        text = _render_compose(self.REPO, ["docker"])
        stale = text.replace(
            f"      - docker-{self.REPO}-opencode:/home/vscode/.local/share/docker",
            dind_line,
        )
        caps_rebuilt = ComposeGenerator.rebuild_features(
            stale, self.REPO, ["docker"], docker_caps=True
        )
        assert dind_line in caps_rebuilt
        assert "privileged" not in caps_rebuilt
        std_rebuilt = ComposeGenerator.rebuild_features(
            stale, self.REPO, ["docker"], docker_caps=False
        )
        assert dind_line not in std_rebuilt
        assert (
            f"docker-{self.REPO}-opencode:/home/vscode/.local/share/docker"
            in std_rebuilt
        )

    def test_no_docker_feature_caps_mode_uses_base_block(self):
        """Without the docker feature, docker_caps has no effect: the
        base security block is used and no caps appear."""
        text = _render_compose(self.REPO, ["python"])
        rebuilt = ComposeGenerator.rebuild_features(
            text, self.REPO, ["python"], docker_caps=True
        )
        assert "SYS_ADMIN" not in rebuilt
        assert "seccomp=unconfined" not in rebuilt
        assert "apparmor=unconfined" in rebuilt
        fresh = _render_compose(self.REPO, ["python"])
        assert rebuilt == fresh


class TestDetectPorts:
    """Tests for ComposeGenerator.detect_ports."""

    def test_detects_single_port(self):
        text = _render_compose("repo", [], ["8080:8080"])
        assert ComposeGenerator.detect_ports(text) == ["8080:8080"]

    def test_detects_multiple_ports(self):
        ports = ["8080:8080", "3000:3000", "127.0.0.1:9090:9090"]
        text = _render_compose("repo", [], ports)
        assert ComposeGenerator.detect_ports(text) == ports

    def test_no_ports_returns_empty(self):
        text = _render_compose("repo", [], [])
        assert ComposeGenerator.detect_ports(text) == []

    def test_detect_stops_at_next_key(self):
        text = _render_compose("repo", ["docker"], ["8080:8080"])
        ports = ComposeGenerator.detect_ports(text)
        assert ports == ["8080:8080"]

    def test_detect_protocol_suffix(self):
        text = _render_compose("repo", [], ["8443:443/tcp"])
        assert ComposeGenerator.detect_ports(text) == ["8443:443/tcp"]

    def test_detect_roundtrip_with_rebuild(self):
        """Ports detected from rendered output match what was passed in."""
        ports = ["8080:8080", "3000:3000"]
        text = _render_compose("repo", ["python"], ports)
        rebuilt = ComposeGenerator.rebuild_features(
            text, "repo", ["python"], port_mappings=ports
        )
        assert ComposeGenerator.detect_ports(rebuilt) == ports


class TestRebuildPorts:
    """Tests for port handling in ComposeGenerator.rebuild_features."""

    REPO = "myrepo"

    def test_add_ports_to_empty(self):
        text = _render_compose(self.REPO, [])
        rebuilt = ComposeGenerator.rebuild_features(
            text, self.REPO, [], port_mappings=["8080:8080"]
        )
        assert "    ports:" in rebuilt
        assert "      - 8080:8080" in rebuilt
        assert ComposeGenerator.detect_ports(rebuilt) == ["8080:8080"]

    def test_remove_ports(self):
        text = _render_compose(self.REPO, [], ["8080:8080"])
        rebuilt = ComposeGenerator.rebuild_features(
            text, self.REPO, [], port_mappings=[]
        )
        assert "ports:" not in rebuilt
        assert ComposeGenerator.detect_ports(rebuilt) == []

    def test_replace_ports(self):
        text = _render_compose(self.REPO, [], ["8080:8080"])
        rebuilt = ComposeGenerator.rebuild_features(
            text, self.REPO, [], port_mappings=["3000:3000", "9090:9090"]
        )
        assert ComposeGenerator.detect_ports(rebuilt) == ["3000:3000", "9090:9090"]
        assert "8080" not in rebuilt

    def test_none_preserves_existing_ports(self):
        """port_mappings=None must leave existing ports untouched."""
        text = _render_compose(self.REPO, [], ["8080:8080"])
        rebuilt = ComposeGenerator.rebuild_features(
            text, self.REPO, ["python"], port_mappings=None
        )
        assert ComposeGenerator.detect_ports(rebuilt) == ["8080:8080"]

    def test_idempotent(self):
        """Applying the same ports twice yields identical output."""
        ports = ["8080:8080", "3000:3000"]
        text = _render_compose(self.REPO, ["docker"], ports)
        once = ComposeGenerator.rebuild_features(
            text, self.REPO, ["docker"], port_mappings=ports
        )
        twice = ComposeGenerator.rebuild_features(
            once, self.REPO, ["docker"], port_mappings=ports
        )
        assert once == twice

    def test_ports_coexist_with_docker_and_features(self):
        """Ports, docker security, and volume mounts all present together."""
        ports = ["8080:8080"]
        text = _render_compose(self.REPO, [], [])
        rebuilt = ComposeGenerator.rebuild_features(
            text, self.REPO, ["python", "docker"], port_mappings=ports
        )
        assert "seccomp=unconfined" in rebuilt
        assert (
            f"venv-{self.REPO}-opencode:${{OCF_LOCAL_REPO_ROOT:-${{PWD}}}}/.venv"
            in rebuilt
        )
        assert ComposeGenerator.detect_ports(rebuilt) == ports

    def test_preserves_manual_env_var_with_ports(self):
        """User-added environment lines survive a port rebuild."""
        text = _render_compose(self.REPO, [])
        text = text.replace(
            "      - XDG_CACHE_HOME=${XDG_CACHE_HOME:-/${REMOTE_USER}/.cache}",
            "      - XDG_CACHE_HOME=${XDG_CACHE_HOME:-/${REMOTE_USER}/.cache}"
            "\n      - MY_CUSTOM=keepme",
            1,
        )
        rebuilt = ComposeGenerator.rebuild_features(
            text, self.REPO, [], port_mappings=["8080:8080"]
        )
        assert "MY_CUSTOM=keepme" in rebuilt


class TestRenderComposeTemplateVolumeFix:
    """Regression tests for the java-without-python volumes: header bug."""

    def test_java_only_has_volumes_header(self):
        text = _render_compose("repo", ["java"], java_build_tools=["maven"])
        assert "\nvolumes:" in text
        assert "  m2-repo-opencode:" in text.split("\n")

    def test_java_only_not_orphaned_under_services(self):
        """The m2 volume key must live under top-level volumes:, not services."""
        text = _render_compose("repo", ["java"], java_build_tools=["maven"])
        lines = text.split("\n")
        vol_idx = next(i for i, ln in enumerate(lines) if ln == "volumes:")
        assert lines[vol_idx + 1] == "  m2-repo-opencode:"

    def test_python_and_java_both_volumes(self):
        text = _render_compose("repo", ["python", "java"], java_build_tools=["maven"])
        assert text.count("\nvolumes:") == 1
        assert "  venv-repo-opencode:" in text.split("\n")
        assert "  m2-repo-opencode:" in text.split("\n")

    def test_no_features_no_volumes(self):
        text = _render_compose("repo", [])
        assert "\nvolumes:" not in text

    def test_java_gradle_only_has_gradle_volume(self):
        """Gradle only adds gradle- volume, not m2."""
        text = _render_compose("repo", ["java"], java_build_tools=["gradle"])
        assert "\nvolumes:" in text
        assert "  gradle-repo-opencode:" in text.split("\n")
        assert "  m2-repo-opencode:" not in text.split("\n")

    def test_java_gradle_mounts_gradle_home(self):
        """Gradle only mounts the gradle home directory."""
        text = _render_compose("repo", ["java"], java_build_tools=["gradle"])
        assert "gradle-repo-opencode:/home/${REMOTE_USER}/.gradle" in text
        assert "m2-repo-opencode" not in text

    def test_java_without_tools_no_tool_volumes(self):
        """Java with empty build tools must not silently mount maven volumes."""
        text = _render_compose("repo", ["java"], java_build_tools=[])
        assert "  m2-repo-opencode:" not in text.split("\n")
        assert "  gradle-repo-opencode:" not in text.split("\n")
        assert "m2-repo-opencode:/home" not in text
        assert "gradle-repo-opencode:/home" not in text
        assert "\nvolumes:" not in text

    def test_docker_only_has_volumes_header(self):
        """Docker adds a named volume for its data root."""
        text = _render_compose("repo", ["docker"])
        assert "\nvolumes:" in text
        assert "  docker-repo-opencode:" in text.split("\n")

    def test_docker_volume_mounts_local_share_docker(self):
        """The docker mount targets the rootless Docker data root."""
        text = _render_compose("repo", ["docker"])
        assert "docker-repo-opencode:/home/vscode/.local/share/docker" in text

    def test_python_and_docker_both_volumes(self):
        """Python and Docker both add top-level volume keys."""
        text = _render_compose("repo", ["python", "docker"])
        assert text.count("\nvolumes:") == 1
        assert "  venv-repo-opencode:" in text.split("\n")
        assert "  docker-repo-opencode:" in text.split("\n")

    def test_java_docker_and_python_all_volumes(self):
        """All three features add their own volume keys."""
        text = _render_compose(
            "repo", ["python", "java", "docker"], java_build_tools=["maven"]
        )
        assert text.count("\nvolumes:") == 1
        assert "  venv-repo-opencode:" in text.split("\n")
        assert "  m2-repo-opencode:" in text.split("\n")
        assert "  docker-repo-opencode:" in text.split("\n")
        assert "      - m2-repo-opencode:/home/${REMOTE_USER}/.m2" in text

    def test_java_both_has_both_volumes(self):
        """Both Maven and Gradle add both volumes."""
        text = _render_compose("repo", ["java"], java_build_tools=["maven", "gradle"])
        assert "\nvolumes:" in text
        assert "  m2-repo-opencode:" in text.split("\n")
        assert "  gradle-repo-opencode:" in text.split("\n")

    def test_java_both_has_both_mounts(self):
        """Both Maven and Gradle add both service mounts."""
        text = _render_compose("repo", ["java"], java_build_tools=["maven", "gradle"])
        assert "      - m2-repo-opencode:/home/${REMOTE_USER}/.m2" in text
        assert "      - gradle-repo-opencode:/home/${REMOTE_USER}/.gradle" in text


class TestUpdateFeatures:
    """Tests for the high-level features.update_features orchestrator."""

    @pytest.fixture(autouse=True)
    def _hermetic_agent_dir(self, monkeypatch, tmp_path):
        """update_features prepares the host ssh-agent socket directory;
        keep tests off the real HOME."""
        agent_dir = tmp_path / "ocframework-agent"
        monkeypatch.setattr(features, "host_ssh_agent_dir", lambda env=None: agent_dir)
        monkeypatch.setattr(features, "prepare_ssh_agent_dir", lambda d: True)
        self.agent_dir = agent_dir

    def _seed_opencode(
        self,
        tmp_path: Path,
        features_list: List[str],
        java_build_tools: List[str] = None,
    ) -> Path:
        """Create a minimal .opencode dir with devcontainer.json + compose.

        devcontainer.json is written in the managed format (indent 2,
        trailing newline) including the Dockerfile initializer the
        current framework version generates, so a no-change
        update_features run is byte-stable.

        Args:
            tmp_path: Temporary path
            features_list: List of feature keys to include
            java_build_tools: Java build tools, e.g. ["maven"], ["gradle"],
                or ["maven", "gradle"]
        """
        opencode_dir = tmp_path / ".opencode"
        opencode_dir.mkdir()
        dc = {
            "features": {},
            "initializeCommand": (
                DevcontainerGenerator._build_dockerfile_initializer(
                    "opencode", features_list
                )
            ),
        }
        DevcontainerGenerator._add_agent_install(
            dc, dc["features"], get_tool_spec("opencode")
        )
        DevcontainerGenerator._add_optional_features(
            dc["features"], features_list, java_build_tools=java_build_tools
        )
        (opencode_dir / "devcontainer.json").write_text(json.dumps(dc, indent=2) + "\n")
        (opencode_dir / "docker-compose.yaml").write_text(
            TemplateHandler.render_compose_template(
                tmp_path.name, features_list, java_build_tools=java_build_tools
            )
        )
        return opencode_dir

    def _forbid_prompts(self, monkeypatch) -> None:
        """Make any prompt call fail the test."""

        def _fail(*args, **kwargs):
            raise AssertionError("prompts must not run non-interactively")

        monkeypatch.setattr(features, "prompt_feature_changes", _fail)
        monkeypatch.setattr(features, "prompt_port_mappings", _fail)

    def test_non_interactive_skips_prompts_but_reconciles(
        self, tmp_path: Path, monkeypatch
    ):
        """Without a TTY, update_features must not prompt — but still
        reconcile: a stale initializer (older framework version,
        echo -e style) is refreshed and the change is reported."""
        monkeypatch.setattr(features, "is_interactive", lambda: False)
        self._forbid_prompts(monkeypatch)
        opencode_dir = self._seed_opencode(tmp_path, ["python"])
        compose_before = (opencode_dir / "docker-compose.yaml").read_text()

        # Simulate a harness generated by an older framework version:
        # old-style initializer, non-managed serialization.
        dc = json.loads((opencode_dir / "devcontainer.json").read_text())
        dc["initializeCommand"] = "echo -e 'stale' > Dockerfile"
        (opencode_dir / "devcontainer.json").write_text(json.dumps(dc))

        result = features.update_features(opencode_dir, tmp_path.name, "opencode")

        assert result is True
        refreshed = json.loads((opencode_dir / "devcontainer.json").read_text())
        assert "OCF_DOCKERFILE_EOF" in refreshed["initializeCommand"]
        # Compose was already in sync — untouched.
        assert (opencode_dir / "docker-compose.yaml").read_text() == compose_before

    def test_non_interactive_clean_harness_is_noop(self, tmp_path: Path, monkeypatch):
        """Non-TTY over an up-to-date harness: no prompts, no writes."""
        monkeypatch.setattr(features, "is_interactive", lambda: False)
        self._forbid_prompts(monkeypatch)
        opencode_dir = self._seed_opencode(tmp_path, ["python"])
        dc_before = (opencode_dir / "devcontainer.json").read_text()
        compose_before = (opencode_dir / "docker-compose.yaml").read_text()

        result = features.update_features(opencode_dir, tmp_path.name, "opencode")

        assert result is False
        assert (opencode_dir / "devcontainer.json").read_text() == dc_before
        assert (opencode_dir / "docker-compose.yaml").read_text() == compose_before

    def test_reconfigure_refreshes_managed_docker_packages(
        self, tmp_path: Path, monkeypatch
    ):
        """A docker-form harness with a stale package list (older
        framework, e.g. predating the iptables addition) must pick up
        the current managed Docker packages on reconfigure — even with
        an unchanged feature selection — and stay byte-stable
        afterwards."""
        monkeypatch.setattr(features, "is_interactive", lambda: False)
        self._forbid_prompts(monkeypatch)
        opencode_dir = self._seed_opencode(tmp_path, ["docker"])

        # Simulate a harness generated by an older framework version:
        # the apt-packages list predates the iptables addition.
        dc = json.loads((opencode_dir / "devcontainer.json").read_text())
        apt_url = DevcontainerGenerator.APT_PACKAGES_FEATURE_URL
        stale = [
            p for p in dc["features"][apt_url]["packages"].split(",") if p != "iptables"
        ]
        dc["features"][apt_url]["packages"] = ",".join(stale)
        (opencode_dir / "devcontainer.json").write_text(json.dumps(dc, indent=2) + "\n")

        result = features.update_features(opencode_dir, tmp_path.name, "opencode")

        assert result is True
        refreshed = json.loads((opencode_dir / "devcontainer.json").read_text())
        merged = refreshed["features"][apt_url]["packages"].split(",")
        assert "docker.io" in merged
        assert "iptables" in merged
        # Feature selection untouched: docker still the only enabled feature.
        assert DevcontainerGenerator.detect(refreshed) == ["docker"]
        # Byte-stable on the immediate second run.
        dc_second = (opencode_dir / "devcontainer.json").read_text()
        assert (
            features.update_features(opencode_dir, tmp_path.name, "opencode") is False
        )
        assert (opencode_dir / "devcontainer.json").read_text() == dc_second

    def test_reconfigure_swaps_retired_podman_packages(
        self, tmp_path: Path, monkeypatch
    ):
        """A podman-era harness is migrated to the Docker packages on
        reconfigure: the podman-only names disappear, the shared
        rootless extras survive, and the Docker engine packages land —
        with an unchanged feature selection."""
        monkeypatch.setattr(features, "is_interactive", lambda: False)
        self._forbid_prompts(monkeypatch)
        opencode_dir = self._seed_opencode(tmp_path, ["docker"])

        # Simulate a harness generated by the podman-era framework.
        dc = json.loads((opencode_dir / "devcontainer.json").read_text())
        apt_url = DevcontainerGenerator.APT_PACKAGES_FEATURE_URL
        dc["features"][apt_url]["packages"] = (
            "ripgrep,podman,podman-docker,podman-compose,fuse-overlayfs,"
            "fuse3,uidmap,slirp4netns,passt,nftables"
        )
        (opencode_dir / "devcontainer.json").write_text(json.dumps(dc, indent=2) + "\n")

        result = features.update_features(opencode_dir, tmp_path.name, "opencode")

        assert result is True
        refreshed = json.loads((opencode_dir / "devcontainer.json").read_text())
        merged = refreshed["features"][apt_url]["packages"].split(",")
        assert "ripgrep" in merged
        assert "docker.io" in merged
        assert "rootlesskit" in merged
        # Engine-specific podman names are gone, shared extras stay.
        assert "podman" not in merged
        assert "podman-docker" not in merged
        assert "podman-compose" not in merged
        assert "nftables" not in merged
        assert "fuse-overlayfs" in merged
        assert DevcontainerGenerator.detect(refreshed) == ["docker"]

    def test_same_skips_prompts_on_tty(self, tmp_path: Path, monkeypatch):
        """same=True forces the non-interactive path even on a TTY: no
        prompts, detected selection kept, stale initializer still
        reconciled (mirrors the redirected-stdin behavior)."""
        monkeypatch.setattr(features, "is_interactive", lambda: True)
        self._forbid_prompts(monkeypatch)
        opencode_dir = self._seed_opencode(tmp_path, ["python"])

        # Simulate a harness generated by an older framework version.
        dc = json.loads((opencode_dir / "devcontainer.json").read_text())
        dc["initializeCommand"] = "echo -e 'stale' > Dockerfile"
        (opencode_dir / "devcontainer.json").write_text(json.dumps(dc))

        result = features.update_features(
            opencode_dir, tmp_path.name, "opencode", same=True
        )

        assert result is True
        refreshed = json.loads((opencode_dir / "devcontainer.json").read_text())
        assert "OCF_DOCKERFILE_EOF" in refreshed["initializeCommand"]
        # Feature selection untouched: python still detected as enabled.
        assert DevcontainerGenerator.detect(refreshed) == ["python"]

    def test_non_interactive_reconciles_caps_flip(self, tmp_path: Path, monkeypatch):
        """Non-TTY reconcile still flips compose to caps mode and re-renders
        the initializer — a CI reconfigure on a switched daemon must not
        leave a harness that fails launch validation (the Dockerfile block
        is mode-independent, so only compose content changes)."""
        monkeypatch.setattr(features, "is_interactive", lambda: False)
        self._forbid_prompts(monkeypatch)
        opencode_dir = self._seed_opencode(tmp_path, ["docker"])

        result = features.update_features(
            opencode_dir, tmp_path.name, "opencode", docker_caps=True
        )

        assert result is True
        dc = json.loads((opencode_dir / "devcontainer.json").read_text())
        assert "dockerd" in dc["initializeCommand"]
        compose = (opencode_dir / "docker-compose.yaml").read_text()
        assert "      - SYS_ADMIN" in compose
        assert f"docker-{tmp_path.name}-opencode:/var/lib/docker" in compose

    def test_legacy_dind_harness_is_migrated(self, tmp_path: Path, monkeypatch):
        """A legacy docker-in-docker harness is reconciled end to end:
        the stale feature key is replaced by the Docker packages, the
        old-style initializer is re-rendered with the engine starter,
        and the compose converges to caps mode."""
        monkeypatch.setattr(features, "is_interactive", lambda: True)
        monkeypatch.setattr(
            features,
            "prompt_feature_changes",
            lambda cur, jbt, ssh=None, agent_tool=None: (
                list(cur),
                list(jbt or []),
                [],
            ),
        )
        monkeypatch.setattr(features, "prompt_port_mappings", lambda cur=None: [])

        opencode_dir = tmp_path / ".opencode"
        opencode_dir.mkdir()
        dc = {
            "features": {
                "ghcr.io/devcontainers/features/common-utils:2": {},
                DevcontainerGenerator.LEGACY_DIND_FEATURE_URL: {},
            },
            "build": {"dockerfile": "runtime_data/Dockerfile", "context": "."},
            "initializeCommand": (
                "echo -e 'FROM mcr' > .opencode/runtime_data/Dockerfile"
            ),
        }
        (opencode_dir / "devcontainer.json").write_text(json.dumps(dc, indent=2) + "\n")
        (opencode_dir / "docker-compose.yaml").write_text(
            TemplateHandler.render_compose_template(tmp_path.name, ["docker"])
        )

        result = features.update_features(
            opencode_dir, tmp_path.name, "opencode", docker_caps=True
        )
        assert result is True

        migrated = json.loads((opencode_dir / "devcontainer.json").read_text())
        features_map = migrated["features"]
        assert DevcontainerGenerator.LEGACY_DIND_FEATURE_URL not in features_map
        packages = features_map[DevcontainerGenerator.APT_PACKAGES_FEATURE_URL][
            "packages"
        ]
        assert "docker.io" in packages.split(",")
        # The initializer is re-rendered from current code: heredoc style
        # with the mode-independent engine starter.
        initialize = migrated["initializeCommand"]
        assert "OCF_DOCKERFILE_EOF" in initialize
        assert "echo -e" not in initialize
        assert "ocf-dockerd-start" in initialize
        assert "containers.conf" not in initialize
        # Untouched keys survive the surgical write.
        assert migrated["build"] == {
            "dockerfile": "runtime_data/Dockerfile",
            "context": ".",
        }
        # Compose reconciled to caps mode.
        compose = (opencode_dir / "docker-compose.yaml").read_text()
        assert "      - SYS_ADMIN" in compose
        assert f"docker-{tmp_path.name}-opencode:/var/lib/docker" in compose

    def test_update_features_idempotent(self, tmp_path: Path, monkeypatch):
        """A second reconcile run over an already-reconciled harness
        changes nothing (byte-stable)."""
        monkeypatch.setattr(features, "is_interactive", lambda: True)
        monkeypatch.setattr(
            features,
            "prompt_feature_changes",
            lambda cur, jbt, ssh=None, agent_tool=None: (
                list(cur),
                list(jbt or []),
                [],
            ),
        )
        monkeypatch.setattr(features, "prompt_port_mappings", lambda cur=None: [])
        opencode_dir = self._seed_opencode(tmp_path, ["docker"])

        # First run flips to caps mode: initializer + compose reconciled.
        assert (
            features.update_features(
                opencode_dir, tmp_path.name, "opencode", docker_caps=True
            )
            is True
        )
        dc_after = (opencode_dir / "devcontainer.json").read_text()
        compose_after = (opencode_dir / "docker-compose.yaml").read_text()

        result = features.update_features(
            opencode_dir, tmp_path.name, "opencode", docker_caps=True
        )

        assert result is False
        assert (opencode_dir / "devcontainer.json").read_text() == dc_after
        assert (opencode_dir / "docker-compose.yaml").read_text() == compose_after

    def test_unreadable_devcontainer_returns_false(self, tmp_path: Path, monkeypatch):
        """A broken devcontainer.json should not crash, just skip."""
        monkeypatch.setattr(features, "is_interactive", lambda: True)
        opencode_dir = tmp_path / ".opencode"
        opencode_dir.mkdir()
        (opencode_dir / "devcontainer.json").write_text("{ not valid json")

        result = features.update_features(opencode_dir, tmp_path.name, "opencode")
        assert result is False

    def test_no_change_returns_false(self, tmp_path: Path, monkeypatch):
        """When the user keeps the same selection, nothing is written.

        The compose IS reconciled (always now), and devcontainer.json is
        rewritten whenever its serialized content differs (features,
        legacy migration, initializer drift). A clean harness with the
        current initializer yields no diff, so nothing is written and
        False is returned.
        """
        monkeypatch.setattr(features, "is_interactive", lambda: True)
        monkeypatch.setattr(
            features,
            "prompt_feature_changes",
            lambda cur, jbt, ssh=None, agent_tool=None: (
                list(cur),
                list(jbt or []),
                [],
            ),
        )
        monkeypatch.setattr(features, "prompt_port_mappings", lambda cur=None: [])
        opencode_dir = self._seed_opencode(tmp_path, ["python"])
        dc_before = (opencode_dir / "devcontainer.json").read_text()

        result = features.update_features(opencode_dir, tmp_path.name, "opencode")
        # Freshly rendered compose is reconcile-clean, so nothing is written
        assert result is False
        # Devcontainer.json is only updated when features change, so it stays unchanged
        assert (opencode_dir / "devcontainer.json").read_text() == dc_before

    def test_change_writes_both_files(self, tmp_path: Path, monkeypatch):
        """A feature change must update devcontainer.json and compose."""
        monkeypatch.setattr(features, "is_interactive", lambda: True)
        # Simulate the user adding docker + java (maven) to a python setup.
        monkeypatch.setattr(
            features,
            "prompt_feature_changes",
            lambda cur, jbt, ssh=None, agent_tool=None: (
                ["python", "docker", "java"],
                ["maven"],
                [],
            ),
        )
        monkeypatch.setattr(features, "prompt_port_mappings", lambda cur=None: [])
        opencode_dir = self._seed_opencode(tmp_path, ["python"])

        result = features.update_features(opencode_dir, tmp_path.name, "opencode")
        assert result is True

        dc = json.loads((opencode_dir / "devcontainer.json").read_text())
        detected = DevcontainerGenerator.detect(dc)
        assert set(detected) == {"python", "docker", "java"}

        compose = (opencode_dir / "docker-compose.yaml").read_text()
        assert "seccomp=unconfined" in compose
        assert f"m2-{tmp_path.name}-opencode:/home" in compose

    def test_change_without_compose_only_updates_devcontainer(
        self, tmp_path: Path, monkeypatch
    ):
        """If docker-compose.yaml is absent, only devcontainer.json is updated."""
        monkeypatch.setattr(features, "is_interactive", lambda: True)
        monkeypatch.setattr(
            features,
            "prompt_feature_changes",
            lambda cur, jbt, ssh=None, agent_tool=None: (["python"], [], []),
        )
        opencode_dir = self._seed_opencode(tmp_path, [])
        (opencode_dir / "docker-compose.yaml").unlink()

        result = features.update_features(opencode_dir, tmp_path.name, "opencode")
        assert result is True
        dc = json.loads((opencode_dir / "devcontainer.json").read_text())
        detected = DevcontainerGenerator.detect(dc)
        assert detected == ["python"]

    def test_port_only_change_writes_compose(self, tmp_path: Path, monkeypatch):
        """A port-only change (features unchanged) updates compose but not
        devcontainer."""
        monkeypatch.setattr(features, "is_interactive", lambda: True)
        monkeypatch.setattr(
            features,
            "prompt_feature_changes",
            lambda cur, jbt, ssh=None, agent_tool=None: (
                list(cur),
                list(jbt or []),
                [],
            ),
        )
        monkeypatch.setattr(
            features, "prompt_port_mappings", lambda cur=None: ["8080:8080"]
        )
        opencode_dir = self._seed_opencode(tmp_path, ["python"])
        dc_before = (opencode_dir / "devcontainer.json").read_text()

        result = features.update_features(opencode_dir, tmp_path.name, "opencode")
        assert result is True
        # devcontainer unchanged (features didn't change)
        assert (opencode_dir / "devcontainer.json").read_text() == dc_before
        # compose now has ports
        compose = (opencode_dir / "docker-compose.yaml").read_text()
        assert "      - 8080:8080" in compose

    def test_update_features_java_build_tools_roundtrip(
        self, tmp_path: Path, monkeypatch
    ):
        """Java→Gradle transition through update_features must work correctly."""
        monkeypatch.setattr(features, "is_interactive", lambda: True)

        # Seed with java (no explicit build flags in _seed_opencode)
        opencode_dir = self._seed_opencode(tmp_path, ["java"])

        # Monkeypatch prompt to change java build tools to gradle
        def mock_prompt(cur, jbt, ssh=None, agent_tool=None):
            # Keep java enabled, change build tools
            if "java" in cur:
                jbt = ["gradle"]
            return (list(cur), jbt, [])

        monkeypatch.setattr(features, "prompt_feature_changes", mock_prompt)
        monkeypatch.setattr(features, "prompt_port_mappings", lambda cur=None: [])

        result = features.update_features(opencode_dir, tmp_path.name, "opencode")
        assert result is True

        # Verify devcontainer.json has installGradle:True, installMaven:False
        dc = json.loads((opencode_dir / "devcontainer.json").read_text())
        java_url = DevcontainerGenerator.FEATURE_URL_MAP["java"]
        assert dc["features"][java_url]["installMaven"] is False
        assert dc["features"][java_url]["installGradle"] is True

        # Verify compose has gradle- volume, no m2- volume
        compose = (opencode_dir / "docker-compose.yaml").read_text()
        assert "      - gradle-" in compose
        assert "m2-" not in compose or "      - m2-" not in compose.split("\n")[-5:]
        assert "  gradle-" in compose
        assert "  m2-" not in compose

    def test_update_features_detect_build_tools_no_crash(self, tmp_path: Path):
        """update_features must correctly detect and use build tools from
        devcontainer.json."""
        opencode_dir = self._seed_opencode(tmp_path, ["java"])

        # Call update_features with a no-op prompt (same state)
        result = features.update_features(opencode_dir, tmp_path.name, "opencode")
        assert result is False  # No changes detected

        # Verify no crash occurred
        dc = (opencode_dir / "devcontainer.json").read_text()
        assert "java" in dc

    def test_no_change_reconciles_drifted_compose(self, tmp_path: Path, monkeypatch):
        """A drifted compose (missing docker volume) gets reconciled even
        with no selection change."""
        monkeypatch.setattr(features, "is_interactive", lambda: True)
        opencode_dir = self._seed_opencode(tmp_path, ["docker"])
        compose_before = (opencode_dir / "docker-compose.yaml").read_text()

        # Manually create a drifted compose without the docker volume
        drifted = compose_before.replace(
            f"      - docker-{tmp_path.name}-opencode:/home/vscode/.local/share/docker",
            "",
        )
        (opencode_dir / "docker-compose.yaml").write_text(drifted)

        # Monkeypatch prompt to return the same state (no user change)
        monkeypatch.setattr(
            features,
            "prompt_feature_changes",
            lambda cur, jbt, ssh=None, agent_tool=None: (
                list(cur),
                list(jbt or []),
                [],
            ),
        )
        monkeypatch.setattr(features, "prompt_port_mappings", lambda cur=None: [])

        # With the fix, compose is always reconciled. Since it drifted,
        # it will be written.
        result = features.update_features(opencode_dir, tmp_path.name, "opencode")
        assert result is True  # Compose drifted and was reconciled

        # Verify compose is now reconciled - the docker volume is restored
        compose_after = (opencode_dir / "docker-compose.yaml").read_text()
        assert ".local/share/docker" in compose_after
        assert f"docker-{tmp_path.name}-opencode" in compose_after
        assert "seccomp=unconfined" in compose_after

    def test_no_change_in_sync_compose_untouched(self, tmp_path: Path, monkeypatch):
        """When compose is already in sync, no meaningful rewrite occurs
        on no-op --rebuild."""
        monkeypatch.setattr(features, "is_interactive", lambda: True)
        opencode_dir = self._seed_opencode(tmp_path, ["docker"])

        # Monkeypatch prompt to return the same state (no user change)
        monkeypatch.setattr(
            features,
            "prompt_feature_changes",
            lambda cur, jbt, ssh=None, agent_tool=None: (
                list(cur),
                list(jbt or []),
                [],
            ),
        )
        monkeypatch.setattr(features, "prompt_port_mappings", lambda cur=None: [])

        # When compose is already in sync, rebuild_features produces the same
        # bytes → the file is not written → result is False.
        result = features.update_features(opencode_dir, tmp_path.name, "opencode")
        assert result is False

        # Verify compose is unchanged and still valid
        compose_after = (opencode_dir / "docker-compose.yaml").read_text()
        assert "seccomp=unconfined" in compose_after
        assert ".local/share/docker" in compose_after
        assert managed_entrypoint("opencode", True) in compose_after

    def test_env_reconciled_during_update(self, tmp_path: Path, monkeypatch):
        """update_features refreshes the feature-dependent .env entries."""
        monkeypatch.setattr(features, "is_interactive", lambda: True)
        monkeypatch.setattr(
            features,
            "prompt_feature_changes",
            lambda cur, jbt, ssh=None, agent_tool=None: (["java"], ["gradle"], []),
        )
        monkeypatch.setattr(features, "prompt_port_mappings", lambda cur=None: [])
        monkeypatch.setattr(features, "host_npmrc_path", lambda: "/home/alice/.npmrc")
        monkeypatch.setattr(features, "host_m2_settings_path", lambda _: "")
        monkeypatch.setattr(features, "host_gitconfig_path", lambda: "")
        monkeypatch.setattr(features, "host_ssh_dir_path", lambda _: "")
        opencode_dir = self._seed_opencode(tmp_path, [])
        env_path = opencode_dir / ".env"
        env_path.write_text("OCF_AGENT_TOOL=opencode\n")

        result = features.update_features(opencode_dir, tmp_path.name, "opencode")

        assert result is True
        content = env_path.read_text()
        assert "OCF_NPMRC_PATH=/home/alice/.npmrc" in content
        assert "OCF_M2_SETTINGS_PATH=\n" in content
        assert GRADLE_OPTS_LINE in content
        assert "OCF_AGENT_TOOL=opencode" in content

    def test_env_docker_host_migrated_during_update(self, tmp_path: Path, monkeypatch):
        """Selecting the docker feature end to end keeps DOCKER_HOST out
        of .env (legacy lines migrated away; compose owns the entry)."""
        monkeypatch.setattr(features, "is_interactive", lambda: True)
        monkeypatch.setattr(
            features,
            "prompt_feature_changes",
            lambda cur, jbt, ssh=None, agent_tool=None: (
                ["docker"],
                list(jbt or []),
                [],
            ),
        )
        monkeypatch.setattr(features, "prompt_port_mappings", lambda cur=None: [])
        monkeypatch.setattr(features, "host_npmrc_path", lambda: "")
        monkeypatch.setattr(features, "host_m2_settings_path", lambda _: "")
        monkeypatch.setattr(features, "host_gitconfig_path", lambda: "")
        monkeypatch.setattr(features, "host_ssh_dir_path", lambda _: "")
        opencode_dir = self._seed_opencode(tmp_path, [])
        env_path = opencode_dir / ".env"
        env_path.write_text(
            f"{DOCKER_ENV_COMMENT}\n{DOCKER_HOST_LINE}\nOCF_AGENT_TOOL=opencode\n"
        )

        result = features.update_features(opencode_dir, tmp_path.name, "opencode")

        assert result is True
        content = env_path.read_text()
        assert "DOCKER_HOST" not in content
        assert DOCKER_ENV_COMMENT not in content
        assert "OCF_AGENT_TOOL=opencode" in content
        compose = (opencode_dir / "docker-compose.yaml").read_text()
        assert DOCKER_HOST_ENV_LINE in compose

    def test_ssh_toggle_updates_compose_and_env(self, tmp_path: Path, monkeypatch):
        """Enabling ssh end to end: the compose gains the per-file
        mounts, .env records the host dir, and devcontainer.json is
        untouched (the ssh binary ships with common-utils)."""
        monkeypatch.setattr(features, "is_interactive", lambda: True)
        monkeypatch.setattr(
            features,
            "prompt_feature_changes",
            lambda cur, jbt, ssh=None, agent_tool=None: (
                ["python", "ssh"],
                [],
                ["config", "known_hosts"],
            ),
        )
        monkeypatch.setattr(features, "prompt_port_mappings", lambda cur=None: [])
        monkeypatch.setattr(features, "host_gitconfig_path", lambda: "")
        monkeypatch.setattr(
            features, "host_ssh_dir_path", lambda e: "/home/alice/.ssh" if e else ""
        )
        monkeypatch.setattr(
            "opencode_framework.sandbox.compose.host_ssh_dir_path",
            lambda enabled: "/home/alice/.ssh" if enabled else "",
        )
        alice_home = tmp_path / "alicehome"
        ssh_home = alice_home / ".ssh"
        ssh_home.mkdir(parents=True)
        (ssh_home / "config").write_text("Host *\n")
        (ssh_home / "known_hosts").write_text("")
        monkeypatch.setattr(features, "get_local_home", lambda: alice_home)
        opencode_dir = self._seed_opencode(tmp_path, ["python"])
        dc_before = (opencode_dir / "devcontainer.json").read_text()
        env_path = opencode_dir / ".env"
        env_path.write_text("OCF_AGENT_TOOL=opencode\n")

        result = features.update_features(opencode_dir, tmp_path.name, "opencode")

        assert result is True
        assert (opencode_dir / "devcontainer.json").read_text() == dc_before
        compose = (opencode_dir / "docker-compose.yaml").read_text()
        assert ssh_file_mount_line("config") in compose
        assert ssh_file_mount_line("known_hosts") in compose
        assert SSH_MOUNT_LINE not in compose
        assert "OCF_SSH_DIR_PATH=/home/alice/.ssh" in env_path.read_text()

    def test_legacy_ssh_dir_mount_migrated_during_update(
        self, tmp_path: Path, monkeypatch
    ):
        """A pre-change harness (whole-directory ~/.ssh mount) migrates
        non-interactively to the mountable files currently under
        ~/.ssh."""
        alice_home = tmp_path / "alicehome"
        ssh_home = alice_home / ".ssh"
        ssh_home.mkdir(parents=True)
        (ssh_home / "config").write_text("Host *\n")
        (ssh_home / "id_ed25519").write_text("-----BEGIN OPENSSH PRIVATE KEY-----\n")
        monkeypatch.setattr(features, "get_local_home", lambda: alice_home)
        monkeypatch.setattr(features, "is_interactive", lambda: False)
        monkeypatch.setattr(
            features, "ssh_dir_candidates", lambda: (["config"], ["id_ed25519"])
        )
        monkeypatch.setattr(features, "prompt_port_mappings", lambda cur=None: [])
        monkeypatch.setattr(features, "host_gitconfig_path", lambda: "")
        monkeypatch.setattr(
            features, "host_ssh_dir_path", lambda e: "/home/alice/.ssh" if e else ""
        )
        monkeypatch.setattr(
            "opencode_framework.sandbox.compose.host_ssh_dir_path",
            lambda enabled: "/home/alice/.ssh" if enabled else "",
        )
        opencode_dir = self._seed_opencode(tmp_path, [])
        compose_path = opencode_dir / "docker-compose.yaml"
        compose_path.write_text(
            compose_path.read_text().replace(
                "    entrypoint:",
                f"{SSH_MOUNT_LINE}\n    entrypoint:",
            )
        )
        env_path = opencode_dir / ".env"
        env_path.write_text("OCF_AGENT_TOOL=opencode\n")

        result = features.update_features(opencode_dir, tmp_path.name, "opencode")

        assert result is True
        compose = compose_path.read_text()
        assert SSH_MOUNT_LINE not in compose
        assert ssh_file_mount_line("config") in compose
        assert "id_ed25519" not in compose


class TestMigrateLegacyDind:
    """Tests for DevcontainerGenerator.migrate_legacy_dind."""

    def test_noop_when_key_absent(self):
        """A harness without the legacy key is left untouched."""
        dev = {"features": {"ghcr.io/devcontainers/features/git:1": {}}}
        assert DevcontainerGenerator.migrate_legacy_dind(dev, ["docker"]) is False
        assert dev == {"features": {"ghcr.io/devcontainers/features/git:1": {}}}

    def test_migrates_and_merges_podman_when_docker_active(self):
        """The legacy key is removed and the Docker packages merged when
        docker stays active."""
        dev = {"features": {DevcontainerGenerator.LEGACY_DIND_FEATURE_URL: {}}}
        assert DevcontainerGenerator.migrate_legacy_dind(dev, ["docker"]) is True
        assert DevcontainerGenerator.LEGACY_DIND_FEATURE_URL not in dev["features"]
        entry = dev["features"][DevcontainerGenerator.APT_PACKAGES_FEATURE_URL]
        assert "docker.io" in entry["packages"].split(",")

    def test_removes_key_without_packages_when_docker_deselected(self):
        """With docker deselected the key still goes, but no Docker
        packages are merged."""
        dev = {"features": {DevcontainerGenerator.LEGACY_DIND_FEATURE_URL: {}}}
        assert DevcontainerGenerator.migrate_legacy_dind(dev, []) is True
        assert dev["features"] == {}


class TestReconcileAgentInstall:
    """Tests for DevcontainerGenerator.reconcile_agent_install."""

    CURRENT = OPENCODE_TOOL_SPEC.install.devcontainer_feature
    LEGACY = OPENCODE_TOOL_SPEC.install.legacy_devcontainer_features[0]

    def test_noop_without_legacy_key_and_current_present(self):
        """A current harness is left untouched (options preserved)."""
        dev = {
            "features": {
                self.CURRENT: {"version": "${localEnv:OCF_AGENT_VERSION:latest}"}
            }
        }
        assert (
            DevcontainerGenerator.reconcile_agent_install(
                dev, get_tool_spec("opencode")
            )
            is False
        )
        assert dev["features"][self.CURRENT] == {
            "version": "${localEnv:OCF_AGENT_VERSION:latest}"
        }

    def test_preserves_user_edited_current_entry(self):
        """A hand-edited current entry survives (only the key presence
        is reconciled, not its options)."""
        dev = {"features": {self.CURRENT: {"version": "2.4.2"}}}
        assert (
            DevcontainerGenerator.reconcile_agent_install(
                dev, get_tool_spec("opencode")
            )
            is False
        )
        assert dev["features"][self.CURRENT] == {"version": "2.4.2"}

    def test_swaps_legacy_key_for_current(self):
        """The legacy key is removed and the current key added with the
        standard version pin."""
        dev = {"features": {self.LEGACY: {"version": "1.19.5"}}}
        assert (
            DevcontainerGenerator.reconcile_agent_install(
                dev, get_tool_spec("opencode")
            )
            is True
        )
        assert self.LEGACY not in dev["features"]
        assert dev["features"][self.CURRENT] == {
            "version": "${localEnv:OCF_AGENT_VERSION:latest}"
        }

    def test_adds_current_key_when_absent(self):
        """A harness without any agent install entry gains the current
        key (feature-only seeds, hand-edited files)."""
        dev = {"features": {"ghcr.io/devcontainers/features/git:1": {}}}
        assert (
            DevcontainerGenerator.reconcile_agent_install(
                dev, get_tool_spec("opencode")
            )
            is True
        )
        assert dev["features"]["ghcr.io/devcontainers/features/git:1"] == {}
        assert dev["features"][self.CURRENT] == {
            "version": "${localEnv:OCF_AGENT_VERSION:latest}"
        }

    def test_noop_for_dockerfile_installed_tools(self):
        """qwen/dsh install via Dockerfile snippets: nothing to do."""
        for tool in ("qwen", "dsh-freehand"):
            dev = {"features": {}}
            assert (
                DevcontainerGenerator.reconcile_agent_install(dev, get_tool_spec(tool))
                is False
            )
            assert dev == {"features": {}}


class TestRebuildAgentEnvLines:
    """rebuild_features strips legacy agent env lines and restores
    missing current ones (the v2 migration path)."""

    REPO = "repo"

    def _rebuild(self, text: str) -> str:
        return ComposeGenerator.rebuild_features(
            text, self.REPO, [], agent_tool="opencode"
        )

    def test_strips_legacy_tui_config_line(self):
        """The dead OPENCODE_TUI_CONFIG entry is removed."""
        text = TemplateHandler.render_compose_template(
            self.REPO, [], agent_tool="opencode"
        )
        legacy = OPENCODE_TOOL_SPEC.legacy_env_lines[0]
        text = text.replace(
            "      - OCF_LOCAL_REPO_ROOT=", f"{legacy}\n      - OCF_LOCAL_REPO_ROOT="
        )
        out = self._rebuild(text)
        assert legacy not in out

    def test_restores_missing_agent_env_lines(self):
        """A harness missing a managed agent env entry (e.g. a stale
        file without OPENCODE_CONFIG) regains it before the
        OCF_LOCAL_REPO_ROOT line, matching a fresh render."""
        fresh = TemplateHandler.render_compose_template(
            self.REPO, [], agent_tool="opencode"
        )
        stale = fresh.replace(
            "      - OPENCODE_CONFIG="
            "${OCF_LOCAL_REPO_ROOT:-${PWD}}/.opencode/config.json\n",
            "",
        )
        stale = stale.replace(
            "      - OCF_LOCAL_REPO_ROOT=",
            "      - CUSTOM_FLAG=keepme\n      - OCF_LOCAL_REPO_ROOT=",
        )
        out = self._rebuild(stale)
        assert "      - CUSTOM_FLAG=keepme\n" in out
        assert "      - OPENCODE_CONFIG=" in out
        assert self._rebuild(out) == out
        # The restored line sits before OCF_LOCAL_REPO_ROOT (fresh
        # render order).
        assert out.index("      - OPENCODE_CONFIG=") < out.index(
            "      - OCF_LOCAL_REPO_ROOT="
        )

    def test_strips_legacy_framework_config_env_line(self):
        """A pre-project-template harness carries OPENCODE_CONFIG pointing
        at the framework-config mount; the reconciler strips it and
        injects the worktree line."""
        fresh = TemplateHandler.render_compose_template(
            self.REPO, [], agent_tool="opencode"
        )
        legacy = (
            "      - OPENCODE_CONFIG="
            "${OCF_REMOTE_FRAMEWORK_CONFIG_PATH}/opencode/config.json\n"
        )
        stale = fresh.replace(
            "      - OPENCODE_CONFIG=${OCF_LOCAL_REPO_ROOT:-${PWD}}"
            "/.opencode/config.json\n",
            legacy,
        )
        out = self._rebuild(stale)
        assert legacy not in out
        assert (
            "      - OPENCODE_CONFIG="
            "${OCF_LOCAL_REPO_ROOT:-${PWD}}/.opencode/config.json" in out
        )

    def test_strips_legacy_qwen_framework_settings_mount(self):
        """A pre-template qwen harness mounts the framework settings file
        as the container-global settings; the reconciler strips the
        stale line (a missing bind source would create a directory at
        the target)."""
        fresh = TemplateHandler.render_compose_template(
            self.REPO, [], agent_tool="qwen"
        )
        stale = fresh.replace(
            "      - ${OCF_LOCAL_FRAMEWORK_PATH}/framework-config/qwen/"
            "qwen-settings.json:/home/${REMOTE_USER}/.qwen/settings.json:ro\n",
            "",
        )
        # A stale harness still carrying the removed mount line loses it.
        with_legacy = fresh.replace(
            "      - ${OCF_LOCAL_FRAMEWORK_PATH}/framework-nuts-and-bolts/common:",
            "      - ${OCF_LOCAL_FRAMEWORK_PATH}/framework-config/qwen/"
            "qwen-settings.json:/home/${REMOTE_USER}/.qwen/settings.json:ro\n"
            "      - ${OCF_LOCAL_FRAMEWORK_PATH}/framework-nuts-and-bolts/common:",
        )
        out = ComposeGenerator.rebuild_features(
            with_legacy, self.REPO, [], agent_tool="qwen"
        )
        assert "qwen-settings.json:/home" not in out
        assert out == ComposeGenerator.rebuild_features(
            stale, self.REPO, [], agent_tool="qwen"
        )

    def test_never_rewrites_existing_agent_env_lines(self):
        """An existing (hand-edited) agent env entry survives as-is."""
        fresh = TemplateHandler.render_compose_template(
            self.REPO, [], agent_tool="opencode"
        )
        edited = fresh.replace(
            "      - OPENCODE_CONFIG="
            "${OCF_LOCAL_REPO_ROOT:-${PWD}}/.opencode/config.json",
            "      - OPENCODE_CONFIG=/custom/config.json",
        )
        out = self._rebuild(edited)
        assert "      - OPENCODE_CONFIG=/custom/config.json" in out

    def test_fresh_render_is_reconcile_clean(self):
        """A fresh render survives the reconciler byte for byte."""
        for optional in ([], ["python"]):
            fresh = TemplateHandler.render_compose_template(
                self.REPO, optional, agent_tool="opencode"
            )
            out = ComposeGenerator.rebuild_features(
                fresh, self.REPO, optional, agent_tool="opencode"
            )
            assert out == fresh


class TestPromptJavaBuildTools:
    """Unit tests for _prompt_java_build_tools."""

    @pytest.fixture(autouse=True)
    def setup_typer(self, monkeypatch):
        """Mock typer.confirm and typer.echo for testing."""

        class _FakeConfirm:
            def __init__(self):
                self.answers = []
                self.call_count = 0

            def __call__(self, msg, default=False):
                self.call_count += 1
                self.answers.append((msg, default))
                return default

        self.typer_confirm = _FakeConfirm()
        monkeypatch.setattr(
            "opencode_framework.sandbox.features.typer.confirm", self.typer_confirm
        )

        monkeypatch.setattr(
            "opencode_framework.sandbox.features.typer.echo",
            lambda *args, **kwargs: None,
        )

    def test_none_defaults_both_prompts_false(self):
        """When current_tools is None, both prompts default to No."""
        tools = features._prompt_java_build_tools(None)

        assert self.typer_confirm.call_count == 2
        assert self.typer_confirm.answers[0][1] is False
        assert self.typer_confirm.answers[1][1] is False
        assert tools == []

    def test_empty_list_defaults_both_prompts_false(self):
        """When current_tools is [], both prompts default to No."""
        tools = features._prompt_java_build_tools([])

        assert self.typer_confirm.call_count == 2
        assert self.typer_confirm.answers[0][1] is False
        assert self.typer_confirm.answers[1][1] is False
        assert tools == []

    def test_existing_gradle_preserved_as_default(self):
        """When current_tools has gradle, gradle defaults True, maven defaults False."""
        tools = features._prompt_java_build_tools(["gradle"])

        assert self.typer_confirm.call_count == 2
        # First call: default from ["gradle"] means gradle=True, maven=False
        # Second call: repeats previous answer
        assert tools == ["gradle"]

    def test_returns_both_when_both_confirmed(self, monkeypatch):
        """When both maven and gradle confirmed, return both."""
        # Need to mock typer.confirm to return True both times
        with monkeypatch.context() as m:
            call_count = 0

            def mock_confirm(msg, default=False):
                nonlocal call_count
                call_count += 1
                return True  # Always confirm both

            m.setattr("opencode_framework.sandbox.features.typer.confirm", mock_confirm)
            m.setattr(
                "opencode_framework.sandbox.features.typer.echo",
                lambda *args, **kwargs: None,
            )

            tools = features._prompt_java_build_tools([])

            assert call_count == 2
            assert tools == ["maven", "gradle"]


class TestInteractiveDetection:
    """Tests for features.is_interactive."""

    def test_non_tty_returns_false(self, monkeypatch):
        class _FakeStdin:
            def isatty(self):
                return False

        monkeypatch.setattr(features.sys, "stdin", _FakeStdin())
        assert features.is_interactive() is False

    def test_tty_returns_true(self, monkeypatch):
        class _FakeStdin:
            def isatty(self):
                return True

        monkeypatch.setattr(features.sys, "stdin", _FakeStdin())
        assert features.is_interactive() is True

    def test_missing_isatty_returns_false(self, monkeypatch):
        class _FakeStdin:
            pass  # no isatty method

        monkeypatch.setattr(features.sys, "stdin", _FakeStdin())
        assert features.is_interactive() is False


class TestParsePortMappings:
    """Tests for features.parse_port_mappings."""

    def test_single_port(self):
        assert features.parse_port_mappings("8080:8080") == ["8080:8080"]

    def test_multiple_ports(self):
        assert features.parse_port_mappings("8080:8080, 3000:3000") == [
            "8080:8080",
            "3000:3000",
        ]

    def test_strips_whitespace(self):
        assert features.parse_port_mappings("  8080:8080  ,  3000  ") == [
            "8080:8080",
            "3000",
        ]

    def test_empty_string(self):
        assert features.parse_port_mappings("") == []

    def test_blank_entries_dropped(self):
        assert features.parse_port_mappings("8080:8080, , ,3000:3000") == [
            "8080:8080",
            "3000:3000",
        ]

    def test_protocol_suffix_preserved(self):
        assert features.parse_port_mappings("8443:443/tcp") == ["8443:443/tcp"]


class TestReconcileAuthStub:
    """reconcile_env_for_features pins OCF_GLOBAL_AUTH_PATH to the stub
    for non-mirroring tools (opencode v2)."""

    def _seed_framework(self, tmp_path: Path) -> Path:
        framework = tmp_path / "framework"
        stub = framework / "framework-config" / "opencode" / "stubs"
        stub.mkdir(parents=True)
        (stub / "stub-auth.json").write_text("{}\n")
        return framework

    def _seed_env(self, tmp_path: Path, framework: Path, auth: str) -> Path:
        env_path = tmp_path / ".env"
        env_path.write_text(
            "OCF_LOCAL_FRAMEWORK_PATH="
            f"{framework}\n"
            "OCF_AGENT_TOOL=opencode\n"
            "OCF_GLOBAL_CONFIG_PATH=/home/alice/.config/opencode\n"
            f"OCF_GLOBAL_AUTH_PATH={auth}\n"
        )
        return env_path

    def _hosts(self, monkeypatch) -> None:
        monkeypatch.setattr(features, "host_npmrc_path", lambda: "")
        monkeypatch.setattr(features, "host_m2_settings_path", lambda _: "")
        monkeypatch.setattr(features, "host_gitconfig_path", lambda: "")
        monkeypatch.setattr(features, "host_ssh_dir_path", lambda _: "")

    def test_opencode_pin_rewrites_host_auth_path(self, tmp_path: Path, monkeypatch):
        """A mirrored host auth.json is repinned to the stub."""
        self._hosts(monkeypatch)
        framework = self._seed_framework(tmp_path)
        env_path = self._seed_env(
            tmp_path, framework, "/home/alice/.local/share/opencode/auth.json"
        )

        assert (
            features.reconcile_env_for_features(
                env_path, [], models_enabled=False, agent_tool="opencode"
            )
            is True
        )
        content = env_path.read_text()
        assert (
            "OCF_GLOBAL_AUTH_PATH="
            "${OCF_LOCAL_FRAMEWORK_PATH}/framework-config" in content
        )
        assert "/home/alice/.local/share/opencode/auth.json" not in content

    def test_opencode_pin_inserts_when_missing(self, tmp_path: Path, monkeypatch):
        self._hosts(monkeypatch)
        framework = self._seed_framework(tmp_path)
        env_path = tmp_path / ".env"
        env_path.write_text(
            f"OCF_LOCAL_FRAMEWORK_PATH={framework}\n"
            "OCF_AGENT_TOOL=opencode\n"
            "OCF_GLOBAL_CONFIG_PATH=/home/alice/.config/opencode\n"
        )

        assert (
            features.reconcile_env_for_features(
                env_path, [], models_enabled=False, agent_tool="opencode"
            )
            is True
        )
        assert "OCF_GLOBAL_AUTH_PATH=${OCF_LOCAL_FRAMEWORK_PATH}/framework-config" in (
            env_path.read_text()
        )

    def test_opencode_pin_noop_without_stub(self, tmp_path: Path, monkeypatch):
        """No resolvable stub (framework path missing): line untouched."""
        self._hosts(monkeypatch)
        env_path = self._seed_env(tmp_path, tmp_path / "framework", "/host/auth.json")

        # Mirror-key insertion may change the file; the auth line itself
        # must stay untouched when no stub is resolvable.
        features.reconcile_env_for_features(
            env_path, [], models_enabled=False, agent_tool="opencode"
        )
        assert "OCF_GLOBAL_AUTH_PATH=/host/auth.json" in env_path.read_text()

    def test_dsh_freehand_auth_path_untouched(self, tmp_path: Path, monkeypatch):
        """Mirroring tools keep their credentials value."""
        self._hosts(monkeypatch)
        framework = self._seed_framework(tmp_path)
        env_path = self._seed_env(
            tmp_path, framework, "/home/alice/.dsh/.credentials.yaml"
        )

        features.reconcile_env_for_features(
            env_path, [], models_enabled=False, agent_tool="dsh-freehand"
        )
        assert (
            "OCF_GLOBAL_AUTH_PATH=/home/alice/.dsh/.credentials.yaml"
            in env_path.read_text()
        )


class TestAgentVersionPinWarning:
    """update_features warns when OCF_AGENT_VERSION pins the v1 line."""

    def test_warns_on_v1_pin(self, tmp_path: Path, monkeypatch, capsys):
        monkeypatch.setattr(features, "is_interactive", lambda: True)
        monkeypatch.setattr(
            features,
            "prompt_feature_changes",
            lambda cur, jbt, ssh=None, agent_tool=None: (
                list(cur),
                list(jbt or []),
                [],
            ),
        )
        monkeypatch.setattr(features, "prompt_port_mappings", lambda cur=None: [])
        opencode_dir = tmp_path / ".opencode"
        opencode_dir.mkdir()
        dc = {
            "features": {},
            "initializeCommand": DevcontainerGenerator._build_dockerfile_initializer(
                "opencode", []
            ),
        }
        DevcontainerGenerator._add_agent_install(
            dc, dc["features"], get_tool_spec("opencode")
        )
        (opencode_dir / "devcontainer.json").write_text(json.dumps(dc, indent=2) + "\n")
        (opencode_dir / "docker-compose.yaml").write_text(
            TemplateHandler.render_compose_template(tmp_path.name, [])
        )
        (opencode_dir / ".env").write_text(
            "OCF_LOCAL_FRAMEWORK_PATH=/opt/framework\nOCF_AGENT_VERSION=1.19.5\n"
        )

        features.update_features(opencode_dir, tmp_path.name, "opencode")

        out = capsys.readouterr().out
        assert "pinned to OpenCode 1.x (1.19.5)" in out

    def test_no_warning_on_latest(self, tmp_path: Path, monkeypatch, capsys):
        monkeypatch.setattr(features, "is_interactive", lambda: True)
        monkeypatch.setattr(
            features,
            "prompt_feature_changes",
            lambda cur, jbt, ssh=None, agent_tool=None: (
                list(cur),
                list(jbt or []),
                [],
            ),
        )
        monkeypatch.setattr(features, "prompt_port_mappings", lambda cur=None: [])
        opencode_dir = tmp_path / ".opencode"
        opencode_dir.mkdir()
        dc = {
            "features": {},
            "initializeCommand": DevcontainerGenerator._build_dockerfile_initializer(
                "opencode", []
            ),
        }
        DevcontainerGenerator._add_agent_install(
            dc, dc["features"], get_tool_spec("opencode")
        )
        (opencode_dir / "devcontainer.json").write_text(json.dumps(dc, indent=2) + "\n")
        (opencode_dir / "docker-compose.yaml").write_text(
            TemplateHandler.render_compose_template(tmp_path.name, [])
        )
        (opencode_dir / ".env").write_text(
            "OCF_LOCAL_FRAMEWORK_PATH=/opt/framework\nOCF_AGENT_VERSION=latest\n"
        )

        features.update_features(opencode_dir, tmp_path.name, "opencode")

        out = capsys.readouterr().out
        assert "OpenCode 1.x" not in out


class TestReconcileEnvForFeatures:
    """Tests for features.reconcile_env_for_features."""

    # A "models on" harness: all three stack keys carry the managed
    # defaults (what a pre-feature harness looked like, and what a fresh
    # models-on init renders, minus the comment block).
    BASE_ENV = (
        "REMOTE_USER=root\n"
        "OCF_LOCAL_FRAMEWORK_PATH=/opt/framework\n"
        "OCF_REMOTE_FRAMEWORK_CONFIG_PATH=/opt/ocframework/config\n"
        "OCF_NPMRC_PATH=\n"
        "OCF_M2_SETTINGS_PATH=\n"
        "OCF_GITCONFIG_PATH=\n"
        "OCF_SSH_DIR_PATH=\n"
        "OCF_SSH_AGENT_DIR=/home/alice/.ocframework/ssh-agent\n"
        "OCF_AGENT_TOOL=opencode\n"
        "OCF_MAIN_MODEL=anthropic/claude-opus-4-8\n"
        "OCF_BUILD_MODEL=anthropic/claude-sonnet-4-6\n"
        "OCF_SMALL_MODEL=anthropic/claude-haiku-4-6\n"
    )

    def _seed(self, tmp_path: Path, text: str = None) -> Path:
        env_path = tmp_path / ".env"
        env_path.write_text(text or self.BASE_ENV)
        return env_path

    def test_no_change_returns_false(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(features, "host_npmrc_path", lambda: "")
        monkeypatch.setattr(features, "host_m2_settings_path", lambda _: "")
        monkeypatch.setattr(features, "host_gitconfig_path", lambda: "")
        monkeypatch.setattr(features, "host_ssh_dir_path", lambda _: "")
        env_path = self._seed(tmp_path)

        assert (
            features.reconcile_env_for_features(env_path, [], models_enabled=True)
            is False
        )
        assert env_path.read_text() == self.BASE_ENV

    def test_sets_mirror_paths_from_host_state(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(features, "host_npmrc_path", lambda: "/home/alice/.npmrc")
        monkeypatch.setattr(
            features,
            "host_m2_settings_path",
            lambda m: "/home/alice/.m2/settings.xml" if m else "",
        )
        monkeypatch.setattr(features, "host_gitconfig_path", lambda: "")
        monkeypatch.setattr(features, "host_ssh_dir_path", lambda _: "")
        env_path = self._seed(tmp_path)

        assert (
            features.reconcile_env_for_features(
                env_path, ["maven"], models_enabled=True
            )
            is True
        )
        content = env_path.read_text()
        assert "OCF_NPMRC_PATH=/home/alice/.npmrc" in content
        assert "OCF_M2_SETTINGS_PATH=/home/alice/.m2/settings.xml" in content
        # unrelated lines survive
        assert "OCF_MAIN_MODEL=anthropic/claude-opus-4-8" in content

    def test_clears_stale_mirror_paths(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(features, "host_npmrc_path", lambda: "")
        monkeypatch.setattr(features, "host_m2_settings_path", lambda _: "")
        monkeypatch.setattr(features, "host_gitconfig_path", lambda: "")
        monkeypatch.setattr(features, "host_ssh_dir_path", lambda _: "")
        env_path = self._seed(
            tmp_path,
            self.BASE_ENV.replace(
                "OCF_NPMRC_PATH=", "OCF_NPMRC_PATH=/home/alice/.npmrc\n#dup\n"
            ).replace(
                "OCF_M2_SETTINGS_PATH=",
                "OCF_M2_SETTINGS_PATH=/home/alice/.m2/settings.xml",
            ),
        )

        assert (
            features.reconcile_env_for_features(env_path, [], models_enabled=True)
            is True
        )
        content = env_path.read_text()
        assert "OCF_NPMRC_PATH=\n" in content
        assert "/home/alice/.npmrc" not in content
        assert "OCF_M2_SETTINGS_PATH=\n" in content

    def test_m2_settings_cleared_when_maven_deselected(
        self, tmp_path: Path, monkeypatch
    ):
        monkeypatch.setattr(features, "host_npmrc_path", lambda: "")
        monkeypatch.setattr(
            features,
            "host_m2_settings_path",
            lambda m: "/home/alice/.m2/settings.xml" if m else "",
        )
        monkeypatch.setattr(features, "host_gitconfig_path", lambda: "")
        monkeypatch.setattr(features, "host_ssh_dir_path", lambda _: "")
        env_path = self._seed(
            tmp_path,
            self.BASE_ENV.replace(
                "OCF_M2_SETTINGS_PATH=",
                "OCF_M2_SETTINGS_PATH=/home/alice/.m2/settings.xml",
            ),
        )

        assert (
            features.reconcile_env_for_features(
                env_path, ["gradle"], models_enabled=True
            )
            is True
        )
        assert "OCF_M2_SETTINGS_PATH=\n" in env_path.read_text()

    def test_adds_gradle_opts_when_selected(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(features, "host_npmrc_path", lambda: "")
        monkeypatch.setattr(features, "host_m2_settings_path", lambda _: "")
        monkeypatch.setattr(features, "host_gitconfig_path", lambda: "")
        monkeypatch.setattr(features, "host_ssh_dir_path", lambda _: "")
        env_path = self._seed(tmp_path)

        assert (
            features.reconcile_env_for_features(
                env_path, ["gradle"], models_enabled=True
            )
            is True
        )
        content = env_path.read_text()
        assert f"{GRADLE_ENV_COMMENT}\n{GRADLE_OPTS_LINE}" in content

    def test_gradle_line_idempotent_when_already_present(
        self, tmp_path: Path, monkeypatch
    ):
        monkeypatch.setattr(features, "host_npmrc_path", lambda: "")
        monkeypatch.setattr(features, "host_m2_settings_path", lambda _: "")
        monkeypatch.setattr(features, "host_gitconfig_path", lambda: "")
        monkeypatch.setattr(features, "host_ssh_dir_path", lambda _: "")
        seed = self.BASE_ENV.replace(
            "OCF_AGENT_TOOL=opencode",
            f"{GRADLE_ENV_COMMENT}\n{GRADLE_OPTS_LINE}\nOCF_AGENT_TOOL=opencode",
        )
        env_path = self._seed(tmp_path, seed)

        assert (
            features.reconcile_env_for_features(
                env_path, ["gradle"], models_enabled=True
            )
            is False
        )

    def test_gradle_line_removed_when_deselected(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(features, "host_npmrc_path", lambda: "")
        monkeypatch.setattr(features, "host_m2_settings_path", lambda _: "")
        monkeypatch.setattr(features, "host_gitconfig_path", lambda: "")
        monkeypatch.setattr(features, "host_ssh_dir_path", lambda _: "")
        seed = self.BASE_ENV.replace(
            "OCF_AGENT_TOOL=opencode",
            f"{GRADLE_ENV_COMMENT}\n{GRADLE_OPTS_LINE}\nOCF_AGENT_TOOL=opencode",
        )
        env_path = self._seed(tmp_path, seed)

        assert (
            features.reconcile_env_for_features(env_path, [], models_enabled=True)
            is True
        )
        content = env_path.read_text()
        assert "GRADLE_OPTS" not in content
        assert GRADLE_ENV_COMMENT not in content

    def test_pinned_over_custom_value_when_gradle_selected(
        self, tmp_path: Path, monkeypatch
    ):
        monkeypatch.setattr(features, "host_npmrc_path", lambda: "")
        monkeypatch.setattr(features, "host_m2_settings_path", lambda _: "")
        monkeypatch.setattr(features, "host_gitconfig_path", lambda: "")
        monkeypatch.setattr(features, "host_ssh_dir_path", lambda _: "")
        seed = self.BASE_ENV.replace(
            "OCF_AGENT_TOOL=opencode",
            'GRADLE_OPTS="-Xmx1g"\nOCF_AGENT_TOOL=opencode',
        )
        env_path = self._seed(tmp_path, seed)

        assert (
            features.reconcile_env_for_features(
                env_path, ["gradle"], models_enabled=True
            )
            is True
        )
        content = env_path.read_text()
        assert GRADLE_OPTS_LINE in content
        assert "-Xmx1g" not in content

    def test_custom_gradle_opts_survive_deselection(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(features, "host_npmrc_path", lambda: "")
        monkeypatch.setattr(features, "host_m2_settings_path", lambda _: "")
        monkeypatch.setattr(features, "host_gitconfig_path", lambda: "")
        monkeypatch.setattr(features, "host_ssh_dir_path", lambda _: "")
        seed = self.BASE_ENV.replace(
            "OCF_AGENT_TOOL=opencode",
            'GRADLE_OPTS="-Xmx1g"\nOCF_AGENT_TOOL=opencode',
        )
        env_path = self._seed(tmp_path, seed)

        assert (
            features.reconcile_env_for_features(env_path, [], models_enabled=True)
            is False
        )
        assert 'GRADLE_OPTS="-Xmx1g"' in env_path.read_text()

    def test_inserts_missing_keys_after_anchors(self, tmp_path: Path, monkeypatch):
        """Legacy .env files without the mirror keys gain them in place."""
        monkeypatch.setattr(features, "host_npmrc_path", lambda: "/home/alice/.npmrc")
        monkeypatch.setattr(features, "host_m2_settings_path", lambda _: "")
        monkeypatch.setattr(features, "host_gitconfig_path", lambda: "")
        monkeypatch.setattr(features, "host_ssh_dir_path", lambda _: "")
        legacy = (
            "REMOTE_USER=root\n"
            "OCF_LOCAL_FRAMEWORK_PATH=/opt/framework\n"
            "OCF_REMOTE_FRAMEWORK_CONFIG_PATH=/opt/ocframework/config\n"
            "OCF_AGENT_TOOL=opencode\n"
        )
        env_path = self._seed(tmp_path, legacy)

        assert (
            features.reconcile_env_for_features(
                env_path, ["gradle"], models_enabled=True
            )
            is True
        )
        content = env_path.read_text()
        assert "OCF_NPMRC_PATH=/home/alice/.npmrc" in content
        assert "OCF_M2_SETTINGS_PATH=" in content
        assert GRADLE_OPTS_LINE in content
        lines = content.split("\n")
        npmrc_idx = lines.index("OCF_NPMRC_PATH=/home/alice/.npmrc")
        m2_idx = lines.index("OCF_M2_SETTINGS_PATH=")
        gradle_idx = lines.index(GRADLE_OPTS_LINE)
        assert npmrc_idx < m2_idx < gradle_idx

    def test_gitconfig_refreshed_from_host_state(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(features, "host_npmrc_path", lambda: "")
        monkeypatch.setattr(features, "host_m2_settings_path", lambda _: "")
        monkeypatch.setattr(
            features, "host_gitconfig_path", lambda: "/home/alice/.gitconfig"
        )
        monkeypatch.setattr(features, "host_ssh_dir_path", lambda _: "")
        env_path = self._seed(
            tmp_path,
            self.BASE_ENV.replace(
                "OCF_GITCONFIG_PATH=", "OCF_GITCONFIG_PATH=/stale/path"
            ),
        )

        assert (
            features.reconcile_env_for_features(env_path, [], models_enabled=True)
            is True
        )
        content = env_path.read_text()
        assert "OCF_GITCONFIG_PATH=/home/alice/.gitconfig\n" in content
        assert "/stale/path" not in content

    def test_ssh_dir_set_and_cleared_with_feature_flag(
        self, tmp_path: Path, monkeypatch
    ):
        monkeypatch.setattr(features, "host_npmrc_path", lambda: "")
        monkeypatch.setattr(features, "host_m2_settings_path", lambda _: "")
        monkeypatch.setattr(features, "host_gitconfig_path", lambda: "")
        monkeypatch.setattr(
            features, "host_ssh_dir_path", lambda e: "/home/alice/.ssh" if e else ""
        )
        env_path = self._seed(
            tmp_path,
            self.BASE_ENV.replace(
                "OCF_SSH_DIR_PATH=", "OCF_SSH_DIR_PATH=/home/alice/.ssh"
            ),
        )

        assert (
            features.reconcile_env_for_features(
                env_path, [], models_enabled=True, ssh_enabled=True
            )
            is False
        )
        assert (
            features.reconcile_env_for_features(
                env_path, [], models_enabled=True, ssh_enabled=False
            )
            is True
        )
        assert "OCF_SSH_DIR_PATH=\n" in env_path.read_text()

    def test_inserts_gitconfig_and_ssh_after_anchor_chain(
        self, tmp_path: Path, monkeypatch
    ):
        """Legacy .env gains gitconfig/ssh keys in template order, past
        the gradle block when present."""
        monkeypatch.setattr(features, "host_npmrc_path", lambda: "")
        monkeypatch.setattr(features, "host_m2_settings_path", lambda _: "")
        monkeypatch.setattr(
            features, "host_gitconfig_path", lambda: "/home/alice/.gitconfig"
        )
        monkeypatch.setattr(
            features, "host_ssh_dir_path", lambda e: "/home/alice/.ssh" if e else ""
        )
        legacy = (
            "REMOTE_USER=root\n"
            "OCF_LOCAL_FRAMEWORK_PATH=/opt/framework\n"
            "OCF_REMOTE_FRAMEWORK_CONFIG_PATH=/opt/ocframework/config\n"
            "OCF_AGENT_TOOL=opencode\n"
        )
        env_path = self._seed(tmp_path, legacy)

        assert (
            features.reconcile_env_for_features(
                env_path, ["gradle"], models_enabled=False, ssh_enabled=True
            )
            is True
        )
        lines = env_path.read_text().split("\n")
        npmrc_idx = lines.index("OCF_NPMRC_PATH=")
        m2_idx = lines.index("OCF_M2_SETTINGS_PATH=")
        gradle_idx = lines.index(GRADLE_OPTS_LINE)
        gitconfig_idx = lines.index("OCF_GITCONFIG_PATH=/home/alice/.gitconfig")
        ssh_idx = lines.index("OCF_SSH_DIR_PATH=/home/alice/.ssh")
        assert npmrc_idx < m2_idx < gradle_idx < gitconfig_idx < ssh_idx

    def test_no_docker_host_added_when_selected(self, tmp_path: Path, monkeypatch):
        """The pinned DOCKER_HOST lives in the compose environment block;
        enabling docker must not write it into .env."""
        monkeypatch.setattr(features, "host_npmrc_path", lambda: "")
        monkeypatch.setattr(features, "host_m2_settings_path", lambda _: "")
        monkeypatch.setattr(features, "host_gitconfig_path", lambda: "")
        monkeypatch.setattr(features, "host_ssh_dir_path", lambda _: "")
        env_path = self._seed(tmp_path)

        assert (
            features.reconcile_env_for_features(env_path, [], models_enabled=True)
            is False
        )
        assert "DOCKER_HOST" not in env_path.read_text()

    def test_legacy_managed_docker_host_stripped_when_docker_selected(
        self, tmp_path: Path, monkeypatch
    ):
        """Legacy managed .env lines are migrated away unconditionally
        (docker feature on or off): compose owns the pinned default."""
        monkeypatch.setattr(features, "host_npmrc_path", lambda: "")
        monkeypatch.setattr(features, "host_m2_settings_path", lambda _: "")
        monkeypatch.setattr(features, "host_gitconfig_path", lambda: "")
        monkeypatch.setattr(features, "host_ssh_dir_path", lambda _: "")
        seed = self.BASE_ENV.replace(
            "OCF_AGENT_TOOL=opencode",
            f"{DOCKER_ENV_COMMENT}\n{DOCKER_HOST_LINE}\nOCF_AGENT_TOOL=opencode",
        )
        env_path = self._seed(tmp_path, seed)

        assert (
            features.reconcile_env_for_features(env_path, [], models_enabled=True)
            is True
        )
        content = env_path.read_text()
        assert DOCKER_HOST_LINE not in content
        assert DOCKER_ENV_COMMENT not in content

    def test_legacy_managed_docker_host_stripped_when_deselected(
        self, tmp_path: Path, monkeypatch
    ):
        monkeypatch.setattr(features, "host_npmrc_path", lambda: "")
        monkeypatch.setattr(features, "host_m2_settings_path", lambda _: "")
        monkeypatch.setattr(features, "host_gitconfig_path", lambda: "")
        monkeypatch.setattr(features, "host_ssh_dir_path", lambda _: "")
        seed = self.BASE_ENV.replace(
            "OCF_AGENT_TOOL=opencode",
            f"{DOCKER_ENV_COMMENT}\n{DOCKER_HOST_LINE}\nOCF_AGENT_TOOL=opencode",
        )
        env_path = self._seed(tmp_path, seed)

        assert (
            features.reconcile_env_for_features(env_path, [], models_enabled=True)
            is True
        )
        content = env_path.read_text()
        assert "DOCKER_HOST" not in content
        assert DOCKER_ENV_COMMENT not in content

    def test_custom_docker_host_survives(self, tmp_path: Path, monkeypatch):
        """Custom DOCKER_HOST values survive reconciliation (any feature
        state): they override the compose entry's pinned default."""
        monkeypatch.setattr(features, "host_npmrc_path", lambda: "")
        monkeypatch.setattr(features, "host_m2_settings_path", lambda _: "")
        monkeypatch.setattr(features, "host_gitconfig_path", lambda: "")
        monkeypatch.setattr(features, "host_ssh_dir_path", lambda _: "")
        seed = self.BASE_ENV.replace(
            "OCF_AGENT_TOOL=opencode",
            "DOCKER_HOST=tcp://elsewhere:2375\nOCF_AGENT_TOOL=opencode",
        )
        env_path = self._seed(tmp_path, seed)

        assert (
            features.reconcile_env_for_features(env_path, [], models_enabled=True)
            is False
        )
        assert "DOCKER_HOST=tcp://elsewhere:2375" in env_path.read_text()


class TestReconcileModelStack:
    """The 'models' feature values in reconcile_env_for_features."""

    def _stub_hosts(self, monkeypatch) -> None:
        monkeypatch.setattr(features, "host_npmrc_path", lambda: "")
        monkeypatch.setattr(features, "host_m2_settings_path", lambda _: "")
        monkeypatch.setattr(features, "host_gitconfig_path", lambda: "")
        monkeypatch.setattr(features, "host_ssh_dir_path", lambda _: "")

    def test_models_off_empties_managed_defaults(self, tmp_path: Path, monkeypatch):
        """Feature off: managed default values are emptied but the keys
        stay present (empty = off, never absent — qwen's framework
        settings reference the vars)."""
        self._stub_hosts(monkeypatch)
        env_path = tmp_path / ".env"
        env_path.write_text(TestReconcileEnvForFeatures.BASE_ENV)

        assert (
            features.reconcile_env_for_features(env_path, [], models_enabled=False)
            is True
        )
        content = env_path.read_text()
        for key in MODEL_STACK_DEFAULTS:
            assert f"{key}=\n" in content

    def test_models_off_preserves_custom_values(self, tmp_path: Path, monkeypatch):
        """Custom values survive the off state (GRADLE_OPTS semantics:
        only managed defaults are emptied)."""
        self._stub_hosts(monkeypatch)
        seed = TestReconcileEnvForFeatures.BASE_ENV
        for key in MODEL_STACK_DEFAULTS:
            seed = seed.replace(
                f"{key}={MODEL_STACK_DEFAULTS[key]}", f"{key}=custom/{key}"
            )
        env_path = tmp_path / ".env"
        env_path.write_text(seed)

        assert (
            features.reconcile_env_for_features(env_path, [], models_enabled=False)
            is False
        )
        for key in MODEL_STACK_DEFAULTS:
            assert f"{key}=custom/{key}" in env_path.read_text()

    def test_models_on_fills_empty_values(self, tmp_path: Path, monkeypatch):
        """Feature on: empty values are filled with the managed
        defaults; already-set values survive untouched."""
        self._stub_hosts(monkeypatch)
        seed = TestReconcileEnvForFeatures.BASE_ENV
        for key in MODEL_STACK_DEFAULTS:
            seed = seed.replace(f"{key}={MODEL_STACK_DEFAULTS[key]}", f"{key}=")
        env_path = tmp_path / ".env"
        env_path.write_text(seed)

        assert (
            features.reconcile_env_for_features(env_path, [], models_enabled=True)
            is True
        )
        content = env_path.read_text()
        for key, default in MODEL_STACK_DEFAULTS.items():
            assert f"{key}={default}\n" in content

    def test_models_on_preserves_custom_values(self, tmp_path: Path, monkeypatch):
        """Feature on: non-empty values win over the managed defaults
        (reconfigure fills only empty slots)."""
        self._stub_hosts(monkeypatch)
        env_path = tmp_path / ".env"
        env_path.write_text(
            TestReconcileEnvForFeatures.BASE_ENV.replace(
                "OCF_BUILD_MODEL=anthropic/claude-sonnet-4-6",
                "OCF_BUILD_MODEL=openai/gpt-5.2",
            )
        )

        assert (
            features.reconcile_env_for_features(env_path, [], models_enabled=True)
            is False
        )
        assert "OCF_BUILD_MODEL=openai/gpt-5.2" in env_path.read_text()

    def test_models_roundtrip_is_idempotent(self, tmp_path: Path, monkeypatch):
        """A second reconcile of the same state changes nothing: the
        managed defaults are emptied once, then stay empty."""
        self._stub_hosts(monkeypatch)
        env_path = tmp_path / ".env"
        env_path.write_text(TestReconcileEnvForFeatures.BASE_ENV)

        assert (
            features.reconcile_env_for_features(env_path, [], models_enabled=False)
            is True
        )
        assert (
            features.reconcile_env_for_features(env_path, [], models_enabled=False)
            is False
        )
        for key in MODEL_STACK_DEFAULTS:
            assert f"{key}=\n" in env_path.read_text()

    def test_models_keys_healed_as_block_when_all_missing(
        self, tmp_path: Path, monkeypatch
    ):
        """Whole-block deletion heals with the full managed block after
        OCF_AGENT_VERSION (matching the fresh render); a second heal is
        a no-op (byte-stable)."""
        self._stub_hosts(monkeypatch)
        env_path = tmp_path / ".env"
        env_path.write_text("OCF_AGENT_VERSION=latest\nOCF_AGENT_TOOL=opencode\n")

        assert (
            features.reconcile_env_for_features(env_path, [], models_enabled=False)
            is True
        )
        content = env_path.read_text()
        lines = content.split("\n")
        idx_version = lines.index("OCF_AGENT_VERSION=latest")
        block = model_stack_env_lines(False)
        assert "\n".join(block) in content
        for line in block:
            assert lines.index(line) > idx_version

        assert (
            features.reconcile_env_for_features(env_path, [], models_enabled=False)
            is False
        )

    def test_models_partial_heal_inserts_only_missing_keys(
        self, tmp_path: Path, monkeypatch
    ):
        """Partial deletion inserts only the missing keys, without the
        comment block; existing values are untouched."""
        self._stub_hosts(monkeypatch)
        env_path = tmp_path / ".env"
        env_path.write_text(
            "OCF_AGENT_VERSION=latest\n"
            "OCF_MAIN_MODEL=zai/glm-5.1\n"
            "OCF_AGENT_TOOL=opencode\n"
        )

        assert (
            features.reconcile_env_for_features(env_path, [], models_enabled=False)
            is True
        )
        content = env_path.read_text()
        assert "OCF_MAIN_MODEL=zai/glm-5.1" in content
        assert "OCF_BUILD_MODEL=\n" in content
        assert "OCF_SMALL_MODEL=\n" in content
        assert MODEL_STACK_COMMENT_LINES[0] not in content

    def test_models_export_prefixed_lines_normalized(self, tmp_path: Path, monkeypatch):
        """export-prefixed model lines are normalized to the managed
        bare KEY= form (and keep the feature semantics)."""
        self._stub_hosts(monkeypatch)
        env_path = tmp_path / ".env"
        env_path.write_text("export OCF_MAIN_MODEL=\nOCF_AGENT_TOOL=opencode\n")

        assert (
            features.reconcile_env_for_features(env_path, [], models_enabled=True)
            is True
        )
        content = env_path.read_text()
        assert "export OCF_MAIN_MODEL" not in content
        assert "OCF_MAIN_MODEL=anthropic/claude-opus-4-8\n" in content

    def test_models_duplicate_lines_deduplicated(self, tmp_path: Path, monkeypatch):
        """Duplicate model-key lines are collapsed to the first
        occurrence (mirroring the mirror-key handling)."""
        self._stub_hosts(monkeypatch)
        env_path = tmp_path / ".env"
        env_path.write_text(
            "OCF_MAIN_MODEL=custom/model\n"
            "OCF_MAIN_MODEL=anthropic/claude-opus-4-8\n"
            "OCF_AGENT_TOOL=opencode\n"
        )

        assert (
            features.reconcile_env_for_features(env_path, [], models_enabled=False)
            is True
        )
        content = env_path.read_text()
        assert content.count("OCF_MAIN_MODEL=") == 1
        assert "OCF_MAIN_MODEL=custom/model\n" in content


class TestModelsFeatureInUpdateFeatures:
    """update_features detection and reconciliation of the models feature."""

    def _seed_harness(self, tmp_path: Path, env_text: str) -> Path:
        opencode_dir = tmp_path / ".opencode"
        opencode_dir.mkdir()
        dc = {
            "features": {},
            "initializeCommand": DevcontainerGenerator._build_dockerfile_initializer(
                "opencode", []
            ),
        }
        DevcontainerGenerator._add_agent_install(
            dc, dc["features"], get_tool_spec("opencode")
        )
        (opencode_dir / "devcontainer.json").write_text(json.dumps(dc, indent=2) + "\n")
        (opencode_dir / "docker-compose.yaml").write_text(
            TemplateHandler.render_compose_template(tmp_path.name, [])
        )
        (opencode_dir / ".env").write_text(env_text)
        return opencode_dir

    def test_detects_models_from_non_empty_env_values(
        self, tmp_path: Path, monkeypatch
    ):
        """The feature state lives in .env (no devcontainer/compose
        footprint): any non-empty value means on, so an existing
        models-on harness is byte-stable under a non-interactive
        reconfigure."""
        monkeypatch.setattr(features, "is_interactive", lambda: False)
        monkeypatch.setattr(features, "host_npmrc_path", lambda: "")
        monkeypatch.setattr(features, "host_m2_settings_path", lambda _: "")
        monkeypatch.setattr(features, "host_gitconfig_path", lambda: "")
        monkeypatch.setattr(features, "host_ssh_dir_path", lambda _: "")
        env_text = TestReconcileEnvForFeatures.BASE_ENV
        opencode_dir = self._seed_harness(tmp_path, env_text)

        features.update_features(opencode_dir, tmp_path.name, "opencode")

        assert (opencode_dir / ".env").read_text() == env_text

    def test_deselection_empties_managed_defaults(self, tmp_path: Path, monkeypatch):
        """Toggling the feature off in the prompt empties the managed
        default values while keeping the keys (empty = off, never
        absent); custom values would survive (reconcile semantics)."""
        monkeypatch.setattr(features, "is_interactive", lambda: True)
        monkeypatch.setattr(
            features,
            "prompt_feature_changes",
            lambda cur, jbt, ssh=None, agent_tool=None: ([], [], []),
        )
        monkeypatch.setattr(features, "prompt_port_mappings", lambda cur=None: [])
        monkeypatch.setattr(features, "host_npmrc_path", lambda: "")
        monkeypatch.setattr(features, "host_m2_settings_path", lambda _: "")
        monkeypatch.setattr(features, "host_gitconfig_path", lambda: "")
        monkeypatch.setattr(features, "host_ssh_dir_path", lambda _: "")
        env_text = TestReconcileEnvForFeatures.BASE_ENV
        opencode_dir = self._seed_harness(tmp_path, env_text)

        features.update_features(opencode_dir, tmp_path.name, "opencode")

        content = (opencode_dir / ".env").read_text()
        for key in MODEL_STACK_DEFAULTS:
            assert f"{key}=\n" in content

    def test_warns_when_custom_values_survive_feature_off(
        self, tmp_path: Path, monkeypatch, capsys
    ):
        """Custom values surviving the off state are reported (YELLOW),
        so the user knows models are still pinned via env."""
        monkeypatch.setattr(features, "is_interactive", lambda: True)
        monkeypatch.setattr(
            features,
            "prompt_feature_changes",
            lambda cur, jbt, ssh=None, agent_tool=None: ([], [], []),
        )
        monkeypatch.setattr(features, "prompt_port_mappings", lambda cur=None: [])
        monkeypatch.setattr(features, "host_npmrc_path", lambda: "")
        monkeypatch.setattr(features, "host_m2_settings_path", lambda _: "")
        monkeypatch.setattr(features, "host_gitconfig_path", lambda: "")
        monkeypatch.setattr(features, "host_ssh_dir_path", lambda _: "")
        env_text = TestReconcileEnvForFeatures.BASE_ENV.replace(
            "OCF_MAIN_MODEL=anthropic/claude-opus-4-8", "OCF_MAIN_MODEL=zai/glm-5.1"
        )
        opencode_dir = self._seed_harness(tmp_path, env_text)

        features.update_features(opencode_dir, tmp_path.name, "opencode")

        out = capsys.readouterr().out
        assert "OCF_MAIN_MODEL=zai/glm-5.1" in out
        assert "custom model-stack values" in out
        assert "OCF_MAIN_MODEL=zai/glm-5.1" in (opencode_dir / ".env").read_text()


class TestModelsFeaturePromptGating:
    """The models prompt is gated on ToolSpec.model_env_stack."""

    @pytest.fixture(autouse=True)
    def _stub_confirm(self, monkeypatch):
        asked: List[str] = []
        monkeypatch.setattr(
            features,
            "_prompt_single_feature",
            lambda key, desc, default: asked.append(key) or False,
        )
        self.asked = asked

    def test_offered_for_opencode(self):
        selected, _, _ = features.prompt_feature_changes([], agent_tool="opencode")
        assert "models" in self.asked
        assert "models" not in selected

    def test_offered_for_qwen(self):
        features.prompt_feature_changes([], agent_tool="qwen")
        assert "models" in self.asked

    def test_hidden_for_dsh_freehand(self):
        selected, _, _ = features.prompt_feature_changes([], agent_tool="dsh-freehand")
        assert "models" not in self.asked
        assert "models" not in selected


class TestParseSshFiles:
    """Tests for features.parse_ssh_files."""

    def test_parses_comma_list(self):
        assert features.parse_ssh_files("config, known_hosts") == [
            "config",
            "known_hosts",
        ]

    def test_normalizes_dot_slash(self):
        assert features.parse_ssh_files("./config, ./sub/x") == [
            "config",
            "sub/x",
        ]

    def test_dedups_first_occurrence_wins(self):
        assert features.parse_ssh_files("config, known_hosts, config") == [
            "config",
            "known_hosts",
        ]

    def test_blank_entries_dropped(self):
        assert features.parse_ssh_files(" , config , ") == ["config"]

    def test_empty_string(self):
        assert features.parse_ssh_files("") == []


class TestValidateSshFileEntries:
    """Tests for features.validate_ssh_file_entries."""

    def _ssh_home(self, tmp_path: Path) -> Path:
        ssh_home = tmp_path / "home" / ".ssh"
        ssh_home.mkdir(parents=True)
        (ssh_home / "config").write_text("Host *\n")
        (ssh_home / "sub").mkdir()
        (ssh_home / "sub" / "extra.conf").write_text("")
        return ssh_home

    def test_valid_relative_file_passes(self, tmp_path: Path):
        valid, problems = features.validate_ssh_file_entries(
            ["config"], self._ssh_home(tmp_path)
        )
        assert valid == ["config"]
        assert problems == []

    def test_nested_file_passes(self, tmp_path: Path):
        valid, problems = features.validate_ssh_file_entries(
            ["sub/extra.conf"], self._ssh_home(tmp_path)
        )
        assert valid == ["sub/extra.conf"]
        assert problems == []

    def test_absolute_rejected(self, tmp_path: Path):
        valid, problems = features.validate_ssh_file_entries(
            ["/etc/passwd"], self._ssh_home(tmp_path)
        )
        assert valid == []
        assert "must be relative" in problems[0]

    def test_dotdot_rejected(self, tmp_path: Path):
        valid, problems = features.validate_ssh_file_entries(
            ["../escape"], self._ssh_home(tmp_path)
        )
        assert valid == []
        assert "'..' segments" in problems[0]

    def test_colon_rejected(self, tmp_path: Path):
        valid, problems = features.validate_ssh_file_entries(
            ["a:b"], self._ssh_home(tmp_path)
        )
        assert valid == []
        assert "':'" in problems[0]

    def test_missing_rejected(self, tmp_path: Path):
        valid, problems = features.validate_ssh_file_entries(
            ["gone"], self._ssh_home(tmp_path)
        )
        assert valid == []
        assert "not found" in problems[0]

    def test_directory_rejected(self, tmp_path: Path):
        valid, problems = features.validate_ssh_file_entries(
            ["sub"], self._ssh_home(tmp_path)
        )
        assert valid == []
        assert "not a regular file" in problems[0]

    def test_socket_rejected(self, tmp_path: Path):
        import socket as socket_mod

        ssh_home = self._ssh_home(tmp_path)
        sock = socket_mod.socket(socket_mod.AF_UNIX)
        sock.bind(str(ssh_home / "agent.sock"))
        valid, problems = features.validate_ssh_file_entries(["agent.sock"], ssh_home)
        assert valid == []
        assert "not a regular file" in problems[0]

    def test_private_key_allowed_explicitly(self, tmp_path: Path):
        """Private key material can be mounted when the user types it
        explicitly; the caller is expected to warn."""
        ssh_home = self._ssh_home(tmp_path)
        (ssh_home / "id_ed25519").write_text("-----BEGIN OPENSSH PRIVATE KEY-----\n")
        valid, problems = features.validate_ssh_file_entries(["id_ed25519"], ssh_home)
        assert valid == ["id_ed25519"]
        assert problems == []


class TestPromptSshFiles:
    """Tests for features.prompt_ssh_files."""

    def _ssh_home(self, tmp_path: Path) -> Path:
        home = tmp_path / "home"
        ssh_home = home / ".ssh"
        ssh_home.mkdir(parents=True)
        (ssh_home / "config").write_text("Host *\n")
        (ssh_home / "known_hosts").write_text("")
        (ssh_home / "id_ed25519").write_text("-----BEGIN OPENSSH PRIVATE KEY-----\n")
        return home

    def _patch_candidates(self, monkeypatch, tmp_path: Path):
        home = self._ssh_home(tmp_path)
        monkeypatch.setattr(features, "get_local_home", lambda: home)
        monkeypatch.setattr(features.typer, "echo", lambda *a, **kw: None)
        return home

    def test_defaults_to_candidates_and_parses(self, tmp_path: Path, monkeypatch):
        self._patch_candidates(monkeypatch, tmp_path)
        monkeypatch.setattr(
            features.typer, "prompt", lambda *a, **kw: "config, known_hosts"
        )
        assert features.prompt_ssh_files() == ["config", "known_hosts"]

    def test_current_list_is_the_default(self, tmp_path: Path, monkeypatch):
        self._patch_candidates(monkeypatch, tmp_path)
        seen = {}
        monkeypatch.setattr(features.typer, "echo", lambda *a, **kw: None)

        def fake_prompt(msg, default="", show_default=True):
            seen["default"] = default
            return default

        monkeypatch.setattr(features.typer, "prompt", fake_prompt)
        assert features.prompt_ssh_files(["config"]) == ["config"]
        assert seen["default"] == "config"

    def test_invalid_entry_reprompts(self, tmp_path: Path, monkeypatch):
        self._patch_candidates(monkeypatch, tmp_path)
        answers = iter(["/abs/path", "config"])

        def fake_prompt(msg, default="", show_default=True):
            return next(answers)

        warnings: list = []
        monkeypatch.setattr(features.typer, "prompt", fake_prompt)
        monkeypatch.setattr(
            features.typer,
            "secho",
            lambda *a, **kw: warnings.append(str(a[0])),
        )
        assert features.prompt_ssh_files([]) == ["config"]
        assert any("must be relative" in w for w in warnings)

    def test_private_selection_warns(self, tmp_path: Path, monkeypatch):
        self._patch_candidates(monkeypatch, tmp_path)
        monkeypatch.setattr(features.typer, "prompt", lambda *a, **kw: "id_ed25519")
        warnings: list = []
        monkeypatch.setattr(
            features.typer,
            "secho",
            lambda *a, **kw: warnings.append(str(a[0])),
        )
        assert features.prompt_ssh_files([]) == ["id_ed25519"]
        assert any("looks like a private key" in w for w in warnings)


class TestSshDirCandidates:
    """Tests for config.ssh_dir_candidates."""

    def _home(self, tmp_path: Path) -> Path:
        home = tmp_path / "home"
        ssh_home = home / ".ssh"
        ssh_home.mkdir(parents=True)
        (ssh_home / "config").write_text("Host github.com\n")
        (ssh_home / "known_hosts").write_text("github.com ssh-ed25519 AAA\n")
        (ssh_home / "id_ed25519.pub").write_text("ssh-ed25519 AAA comment\n")
        (ssh_home / "id_ed25519").write_text(
            "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXk=\n"
        )
        (ssh_home / "backup.pem").write_text("irrelevant content\n")
        (ssh_home / "legacy").write_text("Proc-Type: 4,ENCRYPTED\n")
        (ssh_home / "putty.ppk").write_text("PuTTY-User-Key-File-3\n")
        (ssh_home / "config.d").mkdir()
        (ssh_home / "config.d" / "work.conf").write_text("Host work\n")
        (ssh_home / "a:b").write_text("unrenderable name\n")
        return home

    def test_classification(self, tmp_path: Path, monkeypatch):
        home = self._home(tmp_path)
        monkeypatch.setattr("opencode_framework.config.get_local_home", lambda: home)
        mountable, excluded = ssh_dir_candidates()
        assert mountable == [
            "config",
            "config.d/work.conf",
            "id_ed25519.pub",
            "known_hosts",
        ]
        assert excluded == ["a:b", "backup.pem", "id_ed25519", "legacy", "putty.ppk"]

    def test_missing_dir_yields_empty(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(
            "opencode_framework.config.get_local_home",
            lambda: tmp_path / "nowhere",
        )
        assert ssh_dir_candidates() == ([], [])

    def test_unreadable_file_fails_closed(self, tmp_path: Path, monkeypatch):
        home = self._home(tmp_path)
        monkeypatch.setattr("opencode_framework.config.get_local_home", lambda: home)
        real_open = open

        def fake_open(path, *args, **kwargs):
            if str(path).endswith("known_hosts"):
                raise PermissionError(13, "denied")
            return real_open(path, *args, **kwargs)

        monkeypatch.setattr("builtins.open", fake_open)
        mountable, excluded = ssh_dir_candidates()
        assert "known_hosts" in excluded
        assert "known_hosts" not in mountable

    def test_socket_file_skipped(self, tmp_path: Path, monkeypatch):
        import socket as socket_mod

        home = self._home(tmp_path)
        sock = socket_mod.socket(socket_mod.AF_UNIX)
        sock.bind(str(home / ".ssh" / "control-%r"))
        monkeypatch.setattr("opencode_framework.config.get_local_home", lambda: home)
        mountable, excluded = ssh_dir_candidates()
        assert not any("control-" in entry for entry in mountable + excluded)


class TestSshFeatureDescSuffix:
    """Tests for the concrete file sample in the ssh feature prompt."""

    @pytest.fixture(autouse=True)
    def _quiet_prompts(self, monkeypatch):
        monkeypatch.setattr(features.typer, "echo", lambda *a, **kw: None)
        self.confirmed: list = []

        def fake_confirm(msg, default=False):
            self.confirmed.append(msg)
            return False

        monkeypatch.setattr(features.typer, "confirm", fake_confirm)

    def test_suffix_lists_up_to_three_files(self, monkeypatch):
        monkeypatch.setattr(
            features,
            "ssh_dir_candidates",
            lambda: (
                ["config", "known_hosts", "id_ed25519.pub", "certs/ca.pub"],
                ["id_ed25519"],
            ),
        )
        features.prompt_feature_changes([], None)
        ssh_msg = next(m for m in self.confirmed if "SSH files" in m)
        assert (
            "found: ~/.ssh/config, ~/.ssh/known_hosts, "
            "~/.ssh/id_ed25519.pub, +1 more" in ssh_msg
        )
        # private key never sampled (the .pub sibling is)
        assert "~/.ssh/id_ed25519," not in ssh_msg
        assert "~/.ssh/id_ed25519.pub" in ssh_msg

    def test_no_suffix_when_nothing_mountable(self, monkeypatch):
        monkeypatch.setattr(
            features, "ssh_dir_candidates", lambda: ([], ["id_ed25519"])
        )
        features.prompt_feature_changes([], None)
        ssh_msg = next(m for m in self.confirmed if "SSH files" in m)
        assert "found:" not in ssh_msg


class TestSshAgentManagedLines:
    """The ssh-agent footprint as static managed compose lines."""

    def test_legacy_harness_gains_agent_lines(self):
        """A pre-agent-forwarding compose gains both managed lines on
        any rebuild (the footprint is not feature-gated)."""
        text = (
            _render_compose("myrepo", ["python"])
            .replace(SSH_AGENT_MOUNT_LINE + "\n", "")
            .replace(SSH_AGENT_SOCK_ENV_LINE + "\n", "")
        )
        assert SSH_AGENT_MOUNT_LINE not in text
        assert SSH_AGENT_SOCK_ENV_LINE not in text
        rebuilt = ComposeGenerator.rebuild_features(
            text, "myrepo", ["python"], ssh_files=[]
        )
        assert SSH_AGENT_MOUNT_LINE in rebuilt
        assert SSH_AGENT_SOCK_ENV_LINE in rebuilt

    def test_agent_lines_idempotent(self):
        text = _render_compose("myrepo", ["docker"])
        once = ComposeGenerator.rebuild_features(
            text, "myrepo", ["docker"], ssh_files=[]
        )
        twice = ComposeGenerator.rebuild_features(
            once, "myrepo", ["docker"], ssh_files=[]
        )
        assert once == twice
        assert once == text

    def test_agent_env_line_after_docker_host(self):
        """Environment order matches the fresh render: XDG_CACHE_HOME,
        DOCKER_HOST, the Ryuk reaper entry (docker feature), then the
        SSH_AUTH_SOCK entry."""
        text = _render_compose("myrepo", ["docker"])
        idx_cache = text.index("      - XDG_CACHE_HOME")
        idx_docker = text.index(DOCKER_HOST_ENV_LINE)
        idx_ryuk = text.index(TESTCONTAINERS_RYUK_ENV_LINE)
        idx_agent = text.index(SSH_AGENT_SOCK_ENV_LINE)
        assert idx_cache < idx_docker < idx_ryuk < idx_agent

    def test_agent_env_line_after_xdg_without_docker(self):
        text = _render_compose("myrepo", [])
        idx_cache = text.index("      - XDG_CACHE_HOME")
        idx_agent = text.index(SSH_AGENT_SOCK_ENV_LINE)
        assert idx_cache < idx_agent


class TestReconcileSshAgentDir:
    """OCF_SSH_AGENT_DIR management in reconcile_env_for_features."""

    @pytest.fixture(autouse=True)
    def _pin_default_dir(self, monkeypatch):
        monkeypatch.setattr(
            features,
            "host_ssh_agent_dir",
            lambda env=None: Path("/home/alice/.ocframework/ssh-agent"),
        )

    def _seed_without_key(self, tmp_path: Path) -> Path:
        env_path = tmp_path / ".env"
        env_path.write_text("OCF_SSH_DIR_PATH=\nOCF_AGENT_TOOL=opencode\n")
        return env_path

    def test_inserted_when_missing(self, tmp_path: Path):
        env_path = self._seed_without_key(tmp_path)
        assert (
            features.reconcile_env_for_features(env_path, [], models_enabled=True)
            is True
        )
        content = env_path.read_text()
        assert "OCF_SSH_AGENT_DIR=/home/alice/.ocframework/ssh-agent" in content
        assert "OCF_SSH_DIR_PATH=\n" in content

    def test_user_value_preserved(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(features, "host_npmrc_path", lambda: "")
        monkeypatch.setattr(features, "host_m2_settings_path", lambda _: "")
        monkeypatch.setattr(features, "host_gitconfig_path", lambda: "")
        monkeypatch.setattr(features, "host_ssh_dir_path", lambda _: "")
        env_path = tmp_path / ".env"
        env_path.write_text(
            TestReconcileEnvForFeatures.BASE_ENV.replace(
                "OCF_SSH_AGENT_DIR=/home/alice/.ocframework/ssh-agent",
                "OCF_SSH_AGENT_DIR=/custom/agent-dir",
            )
        )
        assert (
            features.reconcile_env_for_features(env_path, [], models_enabled=True)
            is False
        )
        assert "OCF_SSH_AGENT_DIR=/custom/agent-dir" in env_path.read_text()

    def test_inserted_after_ssh_dir_key(self, tmp_path: Path):
        env_path = self._seed_without_key(tmp_path)
        features.reconcile_env_for_features(env_path, [], models_enabled=True)
        lines = env_path.read_text().splitlines()
        assert lines.index("OCF_SSH_DIR_PATH=") < lines.index(
            "OCF_SSH_AGENT_DIR=/home/alice/.ocframework/ssh-agent"
        )

    def test_update_features_prepares_agent_dir(self, tmp_path: Path, monkeypatch):
        """update_features creates the socket directory so the printed
        start command works immediately (and Docker never creates a
        root-owned one for the managed mount)."""
        monkeypatch.setattr(features, "is_interactive", lambda: False)
        monkeypatch.setattr(features, "prompt_port_mappings", lambda cur=None: [])
        monkeypatch.setattr(features, "host_gitconfig_path", lambda: "")
        monkeypatch.setattr(features, "host_ssh_dir_path", lambda _: "")
        monkeypatch.setattr(features, "ssh_dir_candidates", lambda: ([], []))
        agent_dir = tmp_path / "agentdir"
        monkeypatch.setattr(features, "host_ssh_agent_dir", lambda env=None: agent_dir)
        prepared: list = []
        monkeypatch.setattr(
            features,
            "prepare_ssh_agent_dir",
            lambda d: prepared.append(d) or True,
        )
        opencode_dir = tmp_path / ".opencode"
        opencode_dir.mkdir()
        (opencode_dir / "devcontainer.json").write_text(
            json.dumps({"features": {}}) + "\n"
        )
        (opencode_dir / "docker-compose.yaml").write_text(_render_compose("repo", []))
        (opencode_dir / ".env").write_text("OCF_AGENT_TOOL=opencode\n")

        features.update_features(opencode_dir, tmp_path.name, "opencode")

        assert prepared == [agent_dir]
        assert "OCF_SSH_AGENT_DIR=" in (opencode_dir / ".env").read_text()
        assert (
            SSH_AGENT_MOUNT_LINE in (opencode_dir / "docker-compose.yaml").read_text()
        )
