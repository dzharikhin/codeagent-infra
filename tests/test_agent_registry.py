"""Tests for the agent tool registry."""

import dataclasses

import pytest

from opencode_framework.agent.registry import (
    DEFAULT_TOOL,
    DSH_FREEHAND_TOOL_SPEC,
    OPENCODE_TOOL_SPEC,
    QWEN_TOOL_SPEC,
    SUPPORTED_TOOLS,
    InstallSpec,
    get_tool_spec,
)
from opencode_framework.exceptions import ValidationError


class TestToolRegistry:
    """Tests for registry lookup and module constants."""

    def test_supported_tools_contains_all_three(self):
        assert set(SUPPORTED_TOOLS) == {"opencode", "qwen", "dsh-freehand"}

    def test_default_tool_is_opencode(self):
        assert DEFAULT_TOOL == "opencode"

    def test_get_tool_spec_returns_opencode(self):
        assert get_tool_spec("opencode") is OPENCODE_TOOL_SPEC

    def test_get_tool_spec_returns_qwen(self):
        assert get_tool_spec("qwen") is QWEN_TOOL_SPEC

    def test_get_tool_spec_returns_dsh_freehand(self):
        assert get_tool_spec("dsh-freehand") is DSH_FREEHAND_TOOL_SPEC

    def test_get_tool_spec_unknown_raises(self):
        with pytest.raises(ValidationError) as exc_info:
            get_tool_spec("cursor")
        assert "cursor" in exc_info.value.message
        assert exc_info.value.context["supported"] == [
            "dsh-freehand",
            "opencode",
            "qwen",
        ]
        assert exc_info.value.remediation is not None

    def test_specs_are_frozen(self):
        with pytest.raises(dataclasses.FrozenInstanceError):
            OPENCODE_TOOL_SPEC.binary = "other"


class TestInstallSpecKind:
    """Tests for the explicit install-mode property."""

    def test_feature_only(self):
        spec = InstallSpec("some-feature:1", None, None, ())
        assert spec.kind == "feature"

    def test_dockerfile_only(self):
        spec = InstallSpec(None, None, "RUN echo hi", ())
        assert spec.kind == "dockerfile"

    def test_both(self):
        spec = InstallSpec("some-feature:1", None, "RUN echo hi", ())
        assert spec.kind == "both"

    def test_none(self):
        spec = InstallSpec(None, None, None, ())
        assert spec.kind == "none"

    def test_opencode_installs_via_feature(self):
        assert OPENCODE_TOOL_SPEC.install.kind == "feature"

    def test_qwen_installs_via_dockerfile(self):
        assert QWEN_TOOL_SPEC.install.kind == "dockerfile"


