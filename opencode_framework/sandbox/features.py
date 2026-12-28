"""Interactive devcontainer feature management for rebuilds."""

import json
import sys
from pathlib import Path, PurePosixPath
from typing import Dict, List, Optional, Tuple

import typer
from dotenv import dotenv_values

from opencode_framework.agent.layers import framework_stub_reference
from opencode_framework.agent.registry import DEFAULT_TOOL, get_tool_spec
from opencode_framework.config import (
    get_local_home,
    host_gitconfig_path,
    host_m2_settings_path,
    host_npmrc_path,
    host_ssh_dir_path,
    looks_like_private_key,
    ssh_dir_candidates,
)
from opencode_framework.generators.templates import (
    DOCKER_ENV_COMMENT,
    DOCKER_HOST_LINE,
    GRADLE_ENV_COMMENT,
    GRADLE_OPTS_LINE,
    MODEL_STACK_DEFAULTS,
    SSH_MOUNT_LINE,
    model_stack_env_lines,
)
from opencode_framework.sandbox.compose import ComposeGenerator
from opencode_framework.sandbox.devcontainer import DevcontainerGenerator
from opencode_framework.sandbox.runtime import (
    host_ssh_agent_dir,
    prepare_ssh_agent_dir,
)

# Shared feature catalog (key, human-readable description).
# Order matters: it defines the prompt order and is reused by the init wizard.
AVAILABLE_FEATURES: List[Tuple[str, str]] = [
    ("docker", "Docker engine (docker.io, compose v2, buildx)"),
    ("python", "Python + Poetry + uv"),
    ("nodejs", "Node.js + npm"),
    ("java", "Java (JDK)"),
    ("ssh", "SSH files from host (~/.ssh file allowlist, mounted read-only)"),
    (
        "models",
        "Model stack in .env (OCF_MAIN_MODEL / OCF_BUILD_MODEL / OCF_SMALL_MODEL)",
    ),
]

JAVA_BUILD_TOOLS = ["maven", "gradle"]


def is_interactive() -> bool:
    """Return True when stdin is a TTY (a human can answer prompts)."""
    try:
        return sys.stdin.isatty()
    except (AttributeError, ValueError):
        return False


def _prompt_single_feature(
    key: str,
    desc: str,
    currently_enabled: bool,
) -> bool:
    """Prompt to enable/disable one feature.

    Returns True if the feature should be enabled.
    """
    return typer.confirm(f"  Enable {desc}?", default=currently_enabled)


def _ssh_feature_desc_suffix() -> str:
    """Build the concrete file sample shown in the ssh feature prompt.

    Lists up to three mountable files currently under ``~/.ssh`` as
    full ``~/.ssh/<name>`` paths, so the menu shows what would actually
    be mounted before the user answers. Empty when nothing mountable
    exists (or the directory is absent).

    Returns:
        Suffix for the ssh feature description (possibly "").
    """
    mountable, _excluded = ssh_dir_candidates()
    if not mountable:
        return ""
    sample = ", ".join(f"~/.ssh/{rel}" for rel in mountable[:3])
    if len(mountable) > 3:
        sample += f", +{len(mountable) - 3} more"
    return f" — found: {sample}"


def _prompt_java_build_tools(current_tools: Optional[List[str]] = None) -> List[str]:
    """Prompt user to select Java build tools (Maven and/or Gradle).

    Args:
        current_tools: Currently enabled build tools (for prompt defaults).
            With no current tools both prompts default to No.

    Returns:
        List of enabled build tools (e.g. ["maven"], ["gradle"], ["maven","gradle"])
    """
    typer.echo("\nJava build tools:")

    cur = current_tools or []
    maven = typer.confirm("  Install Maven?", default=("maven" in cur))
    gradle = typer.confirm("  Install Gradle?", default=("gradle" in cur))

    tools: List[str] = []
    if maven:
        tools.append("maven")
    if gradle:
        tools.append("gradle")

    return tools


