"""Agent tool registry: one ToolSpec per supported agent CLI.

Holds every piece of tool-specific knowledge (opencode, qwen, dsh) as
frozen data: binary/service name, serve command, install mechanism, and
the compose/env fragments that fill the agent slots in the sandbox
templates (``{{AGENT_ENV}}``, ``{{AGENT_MOUNTS}}``, ``{{AGENT_FEATURE}}``,
``{{AGENT_INSTALL}}``). Sandbox code consumes these specs but never
defines tool knowledge itself.
"""

from dataclasses import dataclass
from typing import Dict, List, Literal, Optional, Tuple

from opencode_framework.exceptions import ValidationError

_INDENT = " " * 6


def _mount(source_target: str) -> str:
    """Build one read-only compose volume-mount line (6-space indent)."""
    return f"{_INDENT}- {source_target}:ro"


def _env_line(key: str, value: str) -> str:
    """Build one compose environment-entry line (6-space indent)."""
    return f"{_INDENT}- {key}={value}"


def _nuts_mount(subdir: str, config_dirname: str) -> str:
    """Build the nuts-and-bolts per-tool subdir mount line."""
    source = f"${{OCF_LOCAL_FRAMEWORK_PATH}}/framework-nuts-and-bolts/{subdir}"
    target = (
        f"${{OCF_LOCAL_REPO_ROOT:-${{PWD}}}}"
        f"/{config_dirname}/framework-nuts-and-bolts/{subdir}"
    )
    return _mount(f"{source}:{target}")


@dataclass(frozen=True)
class ServeSpec:
    """How the agent runs in server mode.

    Attributes:
        port: container port the server listens on.
        token_env: environment variable carrying the auth token. An
            empty string means the tool manages its own auth surface
            (dsh prints a per-boot URL token), so the framework
            generates no token for it.
        token_required: whether the tool refuses non-loopback binds
            without a token.
        serve_args: full argument vector after the binary name.
    """

    port: int
    token_env: str
    token_required: bool
    serve_args: Tuple[str, ...]


@dataclass(frozen=True)
class AcpSpec:
    """How the agent runs in ACP (Agent Client Protocol) mode.

    ACP agents speak newline-delimited JSON-RPC over stdio, letting
    ACP-compatible editors (Zed, JetBrains, Neovim, ...) drive the
    sandboxed agent.

    Attributes:
        args: argument vector appended after the binary in ACP mode. An
            empty tuple means the tool has no ACP mode.
        unsupported_remediation: console remediation shown for
            ``launch --acp`` on a tool without ACP support. Empty for
            supported tools.
    """

    args: Tuple[str, ...]
    unsupported_remediation: str

    @property
    def supported(self) -> bool:
        """Whether ``launch --acp`` is available for this tool."""
        return bool(self.args)


@dataclass(frozen=True)
class InstallSpec:
    """How the agent binary gets into the sandbox image.

    Exactly one of devcontainer_feature / dockerfile_snippet is set for
    the tools known today; both None means the binary is expected in the
    base image already.

    Attributes:
        devcontainer_feature: devcontainer feature reference of the
            current install mechanism (""-less form
            ``ghcr.io/<owner>/<repo>/<feature>:<major>``).
        feature_version_env: env var interpolated into the feature's
            version pin (``${localEnv:<var>:latest}``).
        dockerfile_snippet: Dockerfile lines installing the binary (for
            tools without a devcontainer feature).
        build_args: Dockerfile build args feeding the snippet.
        legacy_devcontainer_features: feature keys rendered by older
            framework versions. ``reconcile_agent_install`` swaps them
            for ``devcontainer_feature`` so migrations propagate via
            ``reconfigure`` alone (the optional-feature reconcilers
            never touch the agent install entry).
    """

    devcontainer_feature: Optional[str]
    feature_version_env: Optional[str]
    dockerfile_snippet: Optional[str]
    build_args: Tuple[str, ...]
    legacy_devcontainer_features: Tuple[str, ...] = ()

    @property
    def kind(self) -> Literal["feature", "dockerfile", "both", "none"]:
        """Explicit install mode for consumers to branch on."""
        has_feature = self.devcontainer_feature is not None
        has_snippet = self.dockerfile_snippet is not None
        if has_feature and has_snippet:
            return "both"
        if has_feature:
            return "feature"
        if has_snippet:
            return "dockerfile"
        return "none"