class TestOpencodeSpec:
    """Tests for opencode-specific spec values."""

    def test_binary_and_service_name(self):
        assert OPENCODE_TOOL_SPEC.name == "opencode"
        assert OPENCODE_TOOL_SPEC.binary == "opencode"

    def test_serve_spec(self):
        serve = OPENCODE_TOOL_SPEC.serve
        assert serve.port == 4096
        assert serve.token_env == "OPENCODE_SERVER_PASSWORD"
        assert serve.token_required is False
        assert str(serve.port) in serve.serve_args

    def test_install_uses_devcontainer_feature(self):
        install = OPENCODE_TOOL_SPEC.install
        assert (
            install.devcontainer_feature
            == "ghcr.io/dzharikhin/devcontainer-features/opencode:1"
        )
        assert install.feature_version_env == "OCF_AGENT_VERSION"
        assert install.dockerfile_snippet is None
        assert install.build_args == ()

    def test_install_lists_legacy_feature_keys(self):
        install = OPENCODE_TOOL_SPEC.install
        assert install.legacy_devcontainer_features == (
            "ghcr.io/jsburckhardt/devcontainer-features/opencode:1.1.1",
        )

    def test_bare_launch_uses_standalone(self):
        assert OPENCODE_TOOL_SPEC.tui_args == ("--standalone",)

    def test_opencode_does_not_mirror_host_auth(self):
        assert OPENCODE_TOOL_SPEC.mirror_host_auth is False

    def test_qwen_and_dsh_freehand_mirror_host_auth_by_default(self):
        assert QWEN_TOOL_SPEC.mirror_host_auth is True
        assert DSH_FREEHAND_TOOL_SPEC.mirror_host_auth is True

    def test_opencode_json_env_vars(self):
        assert OPENCODE_TOOL_SPEC.json_env_vars == ("OPENCODE_CLI_CONFIG_CONTENT",)

    def test_default_tui_args_and_legacy_env_lines(self):
        for spec in (QWEN_TOOL_SPEC, DSH_FREEHAND_TOOL_SPEC):
            assert spec.tui_args == ()
            assert spec.legacy_env_lines == ()

    def test_global_layer_shape(self):
        assert OPENCODE_TOOL_SPEC.global_config_base == "config_root"
        assert OPENCODE_TOOL_SPEC.global_config_is_dir is True
        assert OPENCODE_TOOL_SPEC.global_config_relpath == ("opencode",)
        assert OPENCODE_TOOL_SPEC.auth_relpath == ("opencode", "auth.json")

    def test_stub_relpath(self):
        assert OPENCODE_TOOL_SPEC.stub_relpath == (
            "opencode",
            "stubs",
            "stub-auth.json",
        )

    def test_context_files(self):
        assert OPENCODE_TOOL_SPEC.context_files == ("AGENTS.md",)


class TestQwenSpec:
    """Tests for qwen-specific spec values."""

    def test_binary_and_service_name(self):
        assert QWEN_TOOL_SPEC.name == "qwen"
        assert QWEN_TOOL_SPEC.binary == "qwen"

    def test_serve_spec(self):
        serve = QWEN_TOOL_SPEC.serve
        assert serve.port == 4170
        assert serve.token_env == "QWEN_SERVER_TOKEN"
        assert serve.token_required is True
        assert str(serve.port) in serve.serve_args

    def test_install_uses_dockerfile(self):
        install = QWEN_TOOL_SPEC.install
        assert install.devcontainer_feature is None
        assert install.feature_version_env is None
        assert install.build_args == ("OCF_AGENT_VERSION",)

    def test_dockerfile_snippet_installs_qwen(self):
        snippet = QWEN_TOOL_SPEC.install.dockerfile_snippet
        assert snippet is not None
        assert "deb.nodesource.com/node_22.x" in snippet
        assert "npm install -g @qwen-code/qwen-code@${OCF_AGENT_VERSION}" in snippet

    def test_global_layer_shape(self):
        assert QWEN_TOOL_SPEC.global_config_base == "home"
        assert QWEN_TOOL_SPEC.global_config_is_dir is False
        assert QWEN_TOOL_SPEC.global_config_relpath == (".qwen", "settings.json")
        assert QWEN_TOOL_SPEC.auth_relpath is None

    def test_stub_relpath(self):
        assert QWEN_TOOL_SPEC.stub_relpath == (
            "qwen",
            "stubs",
            "stub-qwen-settings.json",
        )

    def test_context_files(self):
        assert QWEN_TOOL_SPEC.context_files == ("QWEN.md", "AGENTS.md")


class TestAuthBaseDefault:
    """Tests for the auth_base field and its default."""

    def test_opencode_auth_base_defaults_to_data_home(self):
        assert OPENCODE_TOOL_SPEC.auth_base == "data_home"

    def test_qwen_auth_base_defaults_to_data_home(self):
        assert QWEN_TOOL_SPEC.auth_base == "data_home"

    def test_dsh_freehand_auth_base_is_home(self):
        assert DSH_FREEHAND_TOOL_SPEC.auth_base == "home"