def prompt_feature_changes(
    current_features: List[str],
    current_java_build_tools: Optional[List[str]] = None,
    current_ssh_files: Optional[List[str]] = None,
    agent_tool: str = DEFAULT_TOOL,
) -> Tuple[List[str], List[str], List[str]]:
    """Show the feature selection menu, pre-filled with the current state.

    Enabling Java prompts for Maven/Gradle; enabling ssh prompts for
    the ~/.ssh file allowlist (the confirm line lists a sample of the
    files found under ~/.ssh). The models feature (default-model stack
    in .env) is only offered for tools whose configuration references
    the model-stack env vars (``ToolSpec.model_env_stack``) — dsh never
    sees the prompt.

    Args:
        current_features: Currently-enabled feature keys
        current_java_build_tools: Currently enabled Java build tools (for defaults)
        current_ssh_files: Current ssh file allowlist (for defaults)
        agent_tool: Agent tool name ("opencode" | "qwen" | "dsh-freehand"); gates
            the models feature prompt (hidden for unwired tools)

    Returns:
        Tuple of (selected_features, java_build_tools, ssh_files)
    """
    typer.echo("\nCurrent feature configuration:")
    typer.echo(
        f"  Features: {', '.join(current_features) if current_features else '(none)'}"
    )
    typer.echo("\nSelect features:")

    selected: List[str] = []
    java_build_tools: List[str] = list(current_java_build_tools or [])
    ssh_files: List[str] = list(current_ssh_files or [])
    ssh_desc_suffix = _ssh_feature_desc_suffix()
    models_available = get_tool_spec(agent_tool).model_env_stack

    for key, desc in AVAILABLE_FEATURES:
        if key == "ssh":
            desc = f"{desc}{ssh_desc_suffix}"
        if key == "models" and not models_available:
            # Not wired for this tool (dsh): the .env keys render and
            # pass through, but nothing consumes them.
            continue
        if _prompt_single_feature(key, desc, key in current_features):
            selected.append(key)
            if key == "java":
                java_build_tools = _prompt_java_build_tools(java_build_tools)
            if key == "ssh":
                ssh_files = prompt_ssh_files(ssh_files)
        elif key == "java":
            java_build_tools = []
        elif key == "ssh":
            ssh_files = []

    return selected, java_build_tools, ssh_files


def parse_port_mappings(raw: str) -> List[str]:
    """Parse a comma-separated port string into a list of port specs.

    Empty/blank entries are dropped.  Specs are passed through verbatim
    (no validation of internals).

    Args:
        raw: Comma-separated string (e.g. "8080:8080, 3000:3000")

    Returns:
        List of port specs (e.g. ["8080:8080", "3000:3000"])
    """
    return [p.strip() for p in raw.split(",") if p.strip()]


def prompt_port_mappings(current_ports: Optional[List[str]] = None) -> List[str]:
    """Prompt for port mappings as comma-separated Docker-style strings.

    Args:
        current_ports: Existing port mappings (pre-fills the default on rebuild)

    Returns:
        List of port specs
    """
    if current_ports is None:
        current_ports = []
    default_str = ", ".join(current_ports)
    raw = typer.prompt(
        "\nPort mappings (host:container, comma-separated; blank for none)",
        default=default_str,
        show_default=bool(current_ports),
    )
    return parse_port_mappings(raw)


def parse_ssh_files(raw: str) -> List[str]:
    """Parse a comma-separated ssh file list into normalized entries.

    Entries are trimmed, ``./`` prefixes are normalized away and
    duplicates are dropped (first occurrence wins, order preserved).

    Args:
        raw: Comma-separated relative paths (e.g. "config, known_hosts")

    Returns:
        List of normalized relative path strings
    """
    entries: List[str] = []
    for part in raw.split(","):
        entry = PurePosixPath(part.strip()).as_posix()
        if not entry or entry == ".":
            continue
        if entry not in entries:
            entries.append(entry)
    return entries


def validate_ssh_file_entries(
    entries: List[str], ssh_dir: Optional[Path] = None
) -> Tuple[List[str], List[str]]:
    """Validate ssh file allowlist entries against the host ~/.ssh.

    An entry must be a relative path (no leading ``/``, no ``..``
    segments) without ``:`` (compose bind separator), and must resolve
    to an existing regular file under ``~/.ssh`` (directories, sockets
    and FIFOs are rejected). Private key material is allowed here —
    mounting it is an explicit user choice; the caller is expected to
    warn.

    Args:
        entries: Candidate relative paths (as returned by
            ``parse_ssh_files``)
        ssh_dir: The host ~/.ssh directory; defaults to the local
            user's ``~/.ssh``

    Returns:
        Tuple of (valid entries, human-readable problem messages)
    """
    if ssh_dir is None:
        ssh_dir = get_local_home() / ".ssh"
    valid: List[str] = []
    problems: List[str] = []
    for entry in entries:
        if entry.startswith("/"):
            problems.append(f"'{entry}': must be relative to ~/.ssh")
            continue
        if ":" in entry:
            problems.append(f"'{entry}': must not contain ':'")
            continue
        if any(part == ".." for part in entry.split("/")):
            problems.append(f"'{entry}': must not contain '..' segments")
            continue
        candidate = ssh_dir / entry
        if not candidate.exists():
            problems.append(f"'{entry}': not found in ~/.ssh")
            continue
        if not candidate.is_file():
            problems.append(f"'{entry}': not a regular file")
            continue
        valid.append(entry)
    return valid, problems