@dataclass(frozen=True)
class ToolSpec:
    """Everything the framework needs to know about one agent tool."""

    name: str
    binary: str
    config_dirname: str
    serve: ServeSpec
    install: InstallSpec
    compose_env_fragment: str
    compose_mount_fragment: str
    env_template_fragment: str
    framework_config_subdir: str
    global_config_base: Literal["config_root", "home"]
    global_config_is_dir: bool
    global_config_relpath: Tuple[str, ...]
    global_env_relpath: Tuple[str, ...]
    auth_relpath: Optional[Tuple[str, ...]]
    stub_relpath: Tuple[str, ...]
    context_files: Tuple[str, ...]
    auth_base: Literal["data_home", "home"] = "data_home"
    acp: AcpSpec = AcpSpec(args=(), unsupported_remediation="")
    # Args appended after the binary for a bare interactive launch (no
    # user args after `--`). Empty for tools whose plain invocation
    # needs no flags; opencode (v2) runs --standalone so an ephemeral
    # sandbox gets a private server that dies with the client instead
    # of attaching to a shared background service.
    tui_args: Tuple[str, ...] = ()
    # Exact managed compose environment lines rendered by older
    # framework versions (e.g. the removed OPENCODE_TUI_CONFIG entry).
    # The compose reconciler strips them and re-injects missing current
    # agent env lines, so migrations propagate via reconfigure alone.
    legacy_env_lines: Tuple[str, ...] = ()
    # Whether the tool's host auth file is mirrored into the sandbox.
    # False for opencode: v2 reads provider keys live from the
    # environment and copies a legacy auth.json once into its sandbox
    # credential store (persisting credentials there and outranking
    # env-provided keys), so the framework pins the empty stub instead.
    mirror_host_auth: bool = True
    # Tool-native env vars whose .env values must parse as JSON objects
    # (opencode drops the whole OPENCODE_CLI_CONFIG_CONTENT silently
    # when it does not decode); launch warns on invalid values.
    json_env_vars: Tuple[str, ...] = ()
    # Whether the model-stack env vars (OCF_MAIN_MODEL, OCF_BUILD_MODEL,
    # OCF_SMALL_MODEL) are wired into the tool's configuration: the
    # opencode framework config references them via {env:...}, qwen's
    # framework settings via ${...}. dsh has no such wiring, so the
    # 'models' feature prompt stays hidden for it (the .env keys are
    # still rendered and passed through, just unused).
    model_env_stack: bool = False


_OPENCODE_CONFIG_DIRNAME = ".opencode"
_QWEN_CONFIG_DIRNAME = ".qwen"
_DSH_CONFIG_DIRNAME = ".dsh"

_QWEN_DOCKERFILE_INSTALL = (
    "# qwen (Qwen Code) CLI: Node 22 (nodesource) + npm install\n"
    "RUN apt-get update \\\n"
    "    && apt-get install -y --no-install-recommends ca-certificates curl gnupg \\\n"
    "    && mkdir -p /etc/apt/keyrings \\\n"
    "    && curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key \\\n"
    "       | gpg --dearmor -o /etc/apt/keyrings/nodesource.gpg \\\n"
    '    && echo "deb [signed-by=/etc/apt/keyrings/nodesource.gpg]'
    ' https://deb.nodesource.com/node_22.x nodistro main" \\\n'
    "       > /etc/apt/sources.list.d/nodesource.list \\\n"
    "    && apt-get update \\\n"
    "    && apt-get install -y --no-install-recommends nodejs \\\n"
    "    && npm install -g @qwen-code/qwen-code@${OCF_AGENT_VERSION} \\\n"
    "    && apt-get purge -y gnupg \\\n"
    "    && apt-get autoremove -y \\\n"
    "    && rm -rf /var/lib/apt/lists/*"
)