class TestDshFreehandSpec:
    """Tests for dsh-freehand spec values."""

    def test_binary_and_service_name(self):
        assert DSH_FREEHAND_TOOL_SPEC.name == "dsh-freehand"
        assert DSH_FREEHAND_TOOL_SPEC.binary == "dsh"
        assert DSH_FREEHAND_TOOL_SPEC.config_dirname == ".dsh"

    def test_serve_spec(self):
        serve = DSH_FREEHAND_TOOL_SPEC.serve
        assert serve.port == 3080
        assert serve.token_env == ""
        assert serve.token_required is False
        assert serve.serve_args[0] == "web"
        assert str(serve.port) in serve.serve_args
        assert "--no-open" in serve.serve_args

    def test_serve_args_patch_precedes_web_flags(self):
        # The launcher stops collecting its own flags at the first
        # unrecognized token, so --patch must come before --no-open.
        serve_args = DSH_FREEHAND_TOOL_SPEC.serve.serve_args
        assert serve_args.index("--patch") < serve_args.index("--no-open")

    def test_serve_args_patch_targets_dsh_overlay(self):
        serve_args = DSH_FREEHAND_TOOL_SPEC.serve.serve_args
        patch = serve_args[serve_args.index("--patch") + 1]
        assert patch == ("/opt/ocframework/config/dsh/web-bind-all.patch.yml")

    def test_install_uses_dockerfile(self):
        install = DSH_FREEHAND_TOOL_SPEC.install
        assert install.kind == "dockerfile"
        assert install.devcontainer_feature is None
        assert install.feature_version_env is None
        assert install.build_args == ("OCF_AGENT_VERSION",)

    def test_dockerfile_snippet_installs_dsh(self):
        snippet = DSH_FREEHAND_TOOL_SPEC.install.dockerfile_snippet
        assert snippet is not None
        # dsh 0.3 engines require Node 24+; pnpm serves project-layer
        # plugin installs and ripgrep backs the shell-only FreeHand set.
        assert "deb.nodesource.com/node_24.x" in snippet
        assert "npm install -g @deepseek-ai/dsh@${OCF_AGENT_VERSION} pnpm@10" in snippet
        assert "ripgrep" in snippet

    def test_dockerfile_snippet_aliases_dsh_zod(self):
        """dsh-freehand's meter plugin resolves zod from the dsh
        installation's node_modules root; the alias keeps the
        resolution landing on dsh's own (nested) zod."""
        snippet = DSH_FREEHAND_TOOL_SPEC.install.dockerfile_snippet
        assert (
            "ln -s @deepseek-ai/dsh/node_modules/zod /usr/lib/node_modules/zod"
            in snippet
        )

    def test_compose_env_pins_dsh_home_without_volume(self):
        """DSH_HOME stays pinned to the system-layer bind location
        (the router reads the user's home patch from $DSH_HOME of the
        root process). The retired in-tree flavor's dsh-home named
        volume is what is gone: children get their own DSH_HOME under
        .dsh/state from the router."""
        assert (
            "DSH_HOME=/home/${REMOTE_USER}/.dsh"
            in DSH_FREEHAND_TOOL_SPEC.compose_env_fragment
        )
        assert DSH_FREEHAND_TOOL_SPEC.legacy_env_lines == ()

    def test_content_source_is_external(self):
        """dsh-freehand materializes its project layer from the tool
        repository, not the framework's project-template dir."""
        content = DSH_FREEHAND_TOOL_SPEC.content_source
        assert content is not None
        assert content.git_spec == "git@github.com:dzharikhin/dsh-freehand.git"
        # The declared path list is explicit: the tool repo's README
        # and runtime state stay out of the project layer.
        assert "cordis.patch.yml" in content.paths
        assert "root.patch.yml" in content.paths
        assert "plugins" in content.paths
        assert "promoted.txt" in content.paths
        assert "README.md" not in content.paths
        # The session router's state dir and pnpm's lockfile are the
        # worktree .gitignore extras.
        assert "state/" in content.gitignore_extra
        assert "pnpm-lock.yaml" in content.gitignore_extra

    def test_builtin_profiles_have_no_content_source(self):
        assert OPENCODE_TOOL_SPEC.content_source is None
        assert QWEN_TOOL_SPEC.content_source is None

    def test_mounts_no_nuts(self):
        """The flavor ships self-contained content: no nuts mounts, no
        worktree symlink."""
        assert DSH_FREEHAND_TOOL_SPEC.mounts_nuts is False
        assert "framework-nuts-and-bolts" not in (
            DSH_FREEHAND_TOOL_SPEC.compose_mount_fragment
        )

    def test_global_layer_shape(self):
        assert DSH_FREEHAND_TOOL_SPEC.global_config_base == "home"
        assert DSH_FREEHAND_TOOL_SPEC.global_config_is_dir is False
        # dsh 0.3 composes the home patch (provider route + default
        # model) for every profile — the system layer slot.
        assert DSH_FREEHAND_TOOL_SPEC.global_config_relpath == (
            ".dsh",
            "cordis.patch.yml",
        )
        assert DSH_FREEHAND_TOOL_SPEC.auth_relpath == (".dsh", ".credentials.yaml")

    def test_stub_relpaths(self):
        assert DSH_FREEHAND_TOOL_SPEC.stub_relpath == (
            "dsh",
            "stubs",
            "stub-cordis.patch.yml",
        )
        assert DSH_FREEHAND_TOOL_SPEC.auth_stub_relpath == (
            "dsh",
            "stubs",
            "stub-credentials.yaml",
        )

    def test_acp_mode_runs_root_router(self):
        """ACP is the primary dsh-freehand surface: the root process
        speaks ACP through the acp-sandbox router mounted by the
        project-layer root.patch.yml (the stock acp profile's bridge
        row is disabled by the patch itself)."""
        assert DSH_FREEHAND_TOOL_SPEC.acp.supported is True
        assert DSH_FREEHAND_TOOL_SPEC.acp.args == (
            "acp",
            "--patch",
            ".dsh/root.patch.yml",
        )

    def test_acp_patch_args_are_cwd_relative(self):
        """The --patch path must stay cwd-relative (the container
        working_dir is the project root): no host-specific absolutes."""
        args = DSH_FREEHAND_TOOL_SPEC.acp.args
        patch = args[args.index("--patch") + 1]
        assert patch.startswith(".dsh/")
        assert "${" not in patch

    def test_context_files(self):
        assert DSH_FREEHAND_TOOL_SPEC.context_files == ("AGENTS.md", "CLAUDE.md")