def prompt_ssh_files(current: Optional[List[str]] = None) -> List[str]:
    """Prompt for the ssh-feature file allowlist under host ~/.ssh.

    The default is the current allowlist when one exists, otherwise the
    mountable files found under ``~/.ssh`` (private key material and
    non-regular files are excluded from the offer and listed as such).
    Invalid entries re-prompt with the valid subset as the new default.
    Selecting a private-looking key explicitly is allowed but warned
    about.

    Args:
        current: Current allowlist (pre-fills the default on rebuild)

    Returns:
        Validated list of file paths relative to ~/.ssh
    """
    mountable, excluded = ssh_dir_candidates()
    default_list = list(current) if current is not None else mountable

    typer.echo("\nSSH files from ~/.ssh:")
    if mountable:
        typer.echo(f"  Available: {', '.join(mountable)}")
    else:
        typer.echo("  Nothing mountable found under ~/.ssh")
    if excluded:
        typer.echo(
            f"  Excluded (private key material or unsafe name): {', '.join(excluded)}"
        )

    while True:
        default_str = ", ".join(default_list)
        raw = typer.prompt(
            "  Files to mount (relative paths, comma-separated; blank for none)",
            default=default_str,
            show_default=bool(default_list),
        )
        entries = parse_ssh_files(raw)
        entries, problems = validate_ssh_file_entries(entries)
        if not problems:
            break
        for problem in problems:
            typer.secho(f"  {problem}", fg=typer.colors.YELLOW)
        default_list = entries

    ssh_dir = get_local_home() / ".ssh"
    for rel in entries:
        if looks_like_private_key(ssh_dir / rel):
            typer.secho(
                f"  Warning: '{rel}' looks like a private key and will be "
                "readable inside the sandbox.",
                fg=typer.colors.YELLOW,
            )
    return entries


def _raw_env_value(lines: List[str], key: str) -> Optional[str]:
    """Read a raw ``KEY=value`` entry from .env lines (no interpolation).

    Returns the stripped value of the first entry, or None when the key
    is absent or empty.
    """
    for line in lines:
        if line.startswith(f"{key}="):
            value = line[len(key) + 1 :].strip()
            return value or None
    return None


