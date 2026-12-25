"""Template loading and rendering."""

import json
from importlib.resources import files
from typing import Dict, List, Optional, Tuple

from opencode_framework.agent.registry import (
    DEFAULT_TOOL,
    get_tool_spec,
    managed_volume_keys,
    managed_volume_name,
)
from opencode_framework.config import host_ssh_dir_path

# Host dotfile mirror mounts (6-space indent, read-only). The compose
# interpolations fall back to /dev/null when the corresponding
# OCF_* path variable is unset/empty in .env, so a missing host file is
# a harmless no-op mount. These lines are managed: the template emits
# them for fresh inits and the compose reconciler strips/re-injects the
# exact same strings, so they must stay identical.
NPMRC_MOUNT_LINE = "      - ${OCF_NPMRC_PATH:-/dev/null}:/home/${REMOTE_USER}/.npmrc:ro"
M2_SETTINGS_MOUNT_LINE = (
    "      - ${OCF_M2_SETTINGS_PATH:-/dev/null}:"
    "/home/${REMOTE_USER}/.m2/settings.xml:ro"
)
GITCONFIG_MOUNT_LINE = (
    "      - ${OCF_GITCONFIG_PATH:-/dev/null}:/home/${REMOTE_USER}/.gitconfig:ro"
)
# Legacy ssh-feature footprint (whole host ~/.ssh directory mirrored
# read-only, private keys included). No longer rendered; kept so the
# compose reconciler strips it from pre-change harnesses on reconfigure.
SSH_MOUNT_LINE = "      - ${OCF_SSH_DIR_PATH}:/home/${REMOTE_USER}/.ssh:ro"

# The ssh feature's current footprint: one read-only bind mount per
# allowlisted file under the host ~/.ssh directory (private key
# material is never offered; see config.ssh_dir_candidates). These
# lines are managed: the fresh render emits them and the compose
# reconciler strips the whole prefix family then re-injects the
# desired list, mirroring the managed ports block.
SSH_FILE_MOUNT_PREFIX = "      - ${OCF_SSH_DIR_PATH}/"


# Managed ssh-agent forwarding footprint (always on, not feature-gated):
# the fixed host socket directory (``OCF_SSH_AGENT_DIR`` in .env) is
# bind-mounted read-only at SSH_AGENT_DIR_TARGET and the container
# SSH_AUTH_SOCK is pinned to the socket inside it. The directory mount
# (shared inode) makes an agent started at any time — even while the
# sandbox runs — visible without a restart. Because the host path is
# fixed, both lines are static compose configuration: launch adds
# nothing to `docker compose run` for agent forwarding. Managed lines:
# the fresh render and the reconciler must stay identical.
SSH_AGENT_DIR_TARGET = "/run/host-services"
SSH_AGENT_SOCKET_NAME = "ssh-auth.sock"
SSH_AGENT_SOCK_TARGET = f"{SSH_AGENT_DIR_TARGET}/{SSH_AGENT_SOCKET_NAME}"
SSH_AGENT_MOUNT_LINE = f"      - ${{OCF_SSH_AGENT_DIR}}:{SSH_AGENT_DIR_TARGET}:ro"
SSH_AGENT_SOCK_ENV_LINE = f"      - SSH_AUTH_SOCK={SSH_AGENT_SOCK_TARGET}"


def ssh_file_mount_line(rel: str) -> str:
    """Build the managed compose mount line for one allowlisted ssh file.

    Args:
        rel: File path relative to the host ~/.ssh directory (validated
            at prompt time: relative, no ``..`` segments, no ``:``,
            existing regular file).

    Returns:
        Compose volumes list entry binding the host file read-only at
        the same relative path inside the container home.
    """
    return f"{SSH_FILE_MOUNT_PREFIX}{rel}:/home/${{REMOTE_USER}}/.ssh/{rel}:ro"


# Container path of the docker feature's data root in standard mode
# (rootful outer daemon): Rootless Docker runs as the vscode account,
# so the named volume mounts at the rootless data root. A constant
# that must NOT follow REMOTE_USER - standard mode is always vscode.
DOCKER_DATA_ROOT_TARGET = "/home/vscode/.local/share/docker"

# Container path of the docker feature's data root in caps mode
# (rootless outer daemon): the agent is root and dockerd runs confined
# by the outer rootlesskit userns, whose classic data root root writes
# freely.
DOCKER_CAPS_DATA_ROOT_TARGET = "/var/lib/docker"

# Container path of the docker feature's Docker-compatible API socket.
# The daemon (dockerd in caps mode, dockerd-rootless.sh in standard
# mode) is started by the baked ocf-dockerd-start script with
# -H unix:///tmp/ocf-docker.sock for the container's lifetime. The
# socket lives in /tmp rather than /run because the standard-mode agent
# (vscode) cannot bind under root-owned /run; the image instead bakes
# a /var/run/docker.sock -> /tmp/ocf-docker.sock symlink
# (DOCKER_DOCKERFILE_BLOCK), so default-path Docker clients work with
# zero configuration - and testcontainers-java, which prefers the
# local unix socket over DOCKER_HOST, lands on the sandbox engine
# deterministically.
DOCKER_API_SOCKET_PATH = "/tmp/ocf-docker.sock"

# Service log for the docker daemon, next to the socket.
DOCKER_API_SERVICE_LOG_PATH = "/tmp/ocf-docker.log"


