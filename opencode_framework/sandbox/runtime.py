"""Runtime helpers for launch and exec commands."""

import json
import os
import re
import socket
import stat
import subprocess
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Tuple

from dotenv import dotenv_values

from opencode_framework.agent.tool_source import TOOLS_DIR_ENV
from opencode_framework.config import get_local_home
from opencode_framework.generators.templates import SSH_AGENT_SOCKET_NAME
from opencode_framework.git_ops import get_repo_root, is_inside_git_tree

# Upper bound for the agent socket liveness probe; a stale socket fails
# fast with ECONNREFUSED, the timeout only guards a wedged agent.
_SSH_AGENT_PROBE_TIMEOUT = 2.0


class EnvError(Exception):
    """Base exception for environment loading errors with file/line context."""

    def __init__(
        self,
        message: str,
        file_path: Optional[Path] = None,
        line_num: Optional[int] = None,
    ):
        self.file_path = file_path
        self.line_num = line_num

        # Build full error message with context
        if file_path:
            prefix = str(file_path)
            if line_num:
                prefix += f":{line_num}"
            message = f"{prefix}: {message}"

        super().__init__(message)


class CircularReferenceError(EnvError):
    """Raised when circular references are detected in interpolation."""


class InterpolationError(EnvError):
    """Raised when interpolation fails."""


def validate_runtime_context(
    cwd: Path, config_dirname: str, repo_root: Optional[Path] = None
) -> Tuple[bool, str]:
    """Validate that the current directory is suitable for launch/exec.

    Checks:
    - Inside a Git working tree
    - At the repository root
    - <config_dirname>/ directory exists
    - <config_dirname>/devcontainer.json exists
    - <config_dirname>/.env exists
    - Framework repo path from .env still exists

    Args:
        cwd: directory launch was invoked from.
        config_dirname: name of the agent tool's config worktree directory
            (e.g. ".opencode", ".qwen" or ".dsh").
        repo_root: caller-verified repository root; when given, the git
            tree/root checks are skipped to avoid re-querying git.

    Returns:
        (True, "") on success
        (False, "error message") on failure
    """
    if repo_root is None:
        if not is_inside_git_tree(cwd):
            return False, "Current directory is not inside a Git working tree"

        repo_root = get_repo_root(cwd)
        if repo_root is None:
            return False, "Could not determine repository root"

        if repo_root != cwd.resolve():
            return (
                False,
                f"Current directory is not the repository root. Run from: {repo_root}",
            )

    config_dir = repo_root / config_dirname
    if not config_dir.is_dir():
        return (
            False,
            f"{config_dirname}/ directory does not exist. "
            "Run 'ocframework init' first.",
        )

    devcontainer_json = config_dir / "devcontainer.json"
    if not devcontainer_json.is_file():
        return (
            False,
            f"{config_dirname}/devcontainer.json does not exist. "
            "Run 'ocframework init' first.",
        )

    env_file = config_dir / ".env"
    if not env_file.is_file():
        return (
            False,
            f"{config_dirname}/.env does not exist. Run 'ocframework init' first.",
        )

    # Load base env to validate framework path
    try:
        base_env = dotenv_values(env_file, interpolate=True)
    except Exception as e:
        return False, f"Error reading {config_dirname}/.env: {e}"

    framework_path_str = base_env.get("OCF_LOCAL_FRAMEWORK_PATH")
    if not framework_path_str:
        return (
            False,
            f"OCF_LOCAL_FRAMEWORK_PATH not set in {config_dirname}/.env. "
            "Run 'ocframework init' again.",
        )

    framework_path = Path(framework_path_str)
    if not framework_path.exists():
        return False, (
            f"Framework repository no longer exists at: {framework_path_str}\n"
            "The framework must be reinstalled from a valid git clone:\n"
            "  pipx install -e <path-to-framework-git-clone>"
        )

    return True, ""