def reconcile_env_for_features(
    env_path: Path,
    java_build_tools: List[str],
    models_enabled: bool,
    ssh_enabled: bool = False,
    agent_tool: str = DEFAULT_TOOL,
) -> bool:
    """Reconcile feature-dependent entries in the config worktree's .env.

    Surgically updates (never regenerates) the ``OCF_NPMRC_PATH``,
    ``OCF_M2_SETTINGS_PATH``, ``OCF_GITCONFIG_PATH`` and
    ``OCF_SSH_DIR_PATH`` host-mirror values and the managed
    ``GRADLE_OPTS`` lines to match the final feature selection and the
    current host file state; all other lines are preserved verbatim.
    When Gradle is enabled an existing ``GRADLE_OPTS`` line is pinned
    to the managed daemonless value; when disabled only lines matching
    the managed value (and its comment) are removed, so custom values
    survive.

    The model-stack keys (``OCF_MAIN_MODEL``, ``OCF_BUILD_MODEL``,
    ``OCF_SMALL_MODEL``) are always kept PRESENT — an empty value is
    the feature-off state. They must not be removed even when off:
    qwen's framework settings.json references the vars and qwen leaves
    an unset reference as literal text (a broken model name), while an
    empty value resolves to "" and falls back to the tool's default
    model. With ``models_enabled`` only empty values are filled with
    the managed defaults; without it only values equal to the managed
    defaults are emptied — custom values survive both directions.
    Missing keys are re-inserted after ``OCF_AGENT_VERSION`` (the
    whole managed block, comment included, when all three are gone).

    ``DOCKER_HOST`` is no longer managed here: the pinned default lives
    in the compose environment block (see ``DOCKER_HOST_ENV_LINE``),
    so legacy managed ``.env`` lines (and their comment) are stripped
    unconditionally as a migration while custom values survive — they
    still reach the container through compose interpolation and the
    launch ``--env`` pass-through.

    ``OCF_SSH_AGENT_DIR`` (the fixed ssh-agent socket directory) is
    inserted with the default path when missing and preserved verbatim
    otherwise: unlike the mirror keys it is a framework decision, not
    host state, so user-edited values survive every reconfigure.

    For tools that do not mirror a host auth file (opencode v2), the
    ``OCF_GLOBAL_AUTH_PATH`` entry is pinned to the framework stub:
    v2 copies a mirrored legacy ``auth.json`` once into the sandbox
    credential store, persisting credentials there and outranking
    env-provided keys, so the sandbox must never point at a real
    credential file. The pin lands before the first v2 start, keeping
    the one-time copy a no-op.

    Args:
        env_path: Path to the config worktree's .env file.
        java_build_tools: Final Java build tool selection
            (e.g., ["maven"], ["gradle"], ["maven", "gradle"]).
        models_enabled: Final 'models' feature state (required — the
            caller owns the detection/prompt decision).
        ssh_enabled: Whether the ssh feature is enabled; gates the
            ``OCF_SSH_DIR_PATH`` value.
        agent_tool: Agent tool name ("opencode" | "qwen" | "dsh-freehand");
            drives the auth-stub pin (non-mirroring tools only).

    Returns:
        True when the file content changed.
    """
    text = env_path.read_text()
    lines = text.splitlines()

    desired_values = {
        "OCF_NPMRC_PATH": host_npmrc_path(),
        "OCF_M2_SETTINGS_PATH": host_m2_settings_path("maven" in java_build_tools),
        "OCF_GITCONFIG_PATH": host_gitconfig_path(),
        "OCF_SSH_DIR_PATH": host_ssh_dir_path(ssh_enabled),
    }
    have_gradle = "gradle" in java_build_tools
    ssh_agent_dir_seen = any(
        line.startswith("OCF_SSH_AGENT_DIR=")
        or line.startswith("export OCF_SSH_AGENT_DIR=")
        for line in lines
    )

    # Auth-stub pin for non-mirroring tools (opencode v2): the stub
    # reference is derived from the harness's own
    # OCF_LOCAL_FRAMEWORK_PATH entry, so no framework detection is
    # needed here. None leaves the auth line untouched.
    stub_auth_ref: Optional[str] = None
    if not get_tool_spec(agent_tool).mirror_host_auth:
        framework_path = _raw_env_value(lines, "OCF_LOCAL_FRAMEWORK_PATH")
        if framework_path:
            stub_auth_ref = framework_stub_reference(
                get_tool_spec(agent_tool), framework_path
            )

    out: List[str] = []
    seen = {key: False for key in desired_values}
    seen_model = {key: False for key in MODEL_STACK_DEFAULTS}
    seen_auth = False
    seen_gradle = False

    for line in lines:
        key_match = next(
            (
                key
                for key in desired_values
                if line.startswith(f"{key}=") or line.startswith(f"export {key}=")
            ),
            None,
        )
        if key_match:
            if not seen[key_match]:
                seen[key_match] = True
                out.append(f"{key_match}={desired_values[key_match]}")
            continue
        model_match = next(
            (
                key
                for key in MODEL_STACK_DEFAULTS
                if line.startswith(f"{key}=") or line.startswith(f"export {key}=")
            ),
            None,
        )
        if model_match is not None:
            if not seen_model[model_match]:
                seen_model[model_match] = True
                if line.startswith("export "):
                    value = line[len(f"export {model_match}=") :].strip()
                else:
                    value = line[len(f"{model_match}=") :].strip()
                if models_enabled:
                    # Fill only empty slots; non-empty values (managed
                    # or custom) survive untouched.
                    out.append(
                        f"{model_match}={value or MODEL_STACK_DEFAULTS[model_match]}"
                    )
                elif not value or value == MODEL_STACK_DEFAULTS[model_match]:
                    # Feature off: empty the managed default, keep the
                    # key present (empty = off, never absent).
                    out.append(f"{model_match}=")
                else:
                    # Custom value: preserved verbatim (GRADLE_OPTS-style).
                    out.append(line)
            continue  # duplicate model-key lines are dropped
        if stub_auth_ref is not None and (
            line.startswith("OCF_GLOBAL_AUTH_PATH=")
            or line.startswith("export OCF_GLOBAL_AUTH_PATH=")
        ):
            if not seen_auth:
                seen_auth = True
                out.append(f"OCF_GLOBAL_AUTH_PATH={stub_auth_ref}")
            continue
        if line.startswith("GRADLE_OPTS=") or line.startswith("export GRADLE_OPTS="):
            if have_gradle:
                if not seen_gradle:
                    seen_gradle = True
                    out.append(GRADLE_OPTS_LINE)
            elif line == GRADLE_OPTS_LINE:
                continue  # managed line from a previous render: drop
            else:
                out.append(line)
            continue
        if not have_gradle and line == GRADLE_ENV_COMMENT:
            continue
        if line == DOCKER_HOST_LINE:
            # Legacy managed line (the pinned default moved to the
            # compose environment block): drop unconditionally.
            continue
        if line == DOCKER_ENV_COMMENT:
            # Comment of the legacy managed fragment: drop with it.
            continue
        out.append(line)

    def _insert_after(prefix: str, new_lines: List[str]) -> None:
        for i, existing in enumerate(out):
            if existing.startswith(prefix):
                out[i + 1 : i + 1] = new_lines
                return
        out.extend(new_lines)

    if not seen["OCF_NPMRC_PATH"]:
        _insert_after(
            "OCF_REMOTE_FRAMEWORK_CONFIG_PATH=",
            [f"OCF_NPMRC_PATH={desired_values['OCF_NPMRC_PATH']}"],
        )
    if not seen["OCF_M2_SETTINGS_PATH"]:
        _insert_after(
            "OCF_NPMRC_PATH=",
            [f"OCF_M2_SETTINGS_PATH={desired_values['OCF_M2_SETTINGS_PATH']}"],
        )
    if have_gradle and not seen_gradle:
        _insert_after(
            "OCF_M2_SETTINGS_PATH=",
            [GRADLE_ENV_COMMENT, GRADLE_OPTS_LINE],
        )
    if not seen["OCF_GITCONFIG_PATH"]:
        # Template order is npmrc < m2 < gradle block < gitconfig < ssh;
        # when gradle is on its managed line is guaranteed present here
        # (pre-existing or just inserted), so anchor past it, else past
        # the m2 line.
        gitconfig_anchor = GRADLE_OPTS_LINE if have_gradle else "OCF_M2_SETTINGS_PATH="
        _insert_after(
            gitconfig_anchor,
            [f"OCF_GITCONFIG_PATH={desired_values['OCF_GITCONFIG_PATH']}"],
        )
    if not seen["OCF_SSH_DIR_PATH"]:
        _insert_after(
            "OCF_GITCONFIG_PATH=",
            [f"OCF_SSH_DIR_PATH={desired_values['OCF_SSH_DIR_PATH']}"],
        )
    if stub_auth_ref is not None and not seen_auth:
        _insert_after(
            "OCF_GLOBAL_CONFIG_PATH=",
            [f"OCF_GLOBAL_AUTH_PATH={stub_auth_ref}"],
        )
    if not ssh_agent_dir_seen:
        # Fixed default path; preserved verbatim once present (see
        # docstring) — insert only, never rewrite.
        _insert_after(
            "OCF_SSH_DIR_PATH=",
            [f"OCF_SSH_AGENT_DIR={host_ssh_agent_dir()}"],
        )
    if not all(seen_model.values()):
        # Heal deleted model-stack keys: the keys must always exist
        # (qwen's framework settings reference them; see docstring).
        # Whole-block deletion heals with the full managed block so
        # the healed file matches the fresh render; partial heals
        # insert only the missing keys.
        if not any(seen_model.values()):
            block = model_stack_env_lines(models_enabled)
        else:
            block = [
                f"{key}={MODEL_STACK_DEFAULTS[key] if models_enabled else ''}"
                for key in MODEL_STACK_DEFAULTS
                if not seen_model[key]
            ]
        _insert_after("OCF_AGENT_VERSION=", block)

    trailing = "\n" if text.endswith("\n") else ""
    new_text = "\n".join(out) + trailing
    if new_text == text:
        return False
    env_path.write_text(new_text)
    return True