class TestComposeEnvFragment:
    """Tests for the {{AGENT_ENV}} fragment content."""

    def test_opencode_fragment_sets_config_var(self):
        fragment = OPENCODE_TOOL_SPEC.compose_env_fragment
        assert fragment == (
            "      - OPENCODE_CONFIG="
            "${OCF_LOCAL_REPO_ROOT:-${PWD}}/.opencode/config.json"
        )

    def test_opencode_fragment_has_no_step_limits(self):
        """The v1-era per-agent step limits are gone: no env plumbing for
        them remains (v2 default: no step limit)."""
        fragment = OPENCODE_TOOL_SPEC.compose_env_fragment
        assert "MAX_BEFORE_RESPONSE_STEPS" not in fragment

    def test_opencode_fragment_has_no_tui_config(self):
        assert "OPENCODE_TUI_CONFIG=" not in OPENCODE_TOOL_SPEC.compose_env_fragment

    def test_opencode_legacy_env_lines_are_tui_and_framework_config(self):
        legacy_tui, legacy_config = OPENCODE_TOOL_SPEC.legacy_env_lines
        assert legacy_tui == (
            "      - OPENCODE_TUI_CONFIG="
            "${OCF_REMOTE_FRAMEWORK_CONFIG_PATH}/opencode/tui.json"
        )
        assert legacy_config == (
            "      - OPENCODE_CONFIG="
            "${OCF_REMOTE_FRAMEWORK_CONFIG_PATH}/opencode/config.json"
        )

    def test_qwen_fragment_sets_system_defaults_path(self):
        fragment = QWEN_TOOL_SPEC.compose_env_fragment
        assert (
            "QWEN_CODE_SYSTEM_DEFAULTS_PATH=/opt/ocframework/global/"
            "qwen-settings.json" in fragment
        )

    def test_fragment_lines_use_compose_indent(self):
        for fragment in (
            OPENCODE_TOOL_SPEC.compose_env_fragment,
            QWEN_TOOL_SPEC.compose_env_fragment,
            DSH_FREEHAND_TOOL_SPEC.compose_env_fragment,
        ):
            for line in fragment.splitlines():
                assert line.startswith("      - ")