_DSH_DOCKERFILE_INSTALL = (
    "# dsh (DeepSeek Harness) CLI: Node 22 (nodesource) + npm install\n"
    "RUN apt-get update \\\n"
    "    && apt-get install -y --no-install-recommends ca-certificates curl gnupg \\\n"
    "    && mkdir -p /etc/apt/keyrings \\\n"
    "    && curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key \\\n"
    "       | gpg --dearmor -o /etc/apt/keyrings/nodesource.gpg \\\n"
    '    && echo "deb [signed-by=/etc/apt/keyrings/nodesource.gpg]'
    ' https://deb.nodesource.com/node_22.x nodistro main" \\\n'
    "       > /etc/apt/sources.list.d/nodesource.list \\\n"
    "    && apt-get update \\\n"
    "    && apt-get install -y --no-install-recommends nodejs \\\n"
    "    && npm install -g @deepseek-ai/dsh@${OCF_AGENT_VERSION} \\\n"
    "    && apt-get purge -y gnupg \\\n"
    "    && apt-get autoremove -y \\\n"
    "    && rm -rf /var/lib/apt/lists/*"
)

_OPENCODE_AUTH_MOUNT = (
    "${OCF_GLOBAL_AUTH_PATH:-/dev/null}:"
    "${XDG_DATA_HOME:-/home/${REMOTE_USER}/.local/share}/opencode/auth.json"
)
_OPENCODE_GLOBAL_DIR_MOUNT = (
    "${OCF_GLOBAL_CONFIG_PATH:-/dev/null}:"
    "${XDG_CONFIG_HOME:-/home/${REMOTE_USER}/.config}/opencode"
)
# Managed compose environment line rendered by pre-v2 framework
# versions. v2 removed the OPENCODE_TUI_CONFIG input (terminal client
# settings come from ~/.config/opencode/cli.json merged with
# OPENCODE_CLI_CONFIG_CONTENT); the compose reconciler strips the line.
_OPENCODE_LEGACY_TUI_ENV_LINE = _env_line(
    "OPENCODE_TUI_CONFIG", "${OCF_REMOTE_FRAMEWORK_CONFIG_PATH}/opencode/tui.json"
)
_QWEN_GLOBAL_FILE_MOUNT = (
    "${OCF_GLOBAL_CONFIG_PATH:-/dev/null}:/opt/ocframework/global/qwen-settings.json"
)
_QWEN_FRAMEWORK_SETTINGS_MOUNT = (
    "${OCF_LOCAL_FRAMEWORK_PATH}/framework-config/qwen/qwen-settings.json:"
    "/home/${REMOTE_USER}/.qwen/settings.json"
)
_DSH_GLOBAL_SETTINGS_MOUNT = (
    "${OCF_GLOBAL_CONFIG_PATH:-/dev/null}:/home/${REMOTE_USER}/.dsh/settings.yaml"
)
_DSH_AUTH_MOUNT = (
    "${OCF_GLOBAL_AUTH_PATH:-/dev/null}:/home/${REMOTE_USER}/.dsh/.credentials.yaml"
)