def managed_entrypoint(binary: str, has_docker: bool) -> str:
    """Build the managed compose entrypoint for an agent binary.

    Without the docker feature the agent binary is the plain
    entrypoint. With it, a ``/bin/sh -c`` wrapper delegates to the
    baked ocf-dockerd-start script (see
    DevcontainerGenerator.DOCKER_DOCKERFILE_BLOCK) before exec-ing the
    agent. The script:

    - starts the Docker engine in the background (mode-aware:
      ``dockerd`` as the root agent in caps mode, ``dockerd-rootless``
      .sh`` as vscode in standard mode)
    - clears a stale socket left by a hard container stop (SIGKILL
      teardown cannot unlink it; the next bind would fail with
      EADDRINUSE) and fails soft: the agent still starts when the
      engine cannot come up (errors land in
      DOCKER_API_SERVICE_LOG_PATH, the script warns after a bounded
      readiness wait)
    - ``exec "${@:-BINARY}"`` forwards the compose command (launch
      passes ``<binary> [acp|serve args] [-- user args]``) and falls
      back to the bare binary when no command is present, matching
      the plain entrypoint's behavior

    The value is JSON-encoded (JSON flow sequences are valid YAML).
    Every runtime ``$`` is doubled to ``$$`` so compose variable
    interpolation leaves it alone; the container receives a single
    literal ``$``.

    Shared by the fresh render (render_compose_template) and the
    reconciler (ComposeGenerator.rebuild_features) so a fresh render
    is reconcile-clean.

    Args:
        binary: Agent entrypoint binary (e.g. "opencode")
        has_docker: Whether the docker feature is enabled

    Returns:
        Value for the compose ``entrypoint:`` line
    """
    if not has_docker:
        return json.dumps([binary])
    command = f'/usr/local/bin/ocf-dockerd-start && exec "$${{@:-{binary}}}"'
    return json.dumps(["/bin/sh", "-c", command, "--", binary])


# .env fragment rendered when the Gradle feature is enabled.
GRADLE_ENV_COMMENT = "# Gradle builds must not keep a daemon alive across restarts"
GRADLE_OPTS_LINE = 'GRADLE_OPTS="-Dorg.gradle.daemon=false"'

# Managed .env model-stack block ('models' feature, default off). The
# three keys are ALWAYS present in .env; the values carry the feature
# state — empty means off, like the OCF_*_PATH mirror keys. The keys
# must not be dropped even when off: qwen's framework settings.json
# references ${OCF_MAIN_MODEL}, and qwen leaves an UNSET reference as
# literal text (a broken model name) while an empty value resolves to
# "" and falls back to the tool's default model; opencode normalizes an
# empty {env:...} model away the same way. Managed like GRADLE_OPTS:
# the fresh render and the .env reconciler emit the same text (via
# model_stack_env_lines), reconcile fills only empty values when the
# feature is on, empties only default-valued lines when off (custom
# values survive), and re-inserts missing keys so the qwen reference
# can never dangle.
MODEL_STACK_COMMENT_LINES: Tuple[str, ...] = (
    "# Model stack ('models' feature, default off). Non-empty values pin the",
    "# models via env; empty values = feature off — the agent's own default",
    "# model (or your global config) applies. Keep the keys with empty values",
    "# instead of deleting them (qwen's framework settings reference them);",
    "# a per-session pin works via `launch -e OCF_MAIN_MODEL=...`.",
)
MODEL_STACK_DEFAULTS: Dict[str, str] = {
    "OCF_MAIN_MODEL": "anthropic/claude-opus-4-8",
    "OCF_BUILD_MODEL": "anthropic/claude-sonnet-4-6",
    "OCF_SMALL_MODEL": "anthropic/claude-haiku-4-6",
}


def model_stack_env_lines(models_enabled: bool) -> List[str]:
    """Render the managed .env model-stack lines ('models' feature).

    The keys are always present; the values carry the feature state
    (managed defaults when on, empty — feature off — otherwise). The
    fresh env render and the .env reconciler's whole-block heal both
    emit this exact text.

    Args:
        models_enabled: Whether the 'models' feature is on.

    Returns:
        The comment plus the three ``KEY=value`` lines.
    """
    lines = list(MODEL_STACK_COMMENT_LINES)
    for key, default in MODEL_STACK_DEFAULTS.items():
        lines.append(f"{key}={default if models_enabled else ''}")
    return lines


# Legacy .env fragment of the docker feature, kept only as a migration
# marker: the pinned DOCKER_HOST used to live in .env, which leaked into
# the build phase through build_docker_env (docker CLI precedence makes
# DOCKER_HOST override DOCKER_CONTEXT, so devcontainer builds always hit
# the host socket at the pinned path). The pinned default now lives in
# the compose environment block (DOCKER_HOST_ENV_LINE below); the .env
# reconciler strips these exact legacy lines on sight.
DOCKER_ENV_COMMENT = "# Docker API endpoint for docker-py / testcontainers"
DOCKER_HOST_LINE = "DOCKER_HOST=unix:///var/run/docker.sock"

# Managed compose environment entry (6-space indent) rendered when the
# docker feature is enabled. Points Docker-API clients (docker-py,
# testcontainers) at the sandbox daemon via the canonical
# /var/run/docker.sock symlink (the daemon binds /tmp/ocf-docker.sock;
# the image bakes the symlink). Explicit and deterministic: with a real
# dockerd the value is simply correct for every client. The interpolated
# form keeps GRADLE_OPTS-style overrides: a custom DOCKER_HOST set in the
# config .env (auto-loaded by compose next to the compose file) or via
# launch -e/--env beats the pinned default, while the entry itself never
# touches the host-side subprocess env. Managed like the mount lines:
# fresh render and compose reconciler emit the exact same string.
DOCKER_HOST_ENV_LINE = "      - DOCKER_HOST=${DOCKER_HOST:-unix:///var/run/docker.sock}"