def load_env_with_overrides(
    base_env_path: Path,
    override_env_path: Optional[Path] = None,
    cli_env_vars: Optional[List[str]] = None,
    global_env_path: Optional[Path] = None,
    framework_env_path: Optional[Path] = None,
    warnings: Optional[List[str]] = None,
) -> Dict[str, str]:
    """Load environment with proper precedence and interpolation.

    Uses python-dotenv for parsing, then applies recursive interpolation
    across all sources together.

    Precedence (lowest to highest):
    1. Framework env file (``$XDG_CONFIG_HOME/ocframework/.env`` —
       machine-wide values shared by every harness; tool-source keys
       are dropped from this layer, the container never sees a source)
    2. Global env file of the tool (if provided, e.g., ~/.config/opencode/.env)
    3. Base .env file
    4. Override file (if provided)
    5. CLI environment variables

    Supports:
    - Comments (#)
    - Export statements (export KEY=VALUE)
    - Basic interpolation: $VAR and ${VAR}
    - Default values: ${VAR:-default}
    - Escaped characters and quoted values

    Args:
        base_env_path: Path to base .env file
        override_env_path: Optional override env file
        cli_env_vars: Optional list of KEY=VALUE strings from CLI
        global_env_path: Optional path to the tool's global env file
        framework_env_path: Optional path to the framework-wide env
            file (lowest priority)
        warnings: Optional list to collect warning messages

    Returns:
        Merged and interpolated environment dictionary

    Raises:
        EnvError: For any loading or parsing errors
        CircularReferenceError: For circular references
        FileNotFoundError: If specified files don't exist
    """
    merged_env: Dict[str, str] = {}

    # 0. Load the framework-wide env (lowest priority, best-effort).
    # Its tool-source keys are host-side machine preferences steering
    # clone resolution in the host commands (see agent.tool_source);
    # they never reach the container, so they are dropped here.
    if framework_env_path and framework_env_path.exists():
        try:
            framework_env_raw = dotenv_values(framework_env_path, interpolate=False)
            framework_env: Dict[str, str] = {
                k: v if v is not None else ""
                for k, v in framework_env_raw.items()
                if k != TOOLS_DIR_ENV
                and not (k.startswith("OCF_") and k.endswith("_SOURCE"))
            }
            merged_env.update(framework_env)
        except Exception as e:
            if warnings is not None:
                warnings.append(
                    f"Skipping framework env file {framework_env_path}: {e}"
                )

    # 0.5. Load global env (low priority, best-effort)
    if global_env_path and global_env_path.exists():
        try:
            global_env_raw = dotenv_values(global_env_path, interpolate=False)
            global_env: Dict[str, str] = {
                k: v if v is not None else "" for k, v in global_env_raw.items()
            }
            merged_env.update(global_env)
        except Exception as e:
            if warnings is not None:
                warnings.append(f"Skipping global env file {global_env_path}: {e}")

    # 1. Load base environment using python-dotenv (without interpolation first)
    if base_env_path.exists():
        try:
            # Load raw without interpolation
            base_env_raw = dotenv_values(base_env_path, interpolate=False)
            # Convert None to empty string (dotenv returns None for some cases)
            base_env: Dict[str, str] = {
                k: v if v is not None else "" for k, v in base_env_raw.items()
            }
            merged_env.update(base_env)
        except Exception as e:
            raise EnvError(
                f"Failed to parse env file: {e}", file_path=base_env_path
            ) from e

    # 2. Load override file if provided
    if override_env_path:
        if not override_env_path.exists():
            raise FileNotFoundError(f"Override env file not found: {override_env_path}")
        try:
            override_env_raw = dotenv_values(override_env_path, interpolate=False)
            override_env: Dict[str, str] = {
                k: v if v is not None else "" for k, v in override_env_raw.items()
            }
            merged_env.update(override_env)
        except Exception as e:
            raise EnvError(
                f"Failed to parse env file: {e}", file_path=override_env_path
            ) from e

    # 3. Parse CLI variables
    if cli_env_vars:
        try:
            cli_env = parse_cli_env_vars(cli_env_vars)
            merged_env.update(cli_env)
        except ValueError as e:
            raise EnvError(f"Invalid CLI environment variable: {e}") from e

    # 4. Apply recursive interpolation to merged environment
    # This handles both basic interpolation ($VAR, ${VAR}) and the
    # ${VAR:-default} syntax.
    try:
        final_env = apply_combined_interpolation(merged_env, max_depth=5)
    except CircularReferenceError:
        raise
    except Exception as e:
        raise InterpolationError(f"Interpolation failed: {e}") from e

    return final_env