class TestComposeMountFragment:
    """Tests for the {{AGENT_MOUNTS}} fragment content."""

    def test_opencode_mounts_auth_and_global_dir(self):
        fragment = OPENCODE_TOOL_SPEC.compose_mount_fragment
        assert "${OCF_GLOBAL_AUTH_PATH:-/dev/null}" in fragment
        assert "/opencode/auth.json:ro" in fragment
        assert "${OCF_GLOBAL_CONFIG_PATH:-/dev/null}" in fragment
        assert "/opencode:ro" in fragment

    def test_qwen_mounts_global_settings_only(self):
        """The framework settings file mount is gone: the project layer
        (worktree settings.json) replaces the container-global file."""
        fragment = QWEN_TOOL_SPEC.compose_mount_fragment
        assert "/opt/ocframework/global/qwen-settings.json:ro" in fragment
        assert "framework-config/qwen/qwen-settings.json" not in fragment
        assert "/home/${REMOTE_USER}/.qwen/settings.json:ro" not in fragment

    def test_qwen_legacy_mount_line_is_stripped_on_reconcile(self):
        """The removed framework settings mount is the exact line the
        reconciler strips from pre-template harnesses."""
        (legacy_mount,) = QWEN_TOOL_SPEC.legacy_mount_lines
        assert "framework-config/qwen/qwen-settings.json" in legacy_mount
        assert legacy_mount.endswith(":ro")

    def test_dsh_freehand_mounts_home_patch_and_credentials_read_only(self):
        fragment = DSH_FREEHAND_TOOL_SPEC.compose_mount_fragment
        assert (
            "${OCF_GLOBAL_CONFIG_PATH:-/dev/null}:"
            "/home/${REMOTE_USER}/.dsh/cordis.patch.yml:ro" in fragment
        )
        assert (
            "${OCF_GLOBAL_AUTH_PATH:-/dev/null}:"
            "/home/${REMOTE_USER}/.dsh/.credentials.yaml:ro" in fragment
        )

    def test_builtin_tools_mount_nuts_subdirs(self):
        for spec in (OPENCODE_TOOL_SPEC, QWEN_TOOL_SPEC):
            fragment = spec.compose_mount_fragment
            source = "${OCF_LOCAL_FRAMEWORK_PATH}/framework-nuts-and-bolts"
            target = (
                f"${{OCF_LOCAL_REPO_ROOT:-${{PWD}}}}/{spec.config_dirname}"
                "/framework-nuts-and-bolts"
            )
            assert f"{source}/common:{target}/common:ro" in fragment
            assert (
                f"{source}/{spec.framework_config_subdir}:{target}/{spec.framework_config_subdir}:ro"
                in fragment
            )