# Managed compose environment entry (6-space indent) rendered when the
# docker feature is enabled. Pins testcontainers' Ryuk reaper to run
# UNPRIVILEGED. Two reasons this must be pinned inside the sandbox:
# (1) privileged inner containers cannot mount a fresh sysfs from
# inside a user namespace (kernel rule; probed with both runc and crun:
# "error mounting sysfs to rootfs at /sys: operation not permitted"),
# and the same applies in standard mode, where the inner rootless
# daemon adds another userns; (2) testcontainers-java defaults Ryuk to
# privileged — an upstream SELinux workaround (Java default since
# mid-2023; Go and .NET share the variable name, Python's Ryuk is
# unprivileged by default and Node uses a different variable name).
# Environment variables are testcontainers' top-priority configuration
# source (env > ~/.testcontainers.properties > classpath), so the entry
# wins regardless of any pre-existing user dotfile — no file mutation
# needed. Interpolated like DOCKER_HOST_ENV_LINE: a custom value set in
# the config .env or via launch -e/--env beats the pinned default.
# Managed like the mount lines: fresh render and compose reconciler
# emit the exact same string.
TESTCONTAINERS_RYUK_ENV_LINE = (
    "      - TESTCONTAINERS_RYUK_CONTAINER_PRIVILEGED="
    "${TESTCONTAINERS_RYUK_CONTAINER_PRIVILEGED:-false}"
)

# Managed security block for the compose service (4-space indent). The
# Docker variant lifts Docker's default seccomp profile (runc inside a
# non-privileged container needs syscalls denied by the default
# profile, notably pivot_root for nested containers) and passes
# /dev/fuse for the fuse-overlayfs storage-driver fallback of rootless
# Docker. Standard mode (Rootless Docker as the vscode agent) requires
# no cap_add. These lines are managed: the template emits them for
# fresh inits and the compose reconciler strips/re-injects the exact
# same strings, so they must stay identical.
DOCKER_SECURITY_LINES = [
    "    security_opt:",
    "      - apparmor=unconfined",
    "      - seccomp=unconfined",
    "    devices:",
    "      - /dev/fuse:/dev/fuse",
]
# Caps-mode variant (rootless outer daemon): same base block plus the
# three capabilities the root agent's dockerd needs inside the sandbox —
# CAP_SYS_ADMIN so runc can mount /proc and the fresh cgroup2 at userns
# depth 1, CAP_NET_ADMIN for bridge networking (iptables DNAT for
# published ports), CAP_SYS_PTRACE so libnetwork can pin the network
# namespace of NON-ROOT-USER containers: access to /proc/<pid>/ns/net
# is governed by a ptrace access check (proc(5)) — allowed on uid match
# or with CAP_SYS_PTRACE — and moby pre-creates such netns with a
# short-lived helper process, bind-mounting its ns/net into
# <exec-root>/netns/; without the cap every `--user <uid>` container
# fails with "bind-mount /proc/<pid>/ns/net -> ...: permission denied"
# (probed: root-user containers unaffected; images running as non-root
# are the norm for databases). A native rootless dockerd has the full
# cap set in its own userns, so this gap only exists in caps mode.
# All three stay scoped by the rootlesskit userns (never host root);
# a real privileged container is NOT needed — the engine runs as the
# container root confined by the outer userns. Managed exactly like
# DOCKER_SECURITY_LINES.
DOCKER_CAPS_SECURITY_LINES = [
    "    security_opt:",
    "      - apparmor=unconfined",
    "      - seccomp=unconfined",
    "    devices:",
    "      - /dev/fuse:/dev/fuse",
    "    cap_add:",
    "      - SYS_ADMIN",
    "      - NET_ADMIN",
    "      - SYS_PTRACE",
]
BASE_SECURITY_LINES = [
    "    security_opt:",
    "      - apparmor=unconfined",
    "    cap_add:",
    "      - NET_ADMIN",
]