def parse_cli_env_vars(env_vars: List[str]) -> Dict[str, str]:
    """Parse KEY=VALUE pairs from command line.

    Note: Shell variables like $HOME are already expanded by shell.

    Args:
        env_vars: List of KEY=VALUE strings

    Returns:
        Parsed dictionary

    Raises:
        ValueError: For invalid format
    """
    result = {}

    for i, env_var in enumerate(env_vars, 1):
        if "=" not in env_var:
            raise ValueError(f"Argument {i}: '{env_var}' - expected KEY=VALUE format")

        key, _, value = env_var.partition("=")
        key = key.strip()

        if not key:
            raise ValueError(f"Argument {i}: '{env_var}' - key cannot be empty")

        # Validate key format (alphanumeric + underscores)
        if not key.replace("_", "").isalnum():
            raise ValueError(
                f"Argument {i}: '{env_var}' - key must be alphanumeric with underscores"
            )

        result[key] = value

    return result


def apply_combined_interpolation(
    env: Dict[str, str],
    max_depth: int = 5,
) -> Dict[str, str]:
    """Apply combined interpolation for all variable reference styles.

    Handles:
    - $VAR and ${VAR} basic references
    - ${VAR:-default} with default values

    Works recursively across the merged environment to resolve transitive
    references and enforce depth limits with circular reference detection.

    Args:
        env: Environment dictionary to interpolate
        max_depth: Maximum recursion depth

    Returns:
        Fully interpolated dictionary

    Raises:
        CircularReferenceError: If circular refs detected
        InterpolationError: If max depth exceeded
    """
    result = env.copy()

    for depth in range(max_depth):
        changed = False
        unresolved = set()

        for key, value in list(result.items()):
            if not isinstance(value, str):
                continue

            # Check if has variable syntax ($VAR or ${VAR})
            if "$" not in value:
                continue

            unresolved.add(key)
            new_value = _expand_all_variables(value, result, key)

            if new_value != value:
                result[key] = new_value
                changed = True
                # If fully resolved, remove from unresolved
                if "$" not in new_value:
                    unresolved.discard(key)

        if not changed:
            break

        # Check for circular references
        if depth > 0 and unresolved:
            # Check if values are stuck (haven't changed from original)
            stuck = all(result[k] == env[k] for k in unresolved)
            if stuck:
                raise CircularReferenceError(
                    f"Circular references in: {', '.join(sorted(unresolved))}"
                )
    else:
        # Max depth reached
        remaining = [k for k, v in result.items() if isinstance(v, str) and "$" in v]
        if remaining:
            raise InterpolationError(
                f"Max depth {max_depth} exceeded. Unresolved: {', '.join(remaining)}"
            )

    return result


def _expand_all_variables(value: str, env: Dict[str, str], current_key: str) -> str:
    """Expand all variable reference styles: $VAR, ${VAR}, ${VAR:-default}.

    Args:
        value: String with potential patterns
        env: Environment dictionary
        current_key: Current key (to avoid self-reference)

    Returns:
        Expanded string
    """

    def replace_var(match: re.Match) -> str:
        # Handle ${...} style
        if match.group(1) is not None:
            expr = match.group(1)

            # Handle ${VAR:-default} syntax
            if ":-" in expr:
                var_name, default = expr.split(":-", 1)
                var_name = var_name.strip()

                # Avoid self-reference
                if var_name == current_key:
                    return default

                # Get value or use default
                val = env.get(var_name, "")
                return val if val else default
            else:
                # Handle simple ${VAR}
                var_name = expr.strip()

                # Avoid self-reference
                if var_name == current_key:
                    return match.group(0)  # Leave as-is

                # Get value (leave unresolved if not found, for next pass)
                return env.get(var_name, "")

        # Handle $VAR style (simple reference)
        elif match.group(2) is not None:
            var_name = match.group(2)

            # Avoid self-reference
            if var_name == current_key:
                return match.group(0)  # Leave as-is

            # Get value
            return env.get(var_name, "")

        return match.group(0)

    # Match: ${VAR}, ${VAR:-default}, or $VAR
    pattern = re.compile(r"\$\{([^}]+)\}|\$([A-Za-z_][A-Za-z0-9_]*)")
    return pattern.sub(replace_var, value)