OPENCODE_TOOL_SPEC = ToolSpec(
    name="opencode",
    binary="opencode",
    config_dirname=_OPENCODE_CONFIG_DIRNAME,
    serve=ServeSpec(
        port=4096,
        token_env="OPENCODE_SERVER_PASSWORD",
        token_required=False,
        serve_args=("serve", "--hostname", "0.0.0.0", "--port", "4096"),
    ),
    install=InstallSpec(
        devcontainer_feature="ghcr.io/dzharikhin/devcontainer-features/opencode:1",
        feature_version_env="OCF_AGENT_VERSION",
        dockerfile_snippet=None,
        build_args=(),
        legacy_devcontainer_features=(
            "ghcr.io/jsburckhardt/devcontainer-features/opencode:1.1.1",
        ),
    ),
    compose_env_fragment=_env_line(
        "OPENCODE_CONFIG",
        "${OCF_REMOTE_FRAMEWORK_CONFIG_PATH}/opencode/config.json",
    ),
    compose_mount_fragment="\n".join(
        [
            _mount(_OPENCODE_AUTH_MOUNT),
            _mount(_OPENCODE_GLOBAL_DIR_MOUNT),
            _nuts_mount("common", _OPENCODE_CONFIG_DIRNAME),
            _nuts_mount("opencode", _OPENCODE_CONFIG_DIRNAME),
        ]
    ),
    env_template_fragment=(
        "OCF_AGENT_TOOL=opencode\n"
        "OCF_GLOBAL_CONFIG_PATH={{OCF_GLOBAL_CONFIG_PATH}}\n"
        "OCF_GLOBAL_AUTH_PATH={{OCF_GLOBAL_AUTH_PATH}}\n"
        "# Terminal UI (TUI) settings for the opencode CLI as single-line\n"
        "# JSON, merged over ~/.config/opencode/cli.json (objects merge,\n"
        "# arrays and scalars replace). Keys and schema:\n"
        "# https://opencode.ai/v2/cli.json (theme, mouse, keybinds,\n"
        "# attention, ...). Keep the value on one line and avoid '$'\n"
        "# characters (.env interpolation applies). Uncomment to tweak\n"
        "# the TUI:\n"
        '# OPENCODE_CLI_CONFIG_CONTENT={"mouse":false}\n'
    ),
    framework_config_subdir="opencode",
    global_config_base="config_root",
    global_config_is_dir=True,
    global_config_relpath=("opencode",),
    global_env_relpath=("opencode", ".env"),
    auth_relpath=("opencode", "auth.json"),
    stub_relpath=("opencode", "stubs", "stub-auth.json"),
    context_files=("AGENTS.md",),
    acp=AcpSpec(args=("acp",), unsupported_remediation=""),
    tui_args=("--standalone",),
    legacy_env_lines=(_OPENCODE_LEGACY_TUI_ENV_LINE,),
    mirror_host_auth=False,
    json_env_vars=("OPENCODE_CLI_CONFIG_CONTENT",),
    model_env_stack=True,
)

QWEN_TOOL_SPEC = ToolSpec(
    name="qwen",
    binary="qwen",
    config_dirname=_QWEN_CONFIG_DIRNAME,
    serve=ServeSpec(
        port=4170,
        token_env="QWEN_SERVER_TOKEN",
        token_required=True,
        serve_args=("serve", "--hostname", "0.0.0.0", "--port", "4170"),
    ),
    install=InstallSpec(
        devcontainer_feature=None,
        feature_version_env=None,
        dockerfile_snippet=_QWEN_DOCKERFILE_INSTALL,
        build_args=("OCF_AGENT_VERSION",),
    ),
    compose_env_fragment=_env_line(
        "QWEN_CODE_SYSTEM_DEFAULTS_PATH",
        "/opt/ocframework/global/qwen-settings.json",
    ),
    compose_mount_fragment="\n".join(
        [
            _mount(_QWEN_GLOBAL_FILE_MOUNT),
            _mount(_QWEN_FRAMEWORK_SETTINGS_MOUNT),
            _nuts_mount("common", _QWEN_CONFIG_DIRNAME),
            _nuts_mount("qwen", _QWEN_CONFIG_DIRNAME),
        ]
    ),
    env_template_fragment=(
        "OCF_AGENT_TOOL=qwen\nOCF_GLOBAL_CONFIG_PATH={{OCF_GLOBAL_CONFIG_PATH}}"
    ),
    framework_config_subdir="qwen",
    global_config_base="home",
    global_config_is_dir=False,
    global_config_relpath=(".qwen", "settings.json"),
    global_env_relpath=(".qwen", ".env"),
    auth_relpath=None,
    stub_relpath=("qwen", "stubs", "stub-qwen-settings.json"),
    context_files=("QWEN.md", "AGENTS.md"),
    acp=AcpSpec(args=("--acp",), unsupported_remediation=""),
    model_env_stack=True,
)