# Per-tool README sections. Each *_SECTION value is a self-contained
# Markdown block ending in a newline; it may embed {{LAUNCH_COMMAND}},
# which resolves on the shared replacement pass afterwards.
_README_SECTIONS: Dict[str, Dict[str, str]] = {
    "opencode": {
        "models": (
            "### Available Models\n"
            "\n"
            "To see available models (including any autodiscovered by the\n"
            "`opencode-models-discovery` plugin), run inside the container:\n"
            "\n"
            "```sh\n"
            "opencode models\n"
            "```\n"
            "\n"
            "### Model selection\n"
            "\n"
            "The `models` feature (wizard prompt, default off) pins the model\n"
            "stack via `.env` (`OCF_MAIN_MODEL`, `OCF_BUILD_MODEL`,\n"
            "`OCF_SMALL_MODEL` — referenced by the framework config's\n"
            "`plan`/`build`/`title` agents). With the feature off the keys\n"
            "stay in `.env` with empty values: OpenCode skips the empty\n"
            "references and falls back to its own default model, and your\n"
            "host global config (`~/.config/opencode`) applies. Toggle it\n"
            "with `ocframework reconfigure`, edit the values freely\n"
            "(reconfigure never rewrites non-empty values), or pin a model\n"
            "for one session with `launch -e OCF_MAIN_MODEL=...`.\n"
        ),
        "install": (
            "the `opencode` devcontainer feature "
            "(ghcr.io/dzharikhin/devcontainer-features/opencode), "
            "version-pinned via `OCF_AGENT_VERSION` — `latest` resolves to "
            "the newest OpenCode 2 release through the official update "
            "endpoint (GitHub's own `latest` release still marks the v1 "
            "line)."
        ),
        "config_layers": (
            "## Configuration Layers\n"
            "\n"
            "Config and env layers, lowest to highest precedence:\n"
            "\n"
            "| Layer | Location |\n"
            "|---|---|\n"
            "| Global | host `~/.config/opencode/`, mounted read-only "
            "(config dir incl. the `cli.json` terminal-settings base layer "
            "and `.env` with provider API keys) |\n"
            "| Project | this `.opencode/` worktree (`.env`, compose, "
            "`config.json` — materialized from the framework's "
            "project-template and yours to edit; `ocframework reconfigure` "
            "merges template updates, your edits win) |\n"
            "\n"
            "### Credentials\n"
            "\n"
            "The sandbox never stores credentials. Provider keys come from "
            "the env layer (global `~/.config/opencode/.env`, this `.env`, "
            "`launch -e`) and OpenCode 2 reads them live from the "
            "environment. The read-only `auth.json` is the framework's "
            "empty stub: OpenCode 2 copies a real one into its sandbox "
            "credential store, which the framework avoids by design. "
            "Connecting a provider from inside the sandbox is blocked "
            "(an `integration.connect` deny in the framework config) — "
            "authenticate on the host instead. Keys passed via the "
            "environment are visible to commands the agent runs (same as "
            "OpenCode 1).\n"
            "\n"
            "### Terminal UI settings\n"
            "\n"
            "Set `OPENCODE_CLI_CONFIG_CONTENT` in `.env` to single-line "
            "JSON to tweak the TUI: it is merged over the host "
            "`~/.config/opencode/cli.json` (objects merge, arrays and "
            "scalars replace; schema: https://opencode.ai/v2/cli.json — "
            "theme, mouse, keybinds, attention, ...). See the commented "
            "example in `.env`.\n"
            "\n"
            "### Cost guard\n"
            "\n"
            "The framework ships the `ocf-cost-guard` plugin "
            "(github:dzharikhin/ocf-cost-guard-plugin, tag-pinned in the "
            "framework config — bump the pin to upgrade). It is "
            "dormant unless configured: create `cost-guard.config.json` "
            "in this directory (project) or in `~/.config/opencode/` "
            '(global) — `{"maxCostUsd": 20, "warnAtPercent": 80, '
            '"mode": "warn"}`. `mode: "block"` additionally refuses '
            "prompts (and stops a running turn at the next step) once the "
            "session's cost reaches the limit. The budget is per session; "
            "subagent sessions are not counted. Example: "
            "`framework-nuts-and-bolts/opencode/cost-guard-example.json`.\n"
        ),
        "serve": (
            "## Run a Headless Server\n"
            "\n"
            "Run the OpenCode server inside the container so external clients "
            "(the TUI, SDK, IDE plugins, web UI) can connect:\n"
            "\n"
            "```sh\n"
            "{{LAUNCH_COMMAND}} --server\n"
            "```\n"
            "\n"
            "`--server` publishes the server port (container port 4096) and "
            "appends `serve --hostname 0.0.0.0 --port 4096` to the container "
            "command. Pass an explicit host port with `--server=5000`; without "
            "a value a free port is auto-assigned. Compose-configured ports "
            "are republished individually in this mode (`--service-ports` and "
            "`--publish` are mutually exclusive in `docker compose run`). Set "
            "`OPENCODE_SERVER_PASSWORD` in `.env` to enable basic auth (the "
            "username is fixed to `opencode`). Connect a client with "
            "`opencode --server http://localhost:4096`.\n"
        ),
        "acp": (
            "## Connect an Editor (ACP)\n"
            "\n"
            "OpenCode speaks the Agent Client Protocol (ACP), so "
            "ACP-compatible editors (Zed, JetBrains, Neovim) can drive the "
            "sandboxed agent over stdio JSON-RPC:\n"
            "\n"
            "```sh\n"
            "{{LAUNCH_COMMAND}} --acp <postfix>\n"
            "```\n"
            "\n"
            "The postfix is required and becomes part of the container name "
            "(`ocf_<repo>_<tool>_<postfix>`): an existing container with the "
            "same name is removed first, so reuse a postfix to replace the "
            "previous session and pick a unique one per editor instance. "
            "Managed volumes get the same postfix, so each session owns its "
            "state (including the Docker-in-Docker data volume). Configured "
            "port mappings are published as in a plain launch; their host "
            "ports are fixed, so a concurrent session of the same tool "
            "fails fast at launch when they are already in use.\n"
            "\n"
            "All launch chatter moves to stderr; stdout carries only the "
            "protocol stream. In Zed, add a custom agent "
            '(`"command"`/`"args"`/`"type"`):\n'
            "\n"
            "```json\n"
            "{\n"
            '  "agent": {\n'
            '    "custom": {\n'
            '      "command": "ocframework",\n'
            '      "args": ["launch", "--tool", "opencode", "--acp", "zed"],\n'
            '      "type": "custom"\n'
            "    }\n"
            "  }\n"
            "}\n"
            "```\n"
        ),
        "docs": "- OpenCode docs: https://opencode.ai",
    },
    "qwen": {
        "models": (
            "### Available Models\n"
            "\n"
            "Models are selected via the model stack in `.env` "
            "(`OCF_MAIN_MODEL`, `OCF_BUILD_MODEL`, `OCF_SMALL_MODEL` — only "
            "the main model is wired for qwen) or in the qwen settings "
            "layers. The `models` feature (wizard prompt, default off) "
            "manages the stack: with the feature off the keys stay in "
            "`.env` with empty values — qwen resolves the framework "
            "settings' `${OCF_MAIN_MODEL}` reference to an empty name and "
            "falls back to its default model. Keep the keys (empty) rather "
            "than deleting them; the framework settings reference them, "
            "and an unset reference breaks qwen's model resolution. "
            "Toggle with `ocframework reconfigure`; custom values survive "
            "toggles untouched.\n"
        ),
        "install": (
            "Node.js 22 + `npm install -g @qwen-code/qwen-code` in the "
            "Dockerfile, version-pinned via the `OCF_AGENT_VERSION` build arg."
        ),
        "config_layers": (
            "## Configuration Layers\n"
            "\n"
            "Settings layers, lowest to highest precedence (qwen native "
            "scopes):\n"
            "\n"
            "| Layer | Location |\n"
            "|---|---|\n"
            "| Global | host `~/.qwen/settings.json`, injected as "
            "`QWEN_CODE_SYSTEM_DEFAULTS_PATH` |\n"
            "| Project | this `.qwen/` worktree (`settings.json` — "
            "materialized from the framework's project-template and yours "
            "to edit; `ocframework reconfigure` merges template updates, "
            "your edits win) |\n"
            "\n"
            "qwen has no auth file: API keys (`DASHSCOPE_API_KEY`, or "
            "`OPENAI_API_KEY` + `OPENAI_BASE_URL`) are provided via the env "
            "layer (`.env` or `launch -e`).\n"
        ),
        "serve": (
            "## Run a Headless Server\n"
            "\n"
            "Run the Qwen Code Web Shell inside the container:\n"
            "\n"
            "```sh\n"
            "{{LAUNCH_COMMAND}} --server\n"
            "```\n"
            "\n"
            "`--server` publishes the Web Shell port (container port 4170), "
            "appends `serve --hostname 0.0.0.0 --port 4170` to the container "
            "command and auto-generates a `QWEN_SERVER_TOKEN`, printed once "
            "at launch (a value set in `.env` or passed via `-e` wins). Pass "
            "an explicit host port with `--server=5000`; without a value a "
            "free port is auto-assigned. Compose-configured ports are "
            "republished individually in this mode. `qwen serve` is "
            "experimental - the TUI remains the stable path.\n"
        ),
        "acp": (
            "## Connect an Editor (ACP)\n"
            "\n"
            "Qwen Code supports ACP (Agent Client Protocol) via `--acp`, so "
            "ACP-compatible editors (Zed, JetBrains, Neovim) can drive the "
            "sandboxed agent over stdio JSON-RPC:\n"
            "\n"
            "```sh\n"
            "{{LAUNCH_COMMAND}} --acp <postfix>\n"
            "```\n"
            "\n"
            "The postfix is required and becomes part of the container name "
            "(`ocf_<repo>_<tool>_<postfix>`): an existing container with the "
            "same name is removed first, so reuse a postfix to replace the "
            "previous session and pick a unique one per editor instance. "
            "Managed volumes get the same postfix, so each session owns its "
            "state (including the Docker-in-Docker data volume). Configured "
            "port mappings are published as in a plain launch; their host "
            "ports are fixed, so a concurrent session of the same tool "
            "fails fast at launch when they are already in use.\n"
            "\n"
            "All launch chatter moves to stderr; stdout carries only the "
            "protocol stream. In Zed, add a custom agent "
            '(`"command"`/`"args"`/`"type"`):\n'
            "\n"
            "```json\n"
            "{\n"
            '  "agent": {\n'
            '    "custom": {\n'
            '      "command": "ocframework",\n'
            '      "args": ["launch", "--tool", "qwen", "--acp", "zed"],\n'
            '      "type": "custom"\n'
            "    }\n"
            "  }\n"
            "}\n"
            "```\n"
        ),
        "docs": "- Qwen Code docs: https://github.com/QwenLM/qwen-code",
    },
    "dsh": {
        "models": (
            "### Available Models\n"
            "\n"
            "dsh takes credentials from the environment: set the "
            "provider key (e.g. `ZAI_TOKEN` for the shipped zai route) "
            "in this `.dsh/.env`, in the host `~/.dsh/.env` (merged as "
            "lowest-priority launch env), or pass it with `launch -e`. "
            "Provider and model entries live in the system layer "
            "(`~/.dsh/cordis.patch.yml` or its framework stub: "
            "`apiKeyEnv` credential refs; `llm-pi-ai` provider rows "
            "register routes, `agent-default-model` pins the default). "
            "The model-stack env vars (`OCF_MAIN_MODEL`, "
            "`OCF_BUILD_MODEL`, `OCF_SMALL_MODEL`) are not wired for "
            "dsh (the `models` feature prompt is hidden for this "
            "tool).\n"
        ),
        "install": (
            "Node.js 24 + `npm install -g @deepseek-ai/dsh pnpm@10` and "
            "`ripgrep` in the Dockerfile, version-pinned via the "
            "`OCF_AGENT_VERSION` build arg."
        ),
        "config_layers": (
            "## Configuration Layers\n"
            "\n"
            "Config and env layers, lowest to highest precedence:\n"
            "\n"
            "| Layer | Location |\n"
            "|---|---|\n"
            "| Global | host `~/.dsh/cordis.patch.yml` (provider route + "
            "default model), `~/.dsh/.credentials.yaml` and `~/.dsh/.env`, "
            "bind-mounted read-only into the volume-backed container "
            "`DSH_HOME`; framework stubs stand in when the host files are "
            "missing |\n"
            "| Project | this `.dsh/` worktree: `cordis.patch.yml` "
            "(materialized from the framework's project-template and yours "
            "to edit; `ocframework reconfigure` merges template updates, "
            "your edits win) and `root.patch.yml` (the ACP router wiring) |\n"
            "| Session | per-session profiles under the `DSH_HOME` volume: "
            "every ACP session is its own dsh child process, so "
            "`plugin_manager` installs live only in that session |\n"
            "\n"
        ),
        "credentials": (
            "Saving settings or keys through the in-container Web UI "
            "fails against the read-only mounts - edit the system layer "
            "on the host instead: `~/.dsh/cordis.patch.yml` (provider "
            "route, default model) and `~/.dsh/.credentials.yaml` "
            "(must be owner-only, mode 0600; the framework stub is "
            "fixed up at `init`). Provider keys come from the "
            "environment: put them in this `.dsh/.env`, in the host "
            "`~/.dsh/.env`, or pass with `launch -e` - every variable "
            "reaches the container and is inherited by session "
            "children.\n"
        ),
        "serve": (
            "## Run the Web UI\n"
            "\n"
            "dsh ships no TUI - the Web UI is the interactive surface:\n"
            "\n"
            "```sh\n"
            "{{LAUNCH_COMMAND}} --server\n"
            "```\n"
            "\n"
            "`--server` publishes the Web UI port (container port 3080) "
            "and runs `dsh web --patch "
            "/opt/ocframework/config/dsh/web-bind-all.patch.yml "
            "--no-open --port 3080` (the overlay binds all interfaces "
            "inside the sandbox; the CLI itself rejects `--host "
            "0.0.0.0`). Copy the one-time `?token=…` URL from the "
            "launch output and open "
            "`http://127.0.0.1:<host-port>/?token=…` (pass "
            "`--server=5000` to fix the host port; without a value a "
            "free port is auto-assigned). Plain `launch` runs bare "
            "`dsh`, which exits with a usage error - use `--server` or "
            "pass through explicitly, e.g. `{{LAUNCH_COMMAND}} -- web "
            "--no-open` or `{{LAUNCH_COMMAND}} -- --profile headless "
            '"run tests"`.\n'
        ),
        "acp": (
            "## Editor Integration (ACP)\n"
            "\n"
            "ACP runs a root dsh whose ACP bridge is the acp-sandbox\n"
            "router (see `.dsh/root.patch.yml`): every editor session\n"
            "becomes a dedicated child dsh process with its own profile,\n"
            "so session-scoped plugin installs never leak between\n"
            "sessions and project-layer edits reach only future\n"
            "sessions:\n"
            "\n"
            "```sh\n"
            "{{LAUNCH_COMMAND}} --acp <postfix>\n"
            "```\n"
        ),
        "docs": (
            "- dsh repository: https://github.com/deepseek-ai/deepseek-harness\n"
            "- dsh docs site: https://deepseek-harness.github.io/deepseek-harness/"
        ),
    },
}