def build_docker_env(
    base_env: Dict[str, str],
    docker_context: str,
) -> Dict[str, str]:
    """Build environment for Docker/compose subprocesses.

    Merges base_env with current process environment and sets DOCKER_CONTEXT.

    ``DOCKER_HOST`` is removed from the result so ``docker_context`` is
    the authoritative daemon endpoint selector: docker CLI precedence
    makes DOCKER_HOST override DOCKER_CONTEXT, and the sandbox-interior
    pinned value (the managed compose ``DOCKER_HOST`` entry pointing at
    the sandbox daemon socket) must never steer host-side
    devcontainer-build/inspect/compose clients — the host happens to
    have its own /var/run/docker.sock, so an unstripped value would
    silently hit the wrong daemon. The variable still reaches the
    container via compose interpolation and the launch ``--env``
    pass-through, which this env never feeds. Users targeting a
    non-default daemon must select it via a docker context
    (``--docker-context`` / ``docker context use``).

    ``SSH_AUTH_SOCK`` is removed as well: the host agent socket reaches
    the container only through the launch-time bind mount plus the
    managed ``--env SSH_AUTH_SOCK`` entry pointing at the mounted path,
    never as the raw host path. The compose/devcontainer subprocesses
    have no business talking to the host agent.

    Args:
        base_env: Environment variables from the config directory's .env
        docker_context: Docker context to use (e.g., "rootless")

    Returns:
        Complete environment dict for subprocess
    """
    result = dict(os.environ)
    result.update(base_env)
    result["DOCKER_CONTEXT"] = docker_context
    result.pop("DOCKER_HOST", None)
    result.pop("SSH_AUTH_SOCK", None)
    return result


def host_ssh_agent_dir(
    env: Optional[Mapping[str, str]] = None,
) -> Path:
    """Return the host directory holding the stable ssh-agent socket.

    The path is fixed per user, which is what lets the mount live as a
    managed compose line (``${OCF_SSH_AGENT_DIR}``) instead of a
    per-run ``--volume`` — launch adds nothing to ``docker compose
    run``. Resolution: the ``OCF_SSH_AGENT_DIR`` value from the launch
    environment (the ``.env`` key written at init, overridable via the
    env layer), else the default ``~/.ocframework/ssh-agent``.

    Args:
        env: Optional launch environment (``.env`` / ``-e`` / global).

    Returns:
        Absolute host directory path.
    """
    override = ""
    if env is not None:
        override = str(env.get("OCF_SSH_AGENT_DIR", "")).strip()
    if override:
        return Path(override)
    return get_local_home() / ".ocframework" / "ssh-agent"


def host_ssh_agent_socket(env: Optional[Mapping[str, str]] = None) -> Path:
    """Return the stable host ssh-agent socket path.

    The socket file name is fixed (``ssh-auth.sock``) inside
    ``host_ssh_agent_dir``; agents started via
    ``ssh-agent -a <this path>`` become available to a running sandbox
    without a restart.

    Args:
        env: Optional launch environment (see ``host_ssh_agent_dir``).

    Returns:
        Absolute host socket path.
    """
    return host_ssh_agent_dir(env) / SSH_AGENT_SOCKET_NAME


def ssh_agent_start_commands(socket_path: Path) -> List[str]:
    """Build the idempotent ssh-agent start script printed to users.

    Three lines (POSIX, bash/zsh safe):

    1. export the stable socket path
    2. reuse a live agent; only when ``ssh-add -l`` cannot connect
       (exit code 2 — no socket or a stale one) remove the socket
       file and start a fresh agent — the ``eval`` also exports
       ``SSH_AGENT_PID`` (exit codes 0/1 mean an agent is listening,
       even an empty one, so a second start never collides with the
       existing socket)
    3. load keys — the only interactive step (passphrase prompt once
       per agent)

    Shell profiles want lines 1-2 only: the agent is ensured in every
    new shell without prompting.

    Args:
        socket_path: Stable host ssh-agent socket path.

    Returns:
        The three script lines.
    """
    return [
        f"export SSH_AUTH_SOCK={socket_path}",
        "ssh-add -l >/dev/null 2>&1; [ $? -eq 2 ] && "
        'eval "$(rm -f "$SSH_AUTH_SOCK"; ssh-agent -a "$SSH_AUTH_SOCK")"',
        "ssh-add",
    ]


def is_live_ssh_agent_socket(path: Path) -> bool:
    """Report whether ``path`` is a Unix socket accepting connections.

    Validates end to end: the path must exist, be a socket
    (``S_ISSOCK``) and accept a connection (a stale socket file left by
    a crashed agent fails with ECONNREFUSED). The probe socket is
    closed before returning.

    Args:
        path: Candidate socket path.

    Returns:
        True when a live agent can be reached at ``path``.
    """
    try:
        sock_stat = path.stat()
    except OSError:
        return False
    if not stat.S_ISSOCK(sock_stat.st_mode):
        return False
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(_SSH_AGENT_PROBE_TIMEOUT)
    try:
        probe.connect(str(path))
    except OSError:
        return False
    finally:
        probe.close()
    return True