def update_features(
    config_dir: Path,
    repo_name: str,
    agent_tool: str,
    docker_caps: bool = False,
    same: bool = False,
) -> bool:
    """Reconcile devcontainer features across a rebuild.

    Reads the current configuration, prompts for feature/port changes
    (prompts are skipped silently when stdin is not a TTY or when
    ``same`` is set — the detected selection is then used as-is, so
    non-interactive runs still reconcile), and surgically updates
    devcontainer.json and
    docker-compose.yaml when anything changes. The agent install
    feature entry is reconciled too (legacy keys swapped for the
    current one), so tool-install migrations propagate through
    ``reconfigure`` instead of freezing at harness-creation time. The
    Dockerfile-generating
        ``initializeCommand`` is always re-rendered from current framework
        code so image-level fixes (the Docker engine setup, the
        ocf-dockerd-start starter script, the managed Docker package
        list) propagate through ``reconfigure`` instead of freezing at
        harness-creation time; legacy feature keys (docker-in-docker:2)
    are migrated to the Docker representation, and the retired podman
    package set is swapped for the Docker packages. The .env is always
    reconciled (host dotfile mirror paths, managed GRADLE_OPTS lines,
    legacy DOCKER_HOST migration, the v2 auth-stub pin for
    non-mirroring tools, and the 'models' feature's model-stack values)
    to match the final feature selection
    and current host file state.

    The models feature (default-model stack in .env) has no
    devcontainer or compose footprint: its state is detected from the
    .env values (any non-empty ``OCF_MAIN_MODEL``/``OCF_BUILD_MODEL``/
    ``OCF_SMALL_MODEL`` value means on), prompted only for tools whose
    configuration wires the vars (``ToolSpec.model_env_stack``; the
    prompt is hidden for dsh), and reconciled by filling/emptying the
    values — custom values always survive, missing keys are healed in
    (empty when off: the keys must always exist, qwen's framework
    settings reference them).

    The ssh feature's state lives in the compose per-file mounts (it
    has no devcontainer footprint): it is detected from
    docker-compose.yaml, prompted as an allowlist of paths relative to
    ~/.ssh, and a legacy whole-directory ~/.ssh mount line is migrated
    to the current representation (dropping private keys from the
    mount set).

    Args:
        config_dir: Path to the agent tool's config worktree
            (e.g. .opencode/, .qwen/ or .dsh/)
        repo_name: Repository name (used in managed compose volume names)
        agent_tool: Agent tool name ("opencode" | "qwen" | "dsh-freehand"); drives the
            tool-suffixed volume names and entrypoint binary written by
            the compose reconciler
        docker_caps: Caps-mode selector for the docker feature, forwarded
            to the compose reconciler (rootless outer daemon detection)
        same: Force the non-interactive path even on a TTY (the
            ``reconfigure --same`` mode): keep the detected selection,
            skip all prompts, still reconcile

    Returns:
        True if any managed file was changed, False otherwise.
    """
    devcontainer_path = config_dir / "devcontainer.json"
    try:
        original_dc_text = devcontainer_path.read_text()
        devcontainer = json.loads(original_dc_text)
    except (OSError, ValueError) as exc:
        typer.secho(
            f"Warning: could not read {devcontainer_path} ({exc}); "
            "skipping feature selection.",
            fg=typer.colors.YELLOW,
        )
        return False

    current_features = DevcontainerGenerator.detect(devcontainer)
    current_java_build_tools = DevcontainerGenerator.detect_build_tools(devcontainer)

    # Reconcile the agent install entry (legacy feature keys → the
    # current key): the image must track the framework's tool choice,
    # which the optional-feature delta below never touches. Existing
    # current entries are preserved (user-edited options survive).
    if DevcontainerGenerator.reconcile_agent_install(
        devcontainer, get_tool_spec(agent_tool)
    ):
        typer.secho(
            f"Updated {config_dir.name}/devcontainer.json "
            f"(agent install feature for {agent_tool})",
            fg=typer.colors.GREEN,
        )

    compose_path = config_dir / "docker-compose.yaml"
    compose_text = ""
    current_ports: List[str] = []
    new_ports: List[str] = []
    current_ssh_files: List[str] = []
    legacy_ssh_mount = False
    if compose_path.exists():
        compose_text = compose_path.read_text()
        current_ports = ComposeGenerator.detect_ports(compose_text)
        current_ssh_files = ComposeGenerator.detect_ssh_files(compose_text)
        legacy_ssh_mount = SSH_MOUNT_LINE in compose_text
    # The ssh feature has no devcontainer footprint (the ssh binary
    # ships with the base image's common-utils feature), so detect()
    # cannot see it: the feature's state lives in the compose per-file
    # mounts, with the legacy whole-directory mount as a migration
    # marker.
    if "ssh" not in current_features and (current_ssh_files or legacy_ssh_mount):
        current_features.append("ssh")

    # The models feature has no devcontainer or compose footprint
    # either: its state lives in the .env values. The three keys are
    # always present (empty = off); any non-empty value — managed
    # default or user custom — means the model stack is pinned via env
    # and the feature is on.
    env_path = config_dir / ".env"
    raw_env: Dict[str, Optional[str]] = {}
    if env_path.is_file():
        raw_env = dict(dotenv_values(env_path))
        if "models" not in current_features and any(
            (raw_env.get(key) or "").strip() for key in MODEL_STACK_DEFAULTS
        ):
            current_features.append("models")

    if legacy_ssh_mount:
        typer.secho(
            "Note: legacy whole-directory ~/.ssh mount detected; "
            "migrating to per-file mounts (private keys are no longer "
            "mounted; add them explicitly if needed).",
            fg=typer.colors.YELLOW,
        )

    interactive = is_interactive() and not same
    if interactive:
        new_features, new_java_build_tools, new_ssh_files = prompt_feature_changes(
            current_features,
            current_java_build_tools,
            current_ssh_files,
            agent_tool=agent_tool,
        )
    else:
        new_features = list(current_features)
        new_java_build_tools = list(current_java_build_tools)
        new_ssh_files = list(current_ssh_files)
        if legacy_ssh_mount and not new_ssh_files:
            # Legacy migration without prompts: default to the
            # mountable files currently under ~/.ssh.
            new_ssh_files = ssh_dir_candidates()[0]

    if compose_path.exists():
        if interactive:
            new_ports = prompt_port_mappings(current_ports)
        else:
            new_ports = list(current_ports)

    # Reconcile the allowlist against the live host: files may have
    # disappeared since the harness was generated.
    if new_ssh_files:
        ssh_dir = get_local_home() / ".ssh"
        missing = [rel for rel in new_ssh_files if not (ssh_dir / rel).is_file()]
        if missing:
            typer.secho(
                "Warning: dropping ssh files no longer present under "
                f"~/.ssh: {', '.join(missing)}",
                fg=typer.colors.YELLOW,
            )
            new_ssh_files = [rel for rel in new_ssh_files if rel not in missing]

    features_changed = set(new_features) != set(current_features) or set(
        new_java_build_tools
    ) != set(current_java_build_tools)

    if features_changed:
        add = [f for f in new_features if f not in current_features]
        remove = [f for f in current_features if f not in new_features]
        DevcontainerGenerator.apply_delta(
            devcontainer,
            add=add,
            remove=remove,
            java_build_tools=new_java_build_tools,
        )

    # Refresh the managed Docker package list and swap out the retired
    # podman engine packages whenever the docker feature stays active,
    # even with an unchanged selection: package-level and engine-level
    # image fixes must propagate via reconfigure instead of freezing at
    # harness-creation time. Only the engine-specific podman names are
    # filtered (the shared rootless extras keep their positions —
    # stripping and re-appending them would reorder the list on every
    # run and break byte-stability); the merge is idempotent and
    # preserves unrelated/custom packages (ripgrep).
    if "docker" in new_features:
        raw_features = devcontainer.setdefault("features", {})
        if isinstance(raw_features, dict):
            DevcontainerGenerator._filter_apt_packages(
                raw_features,
                DevcontainerGenerator.LEGACY_PODMAN_ENGINE_PACKAGES.split(","),
            )
            DevcontainerGenerator._add_one_feature(raw_features, "docker")

    # Migrate the legacy docker-in-docker feature key (pre-Docker
    # harnesses): detect() reports it as "docker", but the stale key
    # must leave the features dict and the Docker packages must be
    # merged for the rebuilt image to carry the Docker engine.
    legacy_migrated = DevcontainerGenerator.migrate_legacy_dind(
        devcontainer, new_features
    )

    # Always re-render the Dockerfile initializer from current code: the
    # generated Dockerfile content must track the framework, not
    # harness-creation time (devcontainer.json is rewritten whenever the
    # serialized content differs — feature changes, legacy migration, or
    # an initializer drift from an older framework version).
    initializer = DevcontainerGenerator._build_dockerfile_initializer(
        agent_tool, new_features
    )
    devcontainer["initializeCommand"] = initializer
    new_dc_text = json.dumps(devcontainer, indent=2) + "\n"
    dc_changed = new_dc_text != original_dc_text
    if dc_changed:
        devcontainer_path.write_text(new_dc_text)
        typer.secho(
            f"Updated {config_dir.name}/devcontainer.json", fg=typer.colors.GREEN
        )

    # Always reconcile the compose file to match the declared feature set,
    # even when the user made no selection change. This restores any managed
    # footprints (e.g. the docker named volume, security block, entrypoint)
    # that may be missing from a stale or hand-edited compose.
    changed = features_changed or legacy_migrated or dc_changed

    # Reconcile the feature-dependent .env entries (host dotfile mirror
    # paths, managed GRADLE_OPTS lines, legacy DOCKER_HOST migration,
    # the model-stack values) even when the selection is unchanged: host
    # files may have appeared or disappeared since init.
    if "ssh" in new_features and not host_ssh_dir_path(True):
        typer.secho(
            "Warning: ssh feature selected but ~/.ssh does not exist on "
            "the host; the SSH mirror will be omitted. Re-run "
            "'ocframework reconfigure' after creating it.",
            fg=typer.colors.YELLOW,
        )
    if env_path.is_file():
        # A v1.x version pin can no longer work: the framework config
        # now targets OpenCode 2, so the harness would build a v1 binary
        # against v2 configuration.
        agent_version = (raw_env.get("OCF_AGENT_VERSION") or "").strip()
        if agent_version.startswith("1."):
            typer.secho(
                "Warning: OCF_AGENT_VERSION is pinned to OpenCode 1.x "
                f"({agent_version}), but the framework configuration "
                "targets OpenCode 2. Set OCF_AGENT_VERSION=latest (the "
                "newest v2) or a 2.x.y pin in .env.",
                fg=typer.colors.YELLOW,
            )
        if "models" not in new_features:
            surviving: List[str] = []
            for key, managed_default in MODEL_STACK_DEFAULTS.items():
                value = (raw_env.get(key) or "").strip()
                if value and value != managed_default:
                    surviving.append(f"{key}={value}")
            if surviving:
                typer.secho(
                    "Note: 'models' feature is off, but custom model-stack "
                    f"values remain in .env (kept verbatim): {', '.join(surviving)}. "
                    "Empty or remove them manually to stop pinning models "
                    "via env.",
                    fg=typer.colors.YELLOW,
                )
    if env_path.is_file() and reconcile_env_for_features(
        env_path,
        new_java_build_tools,
        models_enabled="models" in new_features,
        ssh_enabled="ssh" in new_features,
        agent_tool=agent_tool,
    ):
        typer.secho(f"Updated {config_dir.name}/.env", fg=typer.colors.GREEN)
        changed = True

    # Ensure the fixed ssh-agent socket directory exists (the .env key
    # wins over the default when the user set one): the printed start
    # command works immediately, and a missing directory would let
    # Docker create a root-owned one for the managed compose mount.
    if env_path.is_file():
        agent_dir_raw = (raw_env.get("OCF_SSH_AGENT_DIR") or "").strip()
        agent_dir = Path(agent_dir_raw) if agent_dir_raw else host_ssh_agent_dir()
    else:
        agent_dir = host_ssh_agent_dir()
    if not prepare_ssh_agent_dir(agent_dir):
        typer.secho(
            f"Warning: could not create the ssh-agent socket directory "
            f"at {agent_dir}; agent forwarding needs it.",
            fg=typer.colors.YELLOW,
        )

    if compose_path.exists():
        reconciled = ComposeGenerator.rebuild_features(
            compose_text,
            repo_name,
            new_features,
            port_mappings=new_ports,
            java_build_tools=new_java_build_tools,
            agent_tool=agent_tool,
            docker_caps=docker_caps,
            ssh_files=new_ssh_files,
        )
        if reconciled != compose_text:
            compose_path.write_text(reconciled)
            typer.secho(
                f"Updated {config_dir.name}/docker-compose.yaml",
                fg=typer.colors.GREEN,
            )
            changed = True

    if not changed:
        typer.echo("No changes; configuration is up to date.")

    return changed