DSH_TOOL_SPEC = ToolSpec(
    name="dsh",
    binary="dsh",
    config_dirname=_DSH_CONFIG_DIRNAME,
    # The dsh launcher stops collecting its own flags at the first
    # unrecognized token, so --patch must precede the web app's flags.
    serve=ServeSpec(
        port=3080,
        token_env="",
        token_required=False,
        serve_args=(
            "web",
            "--patch",
            "/opt/ocframework/config/dsh/web-bind-all.patch.yml",
            "--no-open",
            "--port",
            "3080",
        ),
    ),
    install=InstallSpec(
        devcontainer_feature=None,
        feature_version_env=None,
        dockerfile_snippet=_DSH_DOCKERFILE_INSTALL,
        build_args=("OCF_AGENT_VERSION",),
    ),
    compose_env_fragment=_env_line("DSH_HOME", "/home/${REMOTE_USER}/.dsh"),
    compose_mount_fragment="\n".join(
        [
            _mount(_DSH_GLOBAL_SETTINGS_MOUNT),
            _mount(_DSH_AUTH_MOUNT),
            _nuts_mount("common", _DSH_CONFIG_DIRNAME),
            _nuts_mount("dsh", _DSH_CONFIG_DIRNAME),
        ]
    ),
    env_template_fragment=(
        "OCF_AGENT_TOOL=dsh\n"
        "OCF_GLOBAL_CONFIG_PATH={{OCF_GLOBAL_CONFIG_PATH}}\n"
        "OCF_GLOBAL_AUTH_PATH={{OCF_GLOBAL_AUTH_PATH}}"
    ),
    framework_config_subdir="dsh",
    global_config_base="home",
    global_config_is_dir=False,
    global_config_relpath=(".dsh", "settings.yaml"),
    global_env_relpath=(".dsh", ".env"),
    auth_relpath=(".dsh", ".credentials.yaml"),
    stub_relpath=("dsh", "stubs", "stub-credentials.yaml"),
    context_files=("AGENTS.md", "CLAUDE.md"),
    auth_base="home",
    acp=AcpSpec(
        args=(),
        unsupported_remediation=(
            "Run the Web UI instead: ocframework launch --tool dsh --server "
            "(dsh has no ACP/stdio mode)."
        ),
    ),
)

SUPPORTED_TOOLS: Dict[str, ToolSpec] = {
    OPENCODE_TOOL_SPEC.name: OPENCODE_TOOL_SPEC,
    QWEN_TOOL_SPEC.name: QWEN_TOOL_SPEC,
    DSH_TOOL_SPEC.name: DSH_TOOL_SPEC,
}

DEFAULT_TOOL = "opencode"


def managed_volume_name(prefix: str, repo_name: str, tool: str) -> str:
    """Compose managed volume name, tool-suffixed.

    Each tool gets its own volumes so two agents can run concurrently
    on the same repo without sharing mutable state (e.g. the Docker
    engine data root must never be shared between concurrent daemons).
    """
    return f"{prefix}-{repo_name}-{tool}"


# Launch-time interpolation suffix appended to managed volume names.
# ACP launches set OCF_SESSION_SUFFIX=_<postfix> so every session owns
# its volumes (docker-in-docker boltdb locks are per-volume); plain
# launches leave it empty and keep the bare shared names.
VOLUME_SESSION_INTERPOLATION = "${OCF_SESSION_SUFFIX:-}"


def managed_volume_keys(prefix: str, repo_name: str, tool: str) -> List[str]:
    """Compose the top-level volume entry lines for a managed volume.

    Returns the YAML key line plus a ``name:`` attribute that appends
    ``${OCF_SESSION_SUFFIX:-}`` to the resolved volume name. Launch sets
    that variable per session (ACP: ``_<postfix>``), so volumes become
    unique per container name while plain launches keep the bare names.

    Args:
        prefix: Volume kind (e.g. "venv", "m2", "gradle", "docker").
        repo_name: Repository name.
        tool: Agent tool name.

    Returns:
        Two compose file lines: the key and the name attribute.
    """
    base = managed_volume_name(prefix, repo_name, tool)
    return [f"  {base}:", f"    name: {base}{VOLUME_SESSION_INTERPOLATION}"]


def get_tool_spec(name: str) -> ToolSpec:
    """Return the ToolSpec for a tool name.

    Args:
        name: tool identifier ("opencode" | "qwen" | "dsh").

    Returns:
        The frozen ToolSpec for the requested tool.

    Raises:
        ValidationError: if the name is not a supported tool.
    """
    try:
        return SUPPORTED_TOOLS[name]
    except KeyError:
        raise ValidationError(
            message=f"Unsupported agent tool: {name!r}",
            remediation=f"Choose one of: {', '.join(sorted(SUPPORTED_TOOLS))}.",
            context={"requested": name, "supported": sorted(SUPPORTED_TOOLS)},
        ) from None