def prepare_ssh_agent_dir(agent_dir: Path) -> bool:
    """Create the framework-owned agent directory and clear stale sockets.

    Creates ``agent_dir`` with mode ``0700`` (parents included) so
    ``ssh-agent -a <dir>/ssh-auth.sock`` has a home. A leftover socket
    file that no longer accepts connections (agent killed, not
    unlinked) is removed so the next ``ssh-agent -a`` does not fail
    with ``Address already in use``; live sockets and non-socket files
    are never touched.

    Args:
        agent_dir: Framework-owned host directory.

    Returns:
        True when the directory exists and is usable, False when it
        could not be created (caller: fail-open, no mount).
    """
    try:
        agent_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError:
        return False
    socket_path = agent_dir / SSH_AGENT_SOCKET_NAME
    try:
        sock_stat = socket_path.lstat()
    except OSError:
        return True
    if not stat.S_ISSOCK(sock_stat.st_mode):
        return True
    if is_live_ssh_agent_socket(socket_path):
        return True
    try:
        socket_path.unlink()
    except OSError:
        pass
    return True


def detect_daemon_rootless(subprocess_env: Dict[str, str]) -> Optional[bool]:
    """Detect whether the outer Docker daemon runs in rootless mode.

    Queries ``docker info`` (honoring ``DOCKER_CONTEXT`` from the given
    environment, so launch-time context overrides are respected) and inspects
    the daemon's ``SecurityOptions`` for the ``rootless`` entry.

    Used by the docker-feature caps-mode logic: rootless outer daemon →
    caps mode with ``REMOTE_USER=root``; rootful → standard mode with
    ``REMOTE_USER=vscode``.

    Args:
        subprocess_env: Environment for the docker subprocess (must contain
            the docker CLI on PATH; ``DOCKER_CONTEXT`` is honored when set).

    Returns:
        True when the daemon is rootless, False when rootful, None when the
        probe fails (docker missing, non-zero exit, timeout, unparseable
        output) — callers must treat None as "unknown" and handle per
        contract (hard error at init/reconfigure with docker feature,
        fail-open warning at launch).
    """
    cmd = ["docker"]
    docker_context = subprocess_env.get("DOCKER_CONTEXT", "").strip()
    if docker_context:
        cmd += ["--context", docker_context]
    cmd += ["info", "--format", "{{json .SecurityOptions}}"]

    try:
        proc = subprocess.run(
            cmd,
            env=subprocess_env,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None

    if proc.returncode != 0:
        return None

    try:
        security_options = json.loads(proc.stdout)
    except (json.JSONDecodeError, TypeError):
        return None

    if not isinstance(security_options, list):
        return None

    # Moby renders SecurityOptions as "name=..." strings (e.g.
    # "name=seccomp,profile=builtin", "name=rootless"); other CLIs may
    # emit bare entries ("rootless"). Accept both shapes.
    for option in security_options:
        if not isinstance(option, str):
            continue
        normalized = option.strip()
        if normalized == "rootless" or normalized.startswith("name=rootless"):
            return True
    return False


def get_image_id_path(opencode_dir: Path) -> Path:
    """Return path to image ID file."""
    return opencode_dir / "runtime_data" / ".image_id"


def load_image_id(opencode_dir: Path) -> Optional[str]:
    """Load persisted image ID from runtime_data.

    Returns:
        Image ID string if file exists, None otherwise.
    """
    image_id_path = get_image_id_path(opencode_dir)
    if image_id_path.exists():
        return image_id_path.read_text().strip()
    return None


def save_image_id(opencode_dir: Path, image_id: str) -> None:
    """Persist image ID to runtime_data.

    Ensures runtime_data directory exists.
    """
    image_id_path = get_image_id_path(opencode_dir)
    image_id_path.parent.mkdir(parents=True, exist_ok=True)
    image_id_path.write_text(image_id)


def remove_image_id(opencode_dir: Path) -> bool:
    """Delete the persisted image ID file if it exists.

    Returns:
        True if the file existed and was removed, False if it was already absent.
    """
    image_id_path = get_image_id_path(opencode_dir)
    if image_id_path.exists():
        image_id_path.unlink()
        return True
    return False