class TestEnvTemplateFragment:
    """Tests for the .env tool fragment content."""

    def test_opencode_fragment_declares_tool_and_paths(self):
        fragment = OPENCODE_TOOL_SPEC.env_template_fragment
        assert "OCF_AGENT_TOOL=opencode" in fragment
        assert "OCF_GLOBAL_CONFIG_PATH={{OCF_GLOBAL_CONFIG_PATH}}" in fragment
        assert "OCF_GLOBAL_AUTH_PATH={{OCF_GLOBAL_AUTH_PATH}}" in fragment

    def test_opencode_fragment_has_commented_cli_config_example(self):
        fragment = OPENCODE_TOOL_SPEC.env_template_fragment
        assert '# OPENCODE_CLI_CONFIG_CONTENT={"mouse":false}' in fragment
        assert "https://opencode.ai/v2/cli.json" in fragment
        # The example must stay commented out: v2 defaults apply unless
        # the user opts in.
        assert "\nOPENCODE_CLI_CONFIG_CONTENT=" not in fragment

    def test_qwen_fragment_declares_tool_and_path_without_auth(self):
        fragment = QWEN_TOOL_SPEC.env_template_fragment
        assert "OCF_AGENT_TOOL=qwen" in fragment
        assert "OCF_GLOBAL_CONFIG_PATH={{OCF_GLOBAL_CONFIG_PATH}}" in fragment
        assert "OCF_GLOBAL_AUTH_PATH" not in fragment

    def test_dsh_freehand_fragment_declares_tool_and_paths(self):
        fragment = DSH_FREEHAND_TOOL_SPEC.env_template_fragment
        assert "OCF_AGENT_TOOL=dsh-freehand" in fragment
        assert "OCF_GLOBAL_CONFIG_PATH={{OCF_GLOBAL_CONFIG_PATH}}" in fragment
        assert "OCF_GLOBAL_AUTH_PATH={{OCF_GLOBAL_AUTH_PATH}}" in fragment


class TestGlobalEnvRelpath:
    """Tests for the per-tool global .env relpath."""

    def test_opencode_global_env_relpath(self):
        assert OPENCODE_TOOL_SPEC.global_env_relpath == ("opencode", ".env")

    def test_qwen_global_env_relpath(self):
        assert QWEN_TOOL_SPEC.global_env_relpath == (".qwen", ".env")

    def test_dsh_freehand_global_env_relpath(self):
        assert DSH_FREEHAND_TOOL_SPEC.global_env_relpath == (".dsh", ".env")


class TestAcpSpec:
    """Tests for the ACP spec field and per-tool values."""

    def test_opencode_acp_args(self):
        assert OPENCODE_TOOL_SPEC.acp.args == ("acp",)
        assert OPENCODE_TOOL_SPEC.acp.supported is True

    def test_qwen_acp_args(self):
        assert QWEN_TOOL_SPEC.acp.args == ("--acp",)
        assert QWEN_TOOL_SPEC.acp.supported is True

    def test_dsh_freehand_acp_mode_supported(self):
        """dsh 0.3 speaks ACP: the root router replaces the stock bridge."""
        assert DSH_FREEHAND_TOOL_SPEC.acp.supported is True
        assert DSH_FREEHAND_TOOL_SPEC.acp.unsupported_remediation == ""

    def test_acp_spec_is_frozen(self):
        with pytest.raises(dataclasses.FrozenInstanceError):
            OPENCODE_TOOL_SPEC.acp.args = ()


class TestManagedVolumeKeys:
    """Tests for the compose volume key + session-suffix name attribute."""

    def test_key_pair_shape(self):
        from opencode_framework.agent.registry import managed_volume_keys

        assert managed_volume_keys("docker", "myrepo", "opencode") == [
            "  docker-myrepo-opencode:",
            "    name: docker-myrepo-opencode${OCF_SESSION_SUFFIX:-}",
        ]

    def test_all_prefixes(self):
        from opencode_framework.agent.registry import managed_volume_keys

        for prefix in ("venv", "m2", "gradle", "docker"):
            key, name = managed_volume_keys(prefix, "r", "qwen")
            assert key == f"  {prefix}-r-qwen:"
            assert name.startswith(f"    name: {prefix}-r-qwen")
            assert name.endswith("${OCF_SESSION_SUFFIX:-}")