class TemplateHandler:
    """Handles loading and rendering of template files."""

    # Template filenames (without extension)
    DEVCONTAINER_TEMPLATE = "devcontainer.template.json"
    DOCKERFILE_TEMPLATE = "dockerfile.template"
    ENV_TEMPLATE = "env.template"
    COMPOSE_TEMPLATE = "docker-compose.template.yaml"
    README_TEMPLATE = "readme.template.md"

    @staticmethod
    def load_json_template(template_name: str) -> dict:
        """Load a JSON template file.

        Args:
            template_name: Name of template file (e.g., "devcontainer.template.json")

        Returns:
            Parsed JSON content as dictionary
        """
        content = (
            files("opencode_framework.templates").joinpath(template_name).read_text()
        )
        return json.loads(content)

    @staticmethod
    def load_text_template(template_name: str) -> str:
        """Load a text template file.

        Args:
            template_name: Name of template file (e.g., "env.template")

        Returns:
            Template content as string
        """
        return files("opencode_framework.templates").joinpath(template_name).read_text()

    @staticmethod
    def render_template(template: str, variables: Dict[str, str]) -> str:
        """Render template with variable substitution.

        Replaces {{VARIABLE}} placeholders with values from variables dict.
        Variables dict keys should include the full {{VARIABLE}} syntax.

        Args:
            template: Template string with {{VARIABLE}} placeholders
            variables: Dictionary mapping full placeholders (with braces) to values

        Returns:
            Rendered template with substitutions applied
        """
        result = template

        # Replace all {{VARIABLE}} patterns
        for placeholder, value in variables.items():
            result = result.replace(placeholder, value)

        return result

    @classmethod
    def load_devcontainer_template(cls) -> dict:
        """Load devcontainer template.

        Returns:
            Parsed devcontainer.json template
        """
        return cls.load_json_template(cls.DEVCONTAINER_TEMPLATE)

    @classmethod
    def load_dockerfile_template(cls) -> str:
        """Load Dockerfile template.

        Returns:
            Dockerfile template content
        """
        return cls.load_text_template(cls.DOCKERFILE_TEMPLATE)

    @classmethod
    def load_env_template(cls) -> str:
        """Load environment template.

        Returns:
            Environment template content
        """
        return cls.load_text_template(cls.ENV_TEMPLATE)

    @classmethod
    def load_compose_template(cls) -> str:
        """Load docker-compose template.

        Returns:
            Docker compose template content
        """
        return cls.load_text_template(cls.COMPOSE_TEMPLATE)

    @classmethod
    def load_readme_template(cls) -> str:
        """Load README template.

        Returns:
            README template content
        """
        return cls.load_text_template(cls.README_TEMPLATE)

    @classmethod
    def render_env_template(
        cls,
        global_config_path: Optional[str] = None,
        global_auth_path: Optional[str] = None,
        framework_repo_path: Optional[str] = None,
        agent_tool: str = DEFAULT_TOOL,
        npmrc_path: Optional[str] = None,
        m2_settings_path: Optional[str] = None,
        java_build_tools: Optional[List[str]] = None,
        gitconfig_path: Optional[str] = None,
        ssh_dir_path: Optional[str] = None,
        ssh_agent_dir: Optional[str] = None,
        models_enabled: bool = False,
    ) -> str:
        """Render environment template with paths and the tool fragment.

        Args:
            global_config_path: Path to the global config layer (dir or file)
            global_auth_path: Path to the global auth file (opencode and dsh)
            framework_repo_path: Path to framework repository
            agent_tool: Agent tool name ("opencode" | "qwen" | "dsh")
            npmrc_path: Host ``~/.npmrc`` path when the file exists,
                else None/"" (compose then falls back to /dev/null)
            m2_settings_path: Host ``~/.m2/settings.xml`` path when the
                Maven feature is on and the file exists, else None/""
            java_build_tools: Enabled Java build tools (e.g., ["maven"],
                ["gradle"]); drives the GRADLE_OPTS fragment
            gitconfig_path: Host ``~/.gitconfig`` path when the file
                exists, else None/"" (compose then falls back to
                /dev/null)
            ssh_dir_path: Host ``~/.ssh`` directory path when the ssh
                feature is on and the directory exists, else None/""
            ssh_agent_dir: Host ssh-agent socket directory (fixed
                ``~/.ocframework/ssh-agent`` default), else None/""
            models_enabled: Whether the 'models' feature is on; drives
                the model-stack values (managed defaults when on, empty
                — feature off — otherwise)

        Returns:
            Rendered environment template
        """
        template = cls.load_env_template()
        spec = get_tool_spec(agent_tool)

        gradle_env = (
            f"\n{GRADLE_ENV_COMMENT}\n{GRADLE_OPTS_LINE}"
            if "gradle" in (java_build_tools or [])
            else ""
        )
        model_stack_env = "\n" + "\n".join(model_stack_env_lines(models_enabled))

        replacements = {
            "{{AGENT_ENV_TEMPLATE}}": spec.env_template_fragment,
            "{{OCF_GLOBAL_CONFIG_PATH}}": global_config_path or "",
            "{{OCF_GLOBAL_AUTH_PATH}}": global_auth_path or "",
            "{{OCF_LOCAL_FRAMEWORK_PATH}}": framework_repo_path or "",
            "{{OCF_NPMRC_PATH}}": npmrc_path or "",
            "{{OCF_M2_SETTINGS_PATH}}": m2_settings_path or "",
            "{{OCF_GITCONFIG_PATH}}": gitconfig_path or "",
            "{{OCF_SSH_DIR_PATH}}": ssh_dir_path or "",
            "{{OCF_SSH_AGENT_DIR}}": ssh_agent_dir or "",
            "{{GRADLE_ENV}}": gradle_env,
            "{{MODEL_STACK_ENV}}": model_stack_env,
        }

        return cls.render_template(template, replacements)

    @classmethod
    def render_compose_template(
        cls,
        repo_root_name: str,
        optional_features: Optional[List[str]] = None,
        port_mappings: Optional[List[str]] = None,
        java_build_tools: Optional[List[str]] = None,
        agent_tool: str = DEFAULT_TOOL,
        docker_caps: bool = False,
        ssh_files: Optional[List[str]] = None,
    ) -> str:
        """Render docker-compose template for the configured agent tool.

        Service name, entrypoint binary and the agent env/mount blocks
        come from the tool spec; everything else is tool-agnostic sandbox.

        Args:
            repo_root_name: Name of the repo
            optional_features: List of enabled optional features (e.g., ["python"])
            port_mappings: List of Docker-style port mappings (e.g., ["8080:8080"])
            java_build_tools: Enabled Java build tools (e.g., ["maven"], ["gradle"]).
                Empty/None mounts no build-tool volumes.
            agent_tool: Agent tool name ("opencode" | "qwen" | "dsh")
            docker_caps: Caps-mode selector for the docker feature —
                switches the data-root mount target and the security
                block to the caps variants (rootless outer daemon)
            ssh_files: ssh-feature allowlist of file paths relative to
                the host ~/.ssh directory; empty/None mounts nothing

        Returns:
            Rendered docker-compose content
        """
        template = cls.load_compose_template()
        spec = get_tool_spec(agent_tool)
        repo_name = repo_root_name
        tool = spec.name

        # Mount order must match ComposeGenerator.rebuild_features exactly,
        # so a fresh render is reconcile-clean: npmrc + gitconfig mirrors
        # (always on, tool-agnostic, /dev/null fallback), python venv,
        # Java build tools, Docker storage, ssh per-file mirrors
        # (feature-gated, only when the host ~/.ssh exists — no
        # /dev/null fallback for file mounts; private key material is
        # never in the allowlist).
        additional_volume_mounts = f"\n{NPMRC_MOUNT_LINE}\n{GITCONFIG_MOUNT_LINE}"
        entrypoint = managed_entrypoint(
            spec.binary, "docker" in (optional_features or [])
        )

        if optional_features and "python" in optional_features:
            additional_volume_mounts += (
                f"\n      - {managed_volume_name('venv', repo_name, tool)}:"
                f"${{OCF_LOCAL_REPO_ROOT:-${{PWD}}}}/.venv"
            )

        # Java build tools: maven or gradle, or both
        if optional_features and "java" in optional_features:
            tools = java_build_tools or []
            if "maven" in tools:
                additional_volume_mounts += (
                    f"\n      - {managed_volume_name('m2', repo_name, tool)}:"
                    f"/home/${{REMOTE_USER}}/.m2"
                )
                additional_volume_mounts += f"\n{M2_SETTINGS_MOUNT_LINE}"
            if "gradle" in tools:
                additional_volume_mounts += (
                    f"\n      - {managed_volume_name('gradle', repo_name, tool)}:"
                    f"/home/${{REMOTE_USER}}/.gradle"
                )

        if optional_features and "docker" in optional_features:
            data_root_target = (
                DOCKER_CAPS_DATA_ROOT_TARGET if docker_caps else DOCKER_DATA_ROOT_TARGET
            )
            additional_volume_mounts += (
                f"\n      - {managed_volume_name('docker', repo_name, tool)}:"
                f"{data_root_target}"
            )

        # dsh composes its system layer inside a volume-backed DSH_HOME:
        # the named volume carries the mutable state (profiles/,
        # sessions/, logs/) and the system-layer file binds in the
        # agent mount fragment land over it (mount ordering by target
        # depth). Per-postfix volume names give every ACP container its
        # own DSH_HOME, so concurrent roots never collide on profiles.
        if tool == "dsh":
            additional_volume_mounts += (
                f"\n      - {managed_volume_name('dsh-home', repo_name, tool)}:"
                "/home/${REMOTE_USER}/.dsh"
            )

        if host_ssh_dir_path("ssh" in (optional_features or [])) and ssh_files:
            additional_volume_mounts += "".join(
                f"\n{ssh_file_mount_line(rel)}" for rel in ssh_files
            )
        # Agent socket directory mount is always on: last managed mount
        # line, after the ssh per-file block (must match the reconciler
        # injection order byte for byte).
        additional_volume_mounts += f"\n{SSH_AGENT_MOUNT_LINE}"
        security_lines = (
            (DOCKER_CAPS_SECURITY_LINES if docker_caps else DOCKER_SECURITY_LINES)
            if optional_features and "docker" in optional_features
            else BASE_SECURITY_LINES
        )
        docker_security = "\n".join(security_lines) + "\n"

        volume_keys = []
        if optional_features and "python" in optional_features:
            volume_keys.extend(managed_volume_keys("venv", repo_name, tool))
        if optional_features and "docker" in optional_features:
            volume_keys.extend(managed_volume_keys("docker", repo_name, tool))
        if optional_features and "java" in optional_features:
            tools = java_build_tools or []
            if "maven" in tools:
                volume_keys.extend(managed_volume_keys("m2", repo_name, tool))
            if "gradle" in tools:
                volume_keys.extend(managed_volume_keys("gradle", repo_name, tool))
        if tool == "dsh":
            volume_keys.extend(managed_volume_keys("dsh-home", repo_name, tool))

        top_level_volumes_section = ""
        if volume_keys:
            top_level_volumes_section = "\nvolumes:\n" + "\n".join(volume_keys) + "\n"

        ports_section = ""
        if port_mappings:
            port_lines = "".join(f"      - {p}\n" for p in port_mappings)
            ports_section = f"    ports:\n{port_lines}"

        # Managed environment entries pinning the sandbox-interior Docker
        # API endpoint and the unprivileged Ryuk reaper; both
        # docker-feature-gated (see DOCKER_HOST_ENV_LINE and
        # TESTCONTAINERS_RYUK_ENV_LINE). The Ryuk entry rides directly
        # after DOCKER_HOST so the reconciler can re-inject the pair as
        # one block (injection order must match byte for byte).
        docker_env_entry = (
            f"\n{DOCKER_HOST_ENV_LINE}\n{TESTCONTAINERS_RYUK_ENV_LINE}"
            if optional_features and "docker" in optional_features
            else ""
        )
        # Managed environment entry pinning the sandbox-interior
        # ssh-agent endpoint; always on (see SSH_AGENT_SOCK_ENV_LINE).
        ssh_agent_env_entry = f"\n{SSH_AGENT_SOCK_ENV_LINE}"

        replacements = {
            # Tool fragments first: replacement values may embed other
            # placeholders, which the later passes must still resolve.
            "{{SERVICE_NAME}}": spec.name,
            "{{OCF_CONFIG_DIR}}": spec.config_dirname,
            "{{AGENT_ENV}}": spec.compose_env_fragment,
            "{{AGENT_MOUNTS}}": spec.compose_mount_fragment,
            "{{OCF_REPO_ROOT_NAME}}": repo_root_name,
            "{{ADDITIONAL_VOLUME_MOUNTS}}": additional_volume_mounts,
            "{{TOP_LEVEL_VOLUMES_SECTION}}": top_level_volumes_section,
            "{{DOCKER_SECURITY}}": docker_security,
            "{{PORTS_SECTION}}": ports_section,
            "{{DOCKER_ENV_ENTRY}}": docker_env_entry,
            "{{SSH_AGENT_ENV_ENTRY}}": ssh_agent_env_entry,
            "{{ENTRYPOINT}}": entrypoint,
        }

        return cls.render_template(template, replacements)

    @classmethod
    def render_readme_template(
        cls,
        launch_command: str,
        reconfigure_command: str,
        debug_command: str,
        shell_command: str,
        branch_name: str,
        agent_tool: str = DEFAULT_TOOL,
    ) -> str:
        """Render README template for the configured agent tool.

        Tool-specific sections (models, install, config layers, serve,
        docs link) come from the per-tool section map; everything else
        is shared.

        Args:
            launch_command: CLI launch command
            reconfigure_command: CLI reconfigure command
            debug_command: CLI debug command
            shell_command: CLI shell command
            branch_name: Git branch name for config worktree
            agent_tool: Agent tool name ("opencode" | "qwen" | "dsh")

        Returns:
            Rendered README content
        """
        template = cls.load_readme_template()
        spec = get_tool_spec(agent_tool)
        sections = _README_SECTIONS[spec.name]

        replacements = {
            # Tool sections first: their text embeds {{LAUNCH_COMMAND}},
            # which the later pass must still resolve.
            "{{AGENT_MODELS_SECTION}}": sections["models"],
            "{{AGENT_INSTALL_LINE}}": sections["install"],
            "{{AGENT_CONFIG_LAYERS_SECTION}}": sections["config_layers"],
            "{{AGENT_SERVE_SECTION}}": sections["serve"],
            "{{AGENT_ACP_SECTION}}": sections["acp"],
            "{{AGENT_DOCS_LINE}}": sections["docs"],
            "{{LAUNCH_COMMAND}}": launch_command,
            "{{RECONFIGURE_COMMAND}}": reconfigure_command,
            "{{DEBUG_COMMAND}}": debug_command,
            "{{SHELL_COMMAND}}": shell_command,
            "{{BRANCH_NAME}}": branch_name,
            "{{CONFIG_DIR}}": spec.config_dirname,
        }

        return cls.render_template(template, replacements)
