"""CLI entrypoint for ocframework."""

import io
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path
from typing import IO, Any, Dict, List, NoReturn, Optional, Tuple

import typer
from dotenv import dotenv_values

from opencode_framework import __version__
from opencode_framework.agent.discovery import (
    AGENT_TOOL_KEY,
    ConfigLocation,
    discover_configs,
)
from opencode_framework.agent.layers import (
    discover_global_layer,
    expected_global_auth_path,
    expected_global_env_path,
    expected_global_path,
)
from opencode_framework.agent.registry import (
    DEFAULT_TOOL,
    DSH_FREEHAND_TOOL_SPEC,
    OPENCODE_TOOL_SPEC,
    QWEN_TOOL_SPEC,
    SUPPORTED_TOOLS,
    ToolSpec,
    managed_volume_name,
)
from opencode_framework.agent.template import (
    ACTION_ADDED,
    ACTION_FAST_FORWARD,
    ACTION_HELD,
    ACTION_MERGED,
    ACTION_REMOVED,
    TEMPLATE_LOCK_NAME,
    SyncReport,
    has_project_template,
    materialize,
    read_template_lock,
    sync,
    template_staleness,
)
from opencode_framework.agent.tool_source import (
    resolve_source,
    tool_source_env_name,
    update_source,
)
from opencode_framework.config import (
    discover_global_settings,
    framework_env_path,
    framework_env_values,
    host_ssh_dir_path,
)
from opencode_framework.exceptions import PortAllocationError
from opencode_framework.generators.documentation import DocumentationGenerator
from opencode_framework.generators.orchestrator import GenerationOrchestrator
from opencode_framework.generators.templates import (
    SSH_AGENT_MOUNT_LINE,
    SSH_AGENT_SOCK_ENV_LINE,
    SSH_AGENT_SOCKET_NAME,
    SSH_MOUNT_LINE,
)
from opencode_framework.git_ops import (
    get_current_branch,
    get_repo_root,
    is_worktree,
    list_worktrees,
    remove_worktree,
    setup_config_worktree,
    uncommitted_changes,
)
from opencode_framework.preflight import run_preflight_checks
from opencode_framework.sandbox.compose import ComposeGenerator
from opencode_framework.sandbox.devcontainer import (
    DEVCONTAINER_LOCK_FILENAME,
    DevcontainerGenerator,
)
from opencode_framework.sandbox.features import is_interactive, update_features
from opencode_framework.sandbox.net import (
    SERVER_HOST_PORT_MAX,
    SERVER_HOST_PORT_MIN,
    find_free_port,
    find_taken_ports,
)
from opencode_framework.sandbox.runtime import (
    EnvError,
    build_docker_env,
    detect_daemon_rootless,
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
from opencode_framework.sandbox.watchdog import ContainerExitWatchdog
from opencode_framework.wizard import resolve_tool_or_exit, run_wizard

app = typer.Typer(
    name="ocframework",
    help="Framework for attaching AI coding agents to existing projects safely",
    add_completion=False,
    no_args_is_help=False,
)


def _print_version_info() -> None:
    """Print version information including global settings detection."""
    settings = discover_global_settings()

    typer.echo(f"ocframework version: {__version__}")

    framework_path = settings.framework_repo_path
    if framework_path:
        typer.echo(f"framework repo path: {framework_path}")
    else:
        typer.secho("framework repo path: not found", fg=typer.colors.RED)

    opencode_layer = discover_global_layer(OPENCODE_TOOL_SPEC)
    typer.echo(f"global config found: {opencode_layer.global_found}")
    if opencode_layer.global_found:
        typer.echo(f"global config path: {opencode_layer.global_path}")
    else:
        expected_config = expected_global_path(OPENCODE_TOOL_SPEC)
        typer.echo(f"expected global config path: {expected_config}")
    typer.echo(f"global auth.json found: {opencode_layer.auth_found}")
    if opencode_layer.auth_found:
        typer.echo(f"global auth.json path: {opencode_layer.auth_path}")
    else:
        expected_auth = expected_global_auth_path(OPENCODE_TOOL_SPEC)
        typer.echo(f"expected global auth.json path: {expected_auth}")

    qwen_layer = discover_global_layer(QWEN_TOOL_SPEC)
    typer.echo(f"qwen global settings found: {qwen_layer.global_found}")
    if qwen_layer.global_found:
        typer.echo(f"qwen global settings path: {qwen_layer.global_path}")
    else:
        expected_qwen_path = expected_global_path(QWEN_TOOL_SPEC)
        typer.echo(f"expected qwen global settings path: {expected_qwen_path}")

    dsh_layer = discover_global_layer(DSH_FREEHAND_TOOL_SPEC)
    typer.echo(f"dsh-freehand global settings found: {dsh_layer.global_found}")
    if dsh_layer.global_found:
        typer.echo(f"dsh-freehand global settings path: {dsh_layer.global_path}")
    else:
        expected_dsh_path = expected_global_path(DSH_FREEHAND_TOOL_SPEC)
        typer.echo(f"expected dsh-freehand global settings path: {expected_dsh_path}")
    typer.echo(f"dsh-freehand credentials found: {dsh_layer.auth_found}")
    if dsh_layer.auth_found:
        typer.echo(f"dsh-freehand credentials path: {dsh_layer.auth_path}")
    else:
        expected_dsh_auth = expected_global_auth_path(DSH_FREEHAND_TOOL_SPEC)
        typer.echo(f"expected dsh-freehand credentials path: {expected_dsh_auth}")


def _machine_default_tool(
    warnings: Optional[List[str]] = None,
) -> Optional[str]:
    """Read the machine-default agent tool from the framework env file.

    ``OCF_AGENT_TOOL`` in ``~/.config/ocframework/.env`` selects the
    tool used when neither ``--tool`` nor a CLI env override names one
    (init's prompt default and the launch target when several valid
    harnesses exist). An unsupported name is a YELLOW warning and no
    default — a machine-wide preference must never hard-fail a launch.

    Args:
        warnings: Optional list collecting notes (file read issues,
            unsupported tool names).

    Returns:
        The validated tool name, or None when absent/invalid.
    """
    notes: List[str] = []
    value = (framework_env_values(warnings=notes).get(AGENT_TOOL_KEY) or "").strip()
    for note in notes:
        if warnings is not None:
            warnings.append(note)
    if not value:
        return None
    if value not in SUPPORTED_TOOLS:
        if warnings is not None:
            warnings.append(
                f"{AGENT_TOOL_KEY}={value!r} from the framework env file is "
                f"not a supported tool (choose one of: "
                f"{', '.join(sorted(SUPPORTED_TOOLS))}); ignoring it"
            )
        return None
    return value


def _tool_source_env() -> Tuple[Dict[str, str], List[str]]:
    """Build the env mapping for host-side tool-source resolution.

    The framework env file's values (``OCF_TOOLS_DIR``,
    ``OCF_<TOOL>_SOURCE``) provide machine-wide defaults; the process
    environment wins over them, so a one-off
    ``OCF_TOOLS_DIR=... ocframework launch`` overrides the persistent
    file.

    Returns:
        (merged env mapping, notes from the file read).
    """
    notes: List[str] = []
    merged: Dict[str, str] = framework_env_values(warnings=notes)
    merged.update(os.environ)  # process env wins over the file
    return merged, notes


def _peek_env_agent_tool(
    env_file: Optional[Path] = None,
    env_vars: Optional[List[str]] = None,
) -> str:
    """Peek at OCF_AGENT_TOOL from CLI env overrides only.

    Sources are consulted in the precedence the launcher merges them
    (highest first): CLI variables, override file. The config directory's
    .env is deliberately not consulted — launch selects the directory via
    discovery, which cross-checks OCF_AGENT_TOOL against the directory
    itself. Parse failures are tolerated here; the real loader reports
    them later.

    Args:
        env_file: override file from --env-file, when given.
        env_vars: KEY=VALUE strings from -e/--env, when given.

    Returns:
        The first non-empty OCF_AGENT_TOOL value, or "" when absent
        from both sources.
    """
    if env_vars:
        try:
            cli_env = parse_cli_env_vars(env_vars)
        except ValueError:
            cli_env = {}  # reported later by load_env_with_overrides
        value = (cli_env.get(AGENT_TOOL_KEY) or "").strip()
        if value:
            return value

    if env_file is None or not env_file.exists():
        return ""
    try:
        parsed = dotenv_values(env_file, interpolate=False)
    except Exception:
        return ""  # reported later by load_env_with_overrides
    return (parsed.get(AGENT_TOOL_KEY) or "").strip()


def _describe_env_mismatch(loc: ConfigLocation) -> str:
    """One-line explanation of a config directory contradicted by its .env."""
    if loc.env_tool:
        return (
            f"{loc.spec.config_dirname}/.env sets "
            f"{AGENT_TOOL_KEY}={loc.env_tool!r}, but "
            f"{loc.spec.config_dirname}/ is the {loc.spec.name} config directory"
        )
    return (
        f"{loc.spec.config_dirname}/.env does not set {AGENT_TOOL_KEY}, but "
        f"{loc.spec.config_dirname}/ is the {loc.spec.name} config directory"
    )


def _no_such_config_exit(repo_root: Path, spec: ToolSpec) -> NoReturn:
    """Exit when the requested tool has no usable config directory here."""
    if (repo_root / spec.config_dirname).is_dir():
        typer.secho(
            f"Error: {spec.config_dirname}/ exists but is not a framework "
            "config directory (missing .env).",
            fg=typer.colors.RED,
            err=True,
        )
    else:
        typer.secho(
            f"Error: no {spec.config_dirname}/ framework config directory "
            f"for tool '{spec.name}' in this repository.",
            fg=typer.colors.RED,
            err=True,
        )
    typer.secho(
        f"Remediation: run 'ocframework init --tool {spec.name}' "
        "(add --force if the directory already exists).",
        fg=typer.colors.YELLOW,
        err=True,
    )
    raise typer.Exit(1)


def _invalid_config_exit(loc: ConfigLocation) -> NoReturn:
    """Exit on a legacy/hand-edited config; no silent migration."""
    typer.secho(f"Error: {_describe_env_mismatch(loc)}.", fg=typer.colors.RED, err=True)
    typer.secho(
        f"Remediation: run 'ocframework init --force --tool {loc.spec.name}' "
        "to regenerate the configuration.",
        fg=typer.colors.YELLOW,
        err=True,
    )
    raise typer.Exit(1)


def _require_location(
    repo_root: Path,
    locations: List[ConfigLocation],
    spec: ToolSpec,
) -> ConfigLocation:
    """Return the discovered location for spec, exiting when unusable."""
    loc = next((item for item in locations if item.spec.name == spec.name), None)
    if loc is None:
        _no_such_config_exit(repo_root, spec)
    if not loc.valid:
        _invalid_config_exit(loc)
    return loc


def _select_launch_target(
    repo_root: Path,
    tool: Optional[str],
    env_file: Optional[Path],
    env_vars: Optional[List[str]],
    same: bool = False,
) -> Tuple[Path, ToolSpec]:
    """Select the config worktree and ToolSpec to launch.

    Precedence: the --tool option wins; otherwise an OCF_AGENT_TOOL
    override from -e/--env or --env-file; otherwise the machine-default
    tool from the framework env file (``~/.config/ocframework/.env``,
    selected only when a valid harness for it exists in this project);
    otherwise the single valid config directory is auto-selected
    (prompted when several exist). Config directories whose .env
    contradicts the tool their name implies are never launched; they
    get a re-init remediation instead.

    Args:
        repo_root: project repository root.
        tool: --tool option value, when given.
        env_file: override file from --env-file, when given.
        env_vars: KEY=VALUE strings from -e/--env, when given.
        same: Force the non-interactive behavior even on a TTY (the
            ``reconfigure --same`` mode): with several valid configs the
            selection prompt is replaced by the hard --tool error.

    Returns:
        (config_dir, spec) of the selected config worktree.

    Raises:
        typer.Exit: when no usable config directory matches the request.
    """
    locations = discover_configs(repo_root)
    env_override = _peek_env_agent_tool(env_file, env_vars)

    requested: Optional[ToolSpec] = None
    if tool is not None:
        requested = resolve_tool_or_exit(tool)
    elif env_override:
        requested = resolve_tool_or_exit(
            env_override,
            hint=f"Fix {AGENT_TOOL_KEY} in -e/--env or the --env-file override.",
        )

    if requested is not None:
        loc = _require_location(repo_root, locations, requested)
        if tool is not None and env_override and env_override != requested.name:
            typer.secho(
                f"Warning: {AGENT_TOOL_KEY}={env_override!r} from -e/--env or "
                f"--env-file overrides the selected tool '{requested.name}' "
                "inside the container environment.",
                fg=typer.colors.YELLOW,
            )
        typer.echo(f"Using {requested.name} config at {requested.config_dirname}/")
        return loc.config_dir, requested

    valid = [loc for loc in locations if loc.valid]
    invalid = [loc for loc in locations if not loc.valid]

    # Machine-default tool (framework env file): below explicit --tool
    # and CLI env overrides, above auto-detection. Selected only when a
    # valid harness for that tool exists; otherwise the selection falls
    # through silently (the machine file applies to every project, most
    # of which carry only a subset of the tools).
    machine_warnings: List[str] = []
    machine_tool = _machine_default_tool(warnings=machine_warnings)
    for note in machine_warnings:
        typer.secho(f"Warning: {note}", fg=typer.colors.YELLOW, err=True)
    if machine_tool is not None:
        machine_loc = next(
            (loc for loc in valid if loc.spec.name == machine_tool), None
        )
        if machine_loc is not None:
            spec = machine_loc.spec
            typer.echo(
                f"Using {spec.name} config at {spec.config_dirname}/ (machine default)"
            )
            return machine_loc.config_dir, spec

    if len(valid) == 1:
        loc = valid[0]
        typer.echo(f"Using {loc.spec.name} config at {loc.spec.config_dirname}/")
        return loc.config_dir, loc.spec

    if valid:
        if not is_interactive() or same:
            typer.secho(
                "Error: multiple framework config directories found: "
                + ", ".join(loc.spec.config_dirname for loc in valid),
                fg=typer.colors.RED,
                err=True,
            )
            typer.secho(
                "Remediation: pass --tool (opencode | qwen | dsh-freehand) "
                "to choose one.",
                fg=typer.colors.YELLOW,
                err=True,
            )
            raise typer.Exit(1)
        typer.echo("Multiple framework config directories found:")
        for loc in valid:
            branch = get_current_branch(cwd=loc.config_dir)
            suffix = f" ({branch})" if branch else ""
            typer.echo(f"  {loc.spec.name} — {loc.spec.config_dirname}/{suffix}")
        name = typer.prompt(
            "Agent tool to launch", default=valid[0].spec.name, type=str
        )
        spec = resolve_tool_or_exit(name, hint="Choose one of the listed tools.")
        loc = _require_location(repo_root, locations, spec)
        typer.echo(f"Using {spec.name} config at {spec.config_dirname}/")
        return loc.config_dir, spec

    if invalid:
        if len(invalid) == 1:
            _invalid_config_exit(invalid[0])
        for loc in invalid:
            typer.secho(
                f"Error: {_describe_env_mismatch(loc)}.",
                fg=typer.colors.RED,
                err=True,
            )
        typer.secho(
            "Remediation: run 'ocframework init --force --tool <tool>' to "
            "regenerate a config directory.",
            fg=typer.colors.YELLOW,
            err=True,
        )
        raise typer.Exit(1)

    unqualified = sorted(
        spec.config_dirname
        for spec in SUPPORTED_TOOLS.values()
        if (repo_root / spec.config_dirname).is_dir()
    )
    if unqualified:
        for dirname in unqualified:
            typer.secho(
                f"Error: {dirname}/ exists but is not a framework config "
                "directory (missing .env).",
                fg=typer.colors.RED,
                err=True,
            )
        typer.secho(
            "Remediation: run 'ocframework init --force' to generate the missing .env.",
            fg=typer.colors.YELLOW,
            err=True,
        )
        raise typer.Exit(1)

    searched = ", ".join(
        spec.config_dirname
        for spec in sorted(SUPPORTED_TOOLS.values(), key=lambda s: s.name)
    )
    typer.secho(
        f"Error: no framework config directory found in this repository "
        f"(searched {searched}).",
        fg=typer.colors.RED,
        err=True,
    )
    typer.secho(
        "Remediation: run 'ocframework init' to create one.",
        fg=typer.colors.YELLOW,
        err=True,
    )
    raise typer.Exit(1)


def _materialize_project_layer(spec: ToolSpec, config_dir: Path) -> None:
    """Materialize the project template into a freshly generated worktree.

    Silent no-op when the tool ships no project template or the source
    repo is unknown; otherwise prints the per-file outcome. Missing
    template files are written (only-if-missing); existing files are
    never touched. The lock is written when the worktree matches the
    current template exactly.

    Args:
        spec: ToolSpec of the tool being initialized.
        config_dir: Freshly generated config worktree directory.

    Raises:
        typer.Exit: When an external tool's source cannot be resolved
            (init must produce a complete harness).
    """
    source_repo = _require_template_source(spec, allow_clone=True, command="init")
    if source_repo is None:
        return
    report = materialize(source_repo, spec, config_dir)
    typer.echo(f"Project template for {spec.name}:")
    _echo_sync_report(report)
    if any(
        warning.startswith("some project files differ") for warning in report.warnings
    ):
        typer.secho(
            "Remediation: run 'ocframework reconfigure' to merge the differing files.",
            fg=typer.colors.YELLOW,
        )


def _require_clean_config(
    config_dir: Path,
    spec: ToolSpec,
    repo_root: Path,
    allow_dirty: bool,
) -> None:
    """Refuse to launch a config worktree with uncommitted changes.

    The check applies only when config_dir is a registered worktree of
    this repository (per ``git worktree list``); a non-worktree config
    directory or a failed listing skips it (fail-open). With
    ``allow_dirty`` a dirty worktree only draws a warning.

    Args:
        config_dir: Selected config worktree directory.
        spec: ToolSpec of the selected tool.
        repo_root: Project repository root.
        allow_dirty: Skip the hard error and warn instead.

    Raises:
        typer.Exit: When the worktree is dirty and allow_dirty is False.
    """
    registered = {path.resolve() for path in list_worktrees(repo_root)}
    if config_dir.resolve() not in registered:
        return
    changes = uncommitted_changes(config_dir)
    if not changes:
        return
    if allow_dirty:
        typer.secho(
            f"Warning: launching with uncommitted changes in "
            f"{spec.config_dirname}/ ({len(changes)} file(s)).",
            fg=typer.colors.YELLOW,
        )
        return
    typer.secho(
        f"Error: uncommitted changes in {spec.config_dirname}/ (config worktree):",
        fg=typer.colors.RED,
        err=True,
    )
    shown = changes[:20]
    for line in shown:
        typer.secho(f"  {line}", fg=typer.colors.RED, err=True)
    hidden = len(changes) - len(shown)
    if hidden > 0:
        typer.secho(f"  ... and {hidden} more", fg=typer.colors.RED, err=True)
    typer.secho(
        f"Remediation: commit, stash or discard them in {spec.config_dirname}/ "
        "(any convenient way) and re-run launch — or pass --allow-dirty "
        "to launch anyway.",
        fg=typer.colors.YELLOW,
        err=True,
    )
    # Porcelain lines are "XY <path>"; the lock's path part marks the
    # build-written pin file, which deserves its own explanation.
    if any(line[3:] == DEVCONTAINER_LOCK_FILENAME for line in changes):
        typer.secho(
            "Note: devcontainer-lock.json pins the feature digests and is "
            "(re)written by the devcontainer CLI during builds — a change "
            "here typically follows 'launch --force' or a rebuild. Commit "
            "it to keep the fresh pins, or 'git checkout -- "
            f"{spec.config_dirname}/{DEVCONTAINER_LOCK_FILENAME}' to "
            "restore the previous ones.",
            fg=typer.colors.YELLOW,
            err=True,
        )
    raise typer.Exit(1)


def _framework_repo_path() -> Optional[Path]:
    """Resolve the framework repository root (None when unknown)."""
    repo = discover_global_settings().framework_repo_path
    return Path(repo) if repo else None


def _template_source_repo(
    spec: ToolSpec,
    allow_clone: bool = True,
) -> Tuple[Optional[Path], List[str]]:
    """Resolve the repository a tool's project template comes from.

    Builtin profiles use the framework repo; external flavors resolve
    their tool-repo clone (env override → managed clone → auto-clone
    when ``allow_clone``, which only init/reconfigure pass).

    Args:
        spec: ToolSpec of the selected tool.
        allow_clone: Auto-clone a missing managed clone (network!).

    Returns:
        (source repo path or None, notes to surface as warnings).
    """
    if spec.content_source is None:
        return _framework_repo_path(), []
    env, file_notes = _tool_source_env()
    source_repo, notes = resolve_source(spec, env=env, allow_clone=allow_clone)
    return source_repo, file_notes + notes


def _echo_source_notes(notes: List[str]) -> None:
    """Surface tool-source notes as YELLOW warnings."""
    for note in notes:
        typer.secho(f"Warning: {note}", fg=typer.colors.YELLOW, err=True)


def _require_template_source(
    spec: ToolSpec,
    allow_clone: bool,
    command: str,
) -> Optional[Path]:
    """Resolve the template source or exit with a hard error.

    Builtin profiles keep the legacy fail-soft contract: an unknown
    framework repo (or a tool without a template) is a silent no-op —
    the framework repo is ambient state, not something the harness
    owns. External flavors are strict: their project layer is
    mandatory, so an unresolvable tool source is a hard error with a
    remediation.

    Args:
        spec: ToolSpec of the selected tool.
        allow_clone: Auto-clone a missing managed clone.
        command: Command name for the remediation text.

    Returns:
        Source repository path, or None when the tool ships no
        template from this source (the caller treats that as a no-op).

    Raises:
        typer.Exit: When an external tool's source cannot be resolved.
    """
    if spec.content_source is None:
        framework_repo = _framework_repo_path()
        if framework_repo is None:
            return None
        if not has_project_template(framework_repo, spec):
            return None
        return framework_repo
    source_repo, notes = _template_source_repo(spec, allow_clone=allow_clone)
    if source_repo is None:
        for note in notes:
            typer.secho(f"Error: {note}", fg=typer.colors.RED, err=True)
        typer.secho(
            "Remediation: clone the tool repository (or point "
            f"{tool_source_env_name(spec.name)} at an existing clone) and "
            f"re-run 'ocframework {command}'.",
            fg=typer.colors.YELLOW,
            err=True,
        )
        raise typer.Exit(1)
    _echo_source_notes(notes)
    if not has_project_template(source_repo, spec):
        return None
    return source_repo


def _sandbox_drift_files(
    config_dir: Path,
    spec: ToolSpec,
    repo_root: Path,
) -> List[str]:
    """List harness files a reconcile would change (shadow run).

    Runs the same non-interactive reconcile ``reconfigure --same``
    takes (features detected from the files themselves, no prompts) on
    a temporary copy of docker-compose.yaml, devcontainer.json and
    .env, then reports which files ended up differing. User edits
    survive reconciliation by design, so they never light up — only
    what ``reconfigure`` would actually change does. The daemon mode
    for the shadow is detected from the compose security block (no
    daemon probing in a read-only command).

    Args:
        config_dir: Selected config worktree directory.
        spec: ToolSpec of the selected tool.
        repo_root: Project repository root.

    Returns:
        Names of managed files that would change; empty when the
        harness is reconcile-clean.
    """
    managed = ("docker-compose.yaml", "devcontainer.json", ".env")
    present = [name for name in managed if (config_dir / name).is_file()]
    if not present:
        return []
    try:
        compose_text = (config_dir / "docker-compose.yaml").read_text()
    except OSError:
        compose_text = ""
    docker_caps = "      - SYS_ADMIN" in compose_text
    with tempfile.TemporaryDirectory() as tmp:
        shadow = Path(tmp) / config_dir.name
        shadow.mkdir()
        for name in present:
            shutil.copy(config_dir / name, shadow / name)
        # update_features is the full reconcile (devcontainer, compose,
        # .env); on the shadow copy its console output is meaningless,
        # so both streams are captured and dropped.
        captured_out = io.StringIO()
        captured_err = io.StringIO()
        with redirect_stdout(captured_out), redirect_stderr(captured_err):
            update_features(
                shadow,
                repo_root.name,
                spec.name,
                docker_caps=docker_caps,
                same=True,
            )
        return [
            name
            for name in present
            if (shadow / name).read_text() != (config_dir / name).read_text()
        ]


def _echo_template_drift(config_dir: Path, spec: ToolSpec) -> None:
    """Preview the project-template merge read-only (diff section).

    The same three-way merge ``reconfigure`` would apply (current
    template vs the locked template commit vs the config worktree),
    per-file; nothing is written. The source repo is resolved without
    cloning: a missing source downgrades the section to a note
    instead of an error (diff is read-only).
    """
    source_repo, notes = _template_source_repo(spec, allow_clone=False)
    if source_repo is None:
        _echo_source_notes(notes)
        if spec.content_source is None:
            typer.echo(
                f"Framework repo unknown; template drift for {spec.name} not computed."
            )
        else:
            typer.echo(
                f"Tool '{spec.name}' source not resolved locally; template "
                "drift not computed (reconfigure resolves it)."
            )
        return
    if not has_project_template(source_repo, spec):
        typer.echo(f"Tool '{spec.name}' ships no project template; nothing to diff.")
        return
    _echo_source_notes(notes)
    report = sync(source_repo, spec, config_dir, apply=False)
    typer.echo(f"Project template drift for {spec.config_dirname}/ (read-only):")
    _echo_sync_report(report)


def _echo_sandbox_drift(config_dir: Path, spec: ToolSpec, repo_root: Path) -> None:
    """Preview the sandbox-harness reconcile drift (diff section)."""
    drift_files = _sandbox_drift_files(config_dir, spec, repo_root)
    typer.echo(f"Sandbox harness drift for {spec.config_dirname}/ (read-only):")
    if not drift_files:
        typer.echo("  up to date — 'ocframework reconfigure' would change nothing.")
        return
    for name in drift_files:
        typer.secho(
            f"  {name}: would change on 'ocframework reconfigure' "
            "(managed lines refreshed; your edits survive)",
            fg=typer.colors.YELLOW,
        )


def _echo_sync_report(report: SyncReport) -> None:
    """Print one template sync/drift report to the console.

    Green for content-changing outcomes, yellow for user-zone keeps,
    red for held files; warnings go to stderr in yellow.

    Args:
        report: SyncReport from materialize/sync.
    """
    colors = {
        ACTION_ADDED: typer.colors.GREEN,
        ACTION_FAST_FORWARD: typer.colors.GREEN,
        ACTION_MERGED: typer.colors.GREEN,
        ACTION_REMOVED: typer.colors.GREEN,
        ACTION_HELD: typer.colors.RED,
    }
    for entry in report.files:
        line = f"  {entry.relpath}: {entry.action}"
        if entry.detail:
            line += f" ({entry.detail})"
        typer.secho(line, fg=colors.get(entry.action, typer.colors.WHITE))
    for warning in report.warnings:
        typer.secho(f"Warning: {warning}", fg=typer.colors.YELLOW, err=True)


def _sync_project_layer(config_dir: Path, spec: ToolSpec) -> None:
    """Merge the current project template into a config worktree.

    Silent no-op when the tool ships no project template or the source
    repo is unknown; otherwise prints the per-file outcome and a
    commit hint when content changed. Never commits: the user reviews
    and commits the worktree changes themselves. External tools fetch
    their framework-managed source clone first (an override source is
    read-only and never fetched).

    Args:
        config_dir: Selected config worktree directory.
        spec: ToolSpec of the selected tool.

    Raises:
        typer.Exit: When an external tool's source cannot be resolved
            (reconfigure is the update path and must fail loudly).
    """
    if spec.content_source is not None:
        env, file_notes = _tool_source_env()
        new_head, notes = update_source(spec, env=env)
        _echo_source_notes(file_notes + notes)
        if new_head is not None:
            typer.echo(f"Updated the {spec.name} tool source to {new_head[:12]}.")
    source_repo = _require_template_source(
        spec, allow_clone=True, command="reconfigure"
    )
    if source_repo is None:
        return
    typer.echo(f"Syncing project template into {spec.config_dirname}/...")
    report = sync(source_repo, spec, config_dir, apply=True)
    typer.echo(f"Project template for {spec.name}:")
    _echo_sync_report(report)
    if report.changed:
        typer.echo(
            f"Commit when reviewed, e.g.: git -C {spec.config_dirname} add -A "
            f"&& git -C {spec.config_dirname} commit -m "
            f"'ocframework: template {spec.name} sync'"
        )


def _validate_project_layer(config_dir: Path, spec: ToolSpec) -> None:
    """Refuse to launch when the mandatory project layer is missing.

    Builtin profiles apply the check when their framework template is
    known to exist; external flavors always apply it (the spec itself
    declares the content). A harness initialized before the template
    mechanism exists draws a reconfigure remediation instead of
    launching without the layer.

    Args:
        config_dir: Selected config worktree directory.
        spec: ToolSpec of the selected tool.

    Raises:
        typer.Exit: When the project layer lock is absent.
    """
    if spec.content_source is None:
        framework_repo = _framework_repo_path()
        if framework_repo is None or not has_project_template(framework_repo, spec):
            return
    if read_template_lock(config_dir) is not None:
        return
    typer.secho(
        f"Error: {spec.config_dirname}/ has no project layer "
        f"('{TEMPLATE_LOCK_NAME}' missing).",
        fg=typer.colors.RED,
        err=True,
    )
    typer.secho(
        "Remediation: run 'ocframework reconfigure' to materialize and "
        "sync the project layer.",
        fg=typer.colors.YELLOW,
        err=True,
    )
    raise typer.Exit(1)


def _warn_stale_project_template(config_dir: Path, spec: ToolSpec) -> None:
    """Warn when the source's template moved past the project lock.

    Purely informational (fail-open, YELLOW): merging is the user's
    call and ``reconfigure`` performs it. Silent when the tool ships no
    template, the source repo is unavailable (launch never clones; a
    missing source draws its own note), the lock is missing or
    undecodable (the mandatory-layer validation owns that hard error),
    or the template content is identical at the locked and current
    commits (source commits outside the template paths do not count).

    Args:
        config_dir: Selected config worktree directory.
        spec: ToolSpec of the selected tool.
    """
    source_repo, notes = _template_source_repo(spec, allow_clone=False)
    if source_repo is None:
        _echo_source_notes(notes)
        return
    _echo_source_notes(notes)
    staleness = template_staleness(source_repo, spec, config_dir)
    if staleness is None:
        return
    typer.secho(
        f"Warning: project templates for {spec.name} differ from the "
        f"locked version ({staleness.locked_commit[:12]}): "
        + ", ".join(staleness.changed_files),
        fg=typer.colors.YELLOW,
    )
    typer.secho(
        "Remediation: run 'ocframework diff' to preview, "
        "'ocframework reconfigure' to merge (your edits win conflicts).",
        fg=typer.colors.YELLOW,
    )


def _check_framework_repo() -> Optional[str]:
    """Check if the framework repo is installed.

    Returns None when installed from a git clone, error message otherwise.
    """
    settings = discover_global_settings()

    if not settings.framework_repo_path:
        return (
            "Framework repository not found.\n"
            "The framework must be installed as an editable package from a git clone:\n"
            "  pipx install -e <path-to-framework-git-clone>"
        )

    return None


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    version: bool = typer.Option(
        False,
        "--version",
        "-v",
        help="Print version information and exit",
    ),
) -> None:
    """OpenCode Framework - AI coding agent attachment framework."""
    error = _check_framework_repo()
    if error:
        typer.secho(
            "Error: Framework repository is invalid.", fg=typer.colors.RED, err=True
        )
        typer.echo(error, err=True)
        raise typer.Exit(1)

    if version or ctx.invoked_subcommand is None:
        _print_version_info()
        raise typer.Exit()


@app.command()
def init(
    force: bool = typer.Option(
        False,
        "--force",
        "-f",
        help="Force regeneration by backing up the existing config worktree",
    ),
    tool: Optional[str] = typer.Option(
        None,
        "--tool",
        help=(
            "Agent CLI tool to configure (opencode | qwen | dsh-freehand); "
            "prompted when omitted"
        ),
    ),
) -> None:
    """Initialize the framework in a Git repository.

    Creates the selected agent CLI tool's config worktree (.opencode/ for
    opencode, .qwen/ for qwen, .dsh/ for dsh) with the framework
    configuration.
    """
    repo_path = Path.cwd()

    if tool is None:
        prompt_warnings: List[str] = []
        default_tool = _machine_default_tool(warnings=prompt_warnings) or DEFAULT_TOOL
        for note in prompt_warnings:
            typer.secho(f"Warning: {note}", fg=typer.colors.YELLOW, err=True)
        tool = typer.prompt(
            "\nAgent CLI tool (opencode | qwen | dsh-freehand)",
            default=default_tool,
            type=str,
        )
    spec = resolve_tool_or_exit(tool)

    typer.echo("Running preflight checks...")
    result = run_preflight_checks(repo_path, force=force, agent_tool=spec.name)

    if not result.success:
        typer.secho(f"Preflight failed: {result.error}", fg=typer.colors.RED, err=True)
        if result.remediation:
            typer.secho(f"Remediation: {result.remediation}", fg=typer.colors.YELLOW)
        raise typer.Exit(1)

    typer.secho("Preflight checks passed.", fg=typer.colors.GREEN)

    config_dir = repo_path / spec.config_dirname
    backup_path: Optional[Path] = None

    if force and config_dir.exists():
        typer.echo(f"Backing up existing {spec.config_dirname}/...")
        if is_worktree(config_dir):
            timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
            backup_path = repo_path / f"{spec.config_dirname}.backup-{timestamp}"

            shutil.copytree(config_dir, backup_path, symlinks=True)
            typer.echo(f"Backup created at: {backup_path}")

            if not remove_worktree(config_dir, cwd=repo_path):
                typer.secho(
                    "Failed to remove existing worktree",
                    fg=typer.colors.RED,
                    err=True,
                )
                raise typer.Exit(1)
        else:
            backup_path = GenerationOrchestrator.backup_existing_config_dir(
                repo_path, spec.name
            )
            if backup_path:
                typer.echo(f"Backup created at: {backup_path}")

    typer.echo("Running setup wizard...")
    wizard_result = run_wizard(repo_path, spec.name)

    # Caps-mode detection right after feature selection: the docker
    # feature's Dockerfile/compose rendering depends on the outer daemon
    # mode, and a detection failure with docker selected is a hard error
    # (fail before any worktree/generation state is created).
    docker_caps, remote_user = _detect_docker_caps_or_exit(
        dict(os.environ),
        "docker" in wizard_result.optional_features,
        "init",
    )

    if wizard_result.create_global_config:
        global_spec = resolve_tool_or_exit(wizard_result.agent_tool)
        global_config_dir = expected_global_path(global_spec)
        typer.echo(f"Creating global config directory: {global_config_dir}")
        try:
            global_config_dir.mkdir(parents=True, exist_ok=True)
            typer.secho("Global config directory created.", fg=typer.colors.GREEN)
        except OSError as e:
            typer.secho(
                f"Failed to create global config directory: {e}",
                fg=typer.colors.RED,
                err=True,
            )
            raise typer.Exit(1) from e

    typer.echo(f"Setting up worktree on branch '{wizard_result.branch_name}'...")
    worktree_result = setup_config_worktree(
        repo_root=repo_path,
        branch_name=wizard_result.branch_name,
        config_dir=config_dir,
    )

    if not worktree_result.success:
        typer.secho(
            f"Failed to create worktree: {worktree_result.error}",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(1)

    typer.echo(f"Generating {spec.config_dirname}/ directory...")
    orchestrator = GenerationOrchestrator()
    orchestrator.generate(repo_path, wizard_result, docker_caps=docker_caps)

    _materialize_project_layer(spec, config_dir)

    if "ssh" in wizard_result.optional_features and not host_ssh_dir_path(True):
        typer.secho(
            "Warning: ssh feature selected but ~/.ssh does not exist on "
            "the host; the SSH mirror will be omitted. Re-run "
            "'ocframework reconfigure' after creating it.",
            fg=typer.colors.YELLOW,
        )

    # Derive REMOTE_USER after generation: generate() writes .env fresh
    # from the template (REMOTE_USER=root), so the surgical write must
    # follow it. Skipped when detection failed without the docker feature
    # (template default kept).
    if remote_user is not None and _write_env_line(
        config_dir / ".env", "REMOTE_USER", remote_user
    ):
        typer.secho(
            f"Updated {spec.config_dirname}/.env (REMOTE_USER={remote_user})",
            fg=typer.colors.GREEN,
        )

    # Ensure the fixed ssh-agent socket directory exists: the start
    # command printed below works immediately, and Docker never gets
    # to create a root-owned one for the managed compose mount.
    if not prepare_ssh_agent_dir(host_ssh_agent_dir()):
        typer.secho(
            "Warning: could not create the ssh-agent socket directory at "
            f"{host_ssh_agent_dir()}; agent forwarding needs it.",
            fg=typer.colors.YELLOW,
        )

    typer.secho("Initialization complete!", fg=typer.colors.GREEN)
    _echo_usage_commands(wizard_result.agent_tool, config_dir)


def _verify_build_output(output: str) -> bool:
    """Check that ``devcontainer up`` produced a parseable build result.

    Devcontainer build output is JSON lines; the line carrying an
    ``outcome`` also names a throwaway ``containerId``. That leftover
    container is removed here (compose launches its own), and the
    success condition is that its image reference resolved to a
    non-empty name. As a fallback, a raw image ID is regex-searched in
    the output.
    """
    for line in output.strip().split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
            if "outcome" in data and "containerId" in data:
                container_id = data["containerId"]
                try:
                    inspect_result = subprocess.run(
                        [
                            "docker",
                            "inspect",
                            "--format={{.Config.Image}}",
                            container_id,
                        ],
                        capture_output=True,
                        text=True,
                    )
                finally:
                    subprocess.run(["docker", "rm", "-f", container_id])
                return bool(inspect_result.stdout.strip())

        except json.JSONDecodeError:
            continue

    sha256_pattern = re.compile(r"(sha256:[a-f0-9]{64}|[a-f0-9]{12,64})")
    return sha256_pattern.search(output) is not None


_IMAGE_NAME_INVALID = re.compile(r"[^a-z0-9._-]+")


def _per_tool_image_tag(repo_name: str, agent_tool: str) -> str:
    """Build the per-tool image tag ``ocf-<repo>-<tool>:latest``.

    Docker image names must be lowercase, so the repo name is slugified
    into a valid image-name component (``[a-z0-9._-]`` with alphanumeric
    boundaries).

    Args:
        repo_name: Repository directory name.
        agent_tool: Agent tool name ("opencode" | "qwen" | "dsh-freehand").

    Returns:
        Image tag such as ``ocf-my-repo-opencode:latest``.
    """
    slug = _IMAGE_NAME_INVALID.sub("-", repo_name.lower())
    slug = re.sub(r"^[^a-z0-9]+|[^a-z0-9]+$", "", slug)
    return f"ocf-{slug or 'repo'}-{agent_tool}:latest"


def _parse_image_name_from_build_json(output: str) -> Optional[str]:
    """Parse the image name from ``devcontainer build`` JSON output.

    The build command emits one JSON object per line; the success line
    carries ``imageName`` (a string, or a list of strings when
    ``--image-name`` was repeatable).
    """
    for line in output.strip().split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict) or data.get("outcome") != "success":
            continue
        image_name = data.get("imageName")
        if isinstance(image_name, list):
            return next((n for n in image_name if isinstance(n, str) and n), None)
        if isinstance(image_name, str) and image_name:
            return image_name
    return None


def _docker(
    args: List[str],
    env: Optional[dict] = None,
    timeout: int = 30,
) -> Optional[subprocess.CompletedProcess]:
    """Run a docker command with captured output.

    Returns None when the command times out or docker is unavailable.
    """
    try:
        return subprocess.run(
            ["docker"] + args,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return None


def _capture_tagged_image_id(tag: str, subprocess_env: dict) -> Optional[str]:
    """Return the image ID currently carrying ``tag``, or None."""
    result = _docker(
        ["images", "--filter", f"reference={tag}", "--format", "{{.ID}}"],
        env=subprocess_env,
    )
    if result is None or result.returncode != 0:
        return None
    ids = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    return ids[0] if ids else None


def _inspect_image_id(reference: str, subprocess_env: dict) -> Optional[str]:
    """Return the image ID behind ``reference``, or None."""
    result = _docker(
        ["image", "inspect", "--format", "{{.Id}}", reference],
        env=subprocess_env,
    )
    if result is None or result.returncode != 0:
        return None
    return result.stdout.strip()


def _remove_image(image_id: str, subprocess_env: dict) -> bool:
    """Best-effort removal of a previous (now dangling) image."""
    result = _docker(["rmi", image_id], env=subprocess_env)
    return result is not None and result.returncode == 0


def _extract_server_arg(
    extra_args: List[str],
) -> Tuple[Optional[str], List[str]]:
    """Extract --server / --server=VALUE / --server VALUE from extra args.

    Consumes the first --server occurrence:
    - ``--server=VALUE`` → server="VALUE" (may be "")
    - ``--server`` followed by an all-digit token of length 1-5 →
      server=<that token>, both consumed
    - ``--server`` otherwise (end of list, or next token is non-numeric like
      ``serve``) → server=""
    - No ``--server`` present → server=None, list unchanged

    Only the first --server occurrence is consumed.

    Args:
        extra_args: Pass-through args from ``ctx.args``.

    Returns:
        Tuple of (server_value, remaining_args_with_server_tokens_removed).
    """
    remaining: List[str] = []
    server: Optional[str] = None
    i = 0
    n = len(extra_args)
    while i < n:
        token = extra_args[i]
        if server is None and token == "--server":
            if (
                i + 1 < n
                and extra_args[i + 1].isdigit()
                and 1 <= len(extra_args[i + 1]) <= 5
            ):
                server = extra_args[i + 1]
                i += 2
            else:
                server = ""
                i += 1
        elif server is None and token.startswith("--server="):
            server = token[len("--server=") :]
            i += 1
        else:
            remaining.append(token)
            i += 1
    return server, remaining


def _extract_host_ports(port_mappings: List[str]) -> List[int]:
    """Return the host-side port number from each 'HOST:CONTAINER[/proto]' mapping.

    Silently skips mappings whose host part is not a plain integer (e.g. named
    targets or ranges) — Docker will surface any real conflict for those.

    Args:
        port_mappings: Strings as returned by ``ComposeGenerator.detect_ports``,
            e.g. ``["8080:8080", "8443:443/tcp"]``.

    Returns:
        List of integer host ports.
    """
    hosts: List[int] = []
    for mapping in port_mappings:
        left = mapping.split(":", 1)[0]
        try:
            hosts.append(int(left))
        except ValueError:
            continue
    return hosts


def _preflight_acp_ports(detected_ports: List[str]) -> None:
    """Fail fast when an ACP session cannot publish wizard host ports.

    ACP mode publishes the wizard ``ports:`` block via ``--service-ports``
    with fixed host ports; a concurrent session (different postfix) or a
    host process holding one of them would otherwise surface as a cryptic
    docker bind error inside the editor's agent log, so probe before the
    protocol stream starts. Must run after the same-postfix container
    removal: a replaced session frees its bindings first.

    Args:
        detected_ports: Port mappings from the compose file, as returned
            by ``ComposeGenerator.detect_ports``.

    Raises:
        typer.Exit: When at least one host port is already bound.
    """
    taken = find_taken_ports(_extract_host_ports(detected_ports))
    if taken:
        ports_str = ", ".join(str(port) for port in taken)
        typer.secho(
            f"Error: configured host port(s) already in use: {ports_str}.",
            fg=typer.colors.RED,
            err=True,
        )
        typer.secho(
            "Remediation: stop the other ocf session or host process "
            "holding the port(s), or run 'ocframework reconfigure' to "
            "map different host ports.",
            fg=typer.colors.YELLOW,
            err=True,
        )
        raise typer.Exit(1)


def _resolve_server_port(
    server: str,
    extra_args: List[str],
    spec: ToolSpec,
    reserved_host_ports: Optional[List[int]] = None,
) -> int:
    """Resolve the host port for ``--server``.

    Args:
        server: Raw value of the ``--server`` option (empty string for bare
            ``--server``, otherwise a numeric port string).
        extra_args: Pass-through args destined for the agent inside the
            container. Used to detect a conflicting explicit ``serve``.
        spec: ToolSpec of the configured agent (for port and wording).
        reserved_host_ports: Host ports already claimed by wizard-configured
            compose mappings. Bare ``--server`` skips these when auto-picking;
            explicit ``--server=N`` fails fast if N is in the list.

    Returns:
        Resolved host port number.

    Raises:
        typer.Exit: On conflict, invalid port, or no free port available.
    """
    if any(a == "serve" for a in extra_args):
        typer.secho(
            "Error: --server conflicts with 'serve' in pass-through args.",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(1)

    if server == "":
        try:
            host_port = find_free_port(
                SERVER_HOST_PORT_MIN,
                SERVER_HOST_PORT_MAX,
                reserved=reserved_host_ports,
            )
        except PortAllocationError as e:
            typer.secho(f"Error: {e.message}", fg=typer.colors.RED, err=True)
            typer.secho(
                f"Remediation: {e.remediation}", fg=typer.colors.YELLOW, err=True
            )
            raise typer.Exit(1) from None
        typer.echo(f"Auto-assigned server port: {host_port}")
    else:
        try:
            host_port = int(server)
            if not (1 <= host_port <= 65535):
                raise ValueError
        except ValueError:
            typer.secho(
                f"Error: invalid --server port: {server!r}",
                fg=typer.colors.RED,
                err=True,
            )
            raise typer.Exit(1) from None

        if reserved_host_ports and host_port in reserved_host_ports:
            typer.secho(
                f"Error: --server host port {host_port} conflicts with a "
                f"compose port mapping.",
                fg=typer.colors.RED,
                err=True,
            )
            typer.secho(
                "Remediation: pass --server=<other-port> or edit "
                ".opencode/docker-compose.yaml to free the port.",
                fg=typer.colors.YELLOW,
                err=True,
            )
            raise typer.Exit(1) from None

    typer.echo(f"{spec.name} serve will be available at http://127.0.0.1:{host_port}")
    return host_port


def _warn_json_env_vars(final_env: Dict[str, str], spec: ToolSpec) -> None:
    """Warn about tool-native env vars whose values must be JSON objects.

    opencode silently drops the whole ``OPENCODE_CLI_CONFIG_CONTENT``
    when it does not decode (and drops every CLI setting when a known
    key has a wrong type), so a typo in ``.env`` would otherwise cost
    an unexplained no-op.

    Args:
        final_env: Merged launch environment.
        spec: ToolSpec of the configured agent.
    """
    for var in spec.json_env_vars:
        value = (final_env.get(var) or "").strip()
        if not value:
            continue
        try:
            parsed: object = json.loads(value)
        except ValueError:
            parsed = None
        if not isinstance(parsed, dict):
            typer.secho(
                f"Warning: {var} does not parse as a JSON object; the "
                "agent will ignore it. Fix the value in .env (it must be "
                "single-line JSON).",
                fg=typer.colors.YELLOW,
            )


def _ensure_server_token(final_env: Dict[str, str], spec: ToolSpec) -> None:
    """Auto-generate the serve token when the tool requires one.

    The token is injected into the container environment via
    ``docker compose run --env`` and never written to disk; a
    user-provided value (env file or ``-e``) always wins.

    Args:
        final_env: Merged environment; updated in place.
        spec: ToolSpec of the configured agent.
    """
    if not spec.serve.token_required:
        return
    if final_env.get(spec.serve.token_env):
        return
    token = secrets.token_hex(32)
    final_env[spec.serve.token_env] = token
    typer.echo(f"Web Shell token ({spec.serve.token_env}): {token}")


def _extract_container_name(compose_path: Path) -> Optional[str]:
    """Extract container_name from docker-compose.yaml.

    Args:
        compose_path: Path to docker-compose.yaml

    Returns:
        Container name if found, None otherwise
    """
    content = compose_path.read_text()
    match = re.search(r"^\s*container_name:\s*(.+)$", content, re.MULTILINE)
    if match:
        return match.group(1).strip()
    return None


_ACP_POSTFIX_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$")


def _is_valid_acp_postfix(postfix: str) -> bool:
    """Check the container-name postfix passed to ``--acp``.

    The postfix becomes part of a Docker container name, which only
    accepts ``[a-zA-Z0-9][a-zA-Z0-9_.-]*``.

    Args:
        postfix: Value passed via ``--acp``.

    Returns:
        True when the postfix is safe to append to a container name.
    """
    return bool(_ACP_POSTFIX_RE.match(postfix))


def _get_container_status(container_name: str, subprocess_env: dict) -> Optional[str]:
    """Get the status of a container.

    Args:
        container_name: Name of the container
        subprocess_env: Environment variables for subprocess

    Returns:
        Container status (e.g., 'running', 'exited', 'created') if exists,
        None otherwise
    """
    result = _docker(
        ["inspect", "--format", "{{.State.Status}}", container_name],
        env=subprocess_env,
    )
    if result is not None and result.returncode == 0:
        status = result.stdout.strip()
        return status if status else None
    return None


def _get_container_state(container_name: str, subprocess_env: dict) -> Optional[str]:
    """Return the container's lifecycle state, distinguishing removal.

    Unlike :func:`_get_container_status`, which conflates "absent" with
    "docker failed", this separates the two so callers can react to a
    confirmed removal without false positives when docker itself is
    unavailable.

    Args:
        container_name: Name of the container
        subprocess_env: Environment variables for subprocess

    Returns:
        "removed" when docker reports no such container, the state
        string (e.g. 'running', 'exited') when the container exists, and
        None only when the query itself failed (timeout, daemon
        unreachable).
    """
    result = _docker(
        ["inspect", "--format", "{{.State.Status}}", container_name],
        env=subprocess_env,
        timeout=5,
    )
    if result is None:
        return None
    if result.returncode != 0:
        stderr = (result.stderr or "").lower()
        if "no such container" in stderr or "no such object" in stderr:
            return "removed"
        return None
    status = result.stdout.strip()
    return status if status else None


def _get_container_ports(container_name: str, subprocess_env: dict) -> Optional[str]:
    """Return the port mapping lines for a running container.

    Args:
        container_name: Name of the container
        subprocess_env: Environment variables for subprocess

    Returns:
        Raw ``docker port`` output (e.g. ``"4096/tcp -> 0.0.0.0:4096"``),
        or None when the container has no published ports or the command fails.
    """
    result = _docker(["port", container_name], env=subprocess_env)
    if result is not None and result.returncode == 0:
        output = result.stdout.strip()
        return output if output else None
    return None


def _remove_container(container_name: str, subprocess_env: dict) -> bool:
    """Force-remove a container.

    Args:
        container_name: Name of the container
        subprocess_env: Environment variables for subprocess

    Returns:
        True if removal succeeded, False otherwise
    """
    result = _docker(["rm", "-f", container_name], env=subprocess_env)
    return result is not None and result.returncode == 0


def _build_image(
    config_dir: Path, repo_root: Path, subprocess_env: dict, agent_tool: str
) -> str:
    """Build the devcontainer image and tag it per tool.

    Two-step flow:
    1. ``devcontainer up`` — runs initializeCommand (Dockerfile generation)
       and builds. `devcontainer build` does not call initializeCommand
       https://github.com/devcontainers/cli/issues/190 — so `up` stays
       the first step.
    2. ``devcontainer build --image-name`` — replays from layer cache and
       applies the per-tool tag, so opencode, qwen and dsh never collide on
       the workspace-derived vsc-... image name.

    Args:
        config_dir: Agent tool's config worktree directory.
        repo_root: Repository root (workspace folder).
        subprocess_env: Environment variables for subprocess.
        agent_tool: Agent tool name ("opencode" | "qwen" | "dsh-freehand").

    Returns:
        The per-tool image tag (persisted as OCF_IMAGE_ID).
    """
    build_cmd = [
        "devcontainer",
        "up",
        "--remove-existing-container",
        "--config",
        str(config_dir / "devcontainer.json"),
        "--workspace-folder",
        str(repo_root),
    ]

    process = subprocess.Popen(
        build_cmd,
        env=subprocess_env,
        cwd=repo_root,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    output_lines = []
    for line in process.stdout:  # type: ignore[union-attr]
        typer.echo(line, nl=False)
        output_lines.append(line)

    process.wait()
    output = "".join(output_lines)

    if process.returncode != 0:
        typer.secho("Failed to build devcontainer image", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)

    if not _verify_build_output(output):
        typer.secho(
            "Could not parse image ID from build output", fg=typer.colors.RED, err=True
        )
        raise typer.Exit(1)

    tag = _per_tool_image_tag(repo_root.name, agent_tool)
    old_image_id = _capture_tagged_image_id(tag, subprocess_env)

    tag_cmd = [
        "devcontainer",
        "build",
        "--config",
        str(config_dir / "devcontainer.json"),
        "--workspace-folder",
        str(repo_root),
        "--image-name",
        tag,
    ]

    tag_process = subprocess.Popen(
        tag_cmd,
        env=subprocess_env,
        cwd=repo_root,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    tag_lines = []
    for line in tag_process.stdout:  # type: ignore[union-attr]
        typer.echo(line, nl=False)
        tag_lines.append(line)

    tag_process.wait()

    if tag_process.returncode != 0:
        typer.secho("Failed to tag devcontainer image", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)

    tag_output = "".join(tag_lines)
    tagged = _parse_image_name_from_build_json(tag_output) or tag

    # Garbage control: drop the previous image the tag pointed at.
    new_image_id = _inspect_image_id(tagged, subprocess_env)
    if old_image_id and new_image_id and old_image_id != new_image_id:
        if _remove_image(old_image_id, subprocess_env):
            typer.echo(f"Removed previous image: {old_image_id}")

    typer.echo(f"Built image: {tagged}")
    return tagged


def _resolve_local_repo_root(
    final_env: Dict[str, str],
    repo_root: Path,
    global_env_path: Path,
) -> Tuple[str, Optional[str]]:
    """Resolve OCF_LOCAL_REPO_ROOT from the env layers.

    A directly set ``OCF_LOCAL_REPO_ROOT`` (any env layer) wins;
    otherwise the identity ``${OCF_LOCAL_PROJECTS_DIR}/${repo_name}`` is
    used. The projects directory comes from the env layers (global .env <
    project .env < overrides < CLI); ``~`` is expanded. When unset or
    empty, falls back to the repository's parent directory — consistent
    with the compose ``${PWD}`` fallback for direct compose runs.

    Args:
        final_env: Merged environment from the config dir's env layers
        repo_root: Git-verified repository root
        global_env_path: Host path of the tool's global .env file,
            named in the fallback note

    Returns:
        (repo_root_str, fallback_note). The note is None when the value
        was set directly or derived from a configured projects dir;
        otherwise it is a console message naming the global env file and
        the line to add.
    """
    direct_raw = final_env.get("OCF_LOCAL_REPO_ROOT", "").strip()
    if direct_raw:
        return str(Path(direct_raw).expanduser()), None

    repo_name = repo_root.name
    projects_dir_raw = final_env.get("OCF_LOCAL_PROJECTS_DIR", "").strip()
    if not projects_dir_raw:
        projects_dir = repo_root.parent
        note = (
            "OCF_LOCAL_PROJECTS_DIR not set; deriving project location from "
            f"the repository path ({projects_dir}). Add "
            "'OCF_LOCAL_PROJECTS_DIR=<your-projects-dir>' to "
            f"{global_env_path} to pin where projects live."
        )
    else:
        projects_dir = Path(projects_dir_raw).expanduser()
        note = None

    return str(projects_dir / repo_name), note


_ACP_ENVELOPE_PREFIX = b'{"jsonrpc"'


def _acp_redirect_stdout_to_stderr() -> IO[bytes]:
    """Move launch's stdout to stderr and return the real stdout handle.

    In ACP mode the editor consumes launch's stdout as the JSON-RPC
    transport, so every byte of launch chatter must move to stderr. The
    redirection happens at the file-descriptor level (``fd 1`` → ``fd 2``),
    which also captures stream caching inside click/typer. The returned
    binary handle is a dup of the original stdout for the pump's envelope
    writes; ``fd 1`` is never restored (an ACP session ends the process).
    """
    sys.stdout.flush()
    real_stdout = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)
    return real_stdout


def _pump_acp_stdout(
    process: subprocess.Popen,
    real_stdout: IO[bytes],
    stderr: IO[bytes],
) -> None:
    """Forward the container's stdout through the ACP envelope filter.

    Lines whose first non-whitespace bytes are ``{"jsonrpc"`` are protocol
    envelopes and go to the editor on the real stdout; every other line
    (docker-init boot lines, plugin banners, agent chatter) is routed to
    stderr. Both streams are flushed per line.

    Args:
        process: The spawned ``docker compose run`` child (bytes stdout).
        real_stdout: Binary handle of launch's original stdout.
        stderr: Binary stderr sink for non-protocol lines.
    """
    assert process.stdout is not None
    while True:
        line = process.stdout.readline()
        if not line:
            break
        if line.lstrip().startswith(_ACP_ENVELOPE_PREFIX):
            real_stdout.write(line)
            real_stdout.flush()
        else:
            stderr.write(line)
            stderr.flush()


def _terminate_acp_child(process: subprocess.Popen) -> None:
    """Terminate the docker child if it is still running."""
    if process.poll() is None:
        process.terminate()


def _compose_cleanup(
    container_name: Optional[str],
    compose_path: Path,
    subprocess_env: dict,
    banner: str = "\nInterrupted. Cleaning up container...",
) -> None:
    """Best-effort container cleanup after an interrupted launch.

    Force-removes the run container (when named) and tears down leftover
    compose resources. Shared by the plain-launch and ACP interrupt paths.

    Args:
        container_name: Run container name, when the compose file sets one.
        compose_path: Path to docker-compose.yaml.
        subprocess_env: Environment for the cleanup subprocesses.
        banner: Message printed to stderr before the cleanup runs.
    """
    typer.echo(banner, err=True)
    if container_name:
        cleanup_cmd = ["docker", "rm", "-f", container_name]
        subprocess.run(cleanup_cmd, env=subprocess_env, capture_output=True)
    # Also run docker compose down to clean up any remaining resources
    down_cmd = [
        "docker",
        "compose",
        "-f",
        str(compose_path),
        "down",
        "--remove-orphans",
    ]
    subprocess.run(down_cmd, env=subprocess_env, capture_output=True)
    typer.secho(
        "Cleanup complete. Press Ctrl+C again to force exit.",
        fg=typer.colors.YELLOW,
        err=True,
    )


def _run_acp_session(
    process: subprocess.Popen,
    acp_stdout: IO[bytes],
    compose_path: Path,
    container_name: Optional[str],
    subprocess_env: dict,
) -> NoReturn:
    """Run the ACP stdio session to completion and exit with its code.

    Installs a SIGTERM handler that terminates the docker child (editors
    stop the agent with SIGTERM). A KeyboardInterrupt (Ctrl+C) also
    terminates the child, runs the standard cleanup and exits 130. A child
    killed by a signal exits with the conventional ``128 + N`` code after
    cleanup (SIGTERM → 143).

    When the run container has a deterministic name, a watchdog thread
    polls its state and terminates a hung docker child once the container
    is confirmed stopped or removed externally; launch then cleans up and
    exits 137.

    Args:
        process: The spawned ``docker compose run`` child.
        acp_stdout: Real stdout handle for the pump's envelope writes.
        compose_path: Path to docker-compose.yaml (for cleanup).
        container_name: Run container name, when the compose file sets one.
        subprocess_env: Environment for the cleanup subprocesses.
    """
    watchdog: Optional[ContainerExitWatchdog] = None
    if container_name:
        watchdog = ContainerExitWatchdog(
            container_name=container_name,
            status_fn=lambda name: _get_container_state(name, subprocess_env),
            child=process,
        )
        watchdog.start()
    previous_handler: Any = signal.getsignal(signal.SIGTERM)
    signal.signal(
        signal.SIGTERM,
        lambda signum, frame: _terminate_acp_child(process),
    )
    interrupted = False
    try:
        stderr: IO[bytes] = sys.stderr.buffer
        try:
            _pump_acp_stdout(process, acp_stdout, stderr)
        except KeyboardInterrupt:
            interrupted = True
            _terminate_acp_child(process)
    finally:
        signal.signal(signal.SIGTERM, previous_handler)
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        if watchdog is not None:
            watchdog.stop()
        if not acp_stdout.closed:
            acp_stdout.close()

    if interrupted:
        _compose_cleanup(container_name, compose_path, subprocess_env)
        raise typer.Exit(130) from None

    if watchdog is not None and watchdog.triggered:
        typer.secho(
            f"Container '{container_name}' was stopped or removed externally; exiting.",
            fg=typer.colors.RED,
            err=True,
        )
        _compose_cleanup(
            container_name,
            compose_path,
            subprocess_env,
            banner="Cleaning up after external container stop...",
        )
        raise typer.Exit(137) from None

    returncode = process.returncode
    if returncode is not None and returncode < 0:
        _compose_cleanup(container_name, compose_path, subprocess_env)
        raise typer.Exit(128 - returncode)
    raise typer.Exit(returncode)


def _run_acp_launch(
    run_cmd: List[str],
    acp_stdout: IO[bytes],
    subprocess_env: dict,
    repo_root: Path,
    compose_path: Path,
    container_name: Optional[str],
) -> NoReturn:
    """Spawn the ACP container session and run it to completion.

    The docker child inherits stdin and stderr (the editor's pipes) and
    pipes its stdout through the envelope pump. Never returns normally:
    exits with the child's exit code.

    Args:
        run_cmd: Full ``docker compose run`` command line.
        acp_stdout: Real stdout handle for the pump's envelope writes.
        subprocess_env: Environment variables for the child process.
        repo_root: Repository root (child working directory).
        compose_path: Path to docker-compose.yaml (for cleanup).
        container_name: Run container name, when the compose file sets one.
    """
    process = subprocess.Popen(
        run_cmd,
        env=subprocess_env,
        cwd=repo_root,
        stdout=subprocess.PIPE,
    )
    _run_acp_session(process, acp_stdout, compose_path, container_name, subprocess_env)


def _detect_docker_caps_or_exit(
    subprocess_env: Dict[str, str],
    has_docker_feature: bool,
    cmd_name: str,
) -> Tuple[bool, Optional[str]]:
    """Detect the outer daemon mode and derive the caps-mode contract.

    Rootless outer daemon → caps mode (SYS_ADMIN, NET_ADMIN, SYS_PTRACE;
    the sandbox Docker engine runs as the root agent inside the outer
    rootlesskit user namespace) with ``REMOTE_USER=root`` (container
    root maps to the host developer); rootful → standard mode (no
    caps, Rootless Docker as the vscode agent) with
    ``REMOTE_USER=vscode``.

    Args:
        subprocess_env: Environment for the detection subprocess
            (``DOCKER_CONTEXT`` is honored).
        has_docker_feature: Whether the harness selects the docker
            feature — a detection failure is a hard error only then
            (a harness cannot be generated against an unknown daemon).
        cmd_name: Invoking command name, used in remediation hints.

    Returns:
        ``(docker_caps, remote_user)``. ``remote_user`` is None only
        when detection failed without the docker feature — the caller
        must then keep the template default and skip the .env write.
    """
    detected = detect_daemon_rootless(subprocess_env)
    if detected is None:
        if has_docker_feature:
            typer.secho(
                "Error: could not detect whether the Docker daemon runs "
                "rootless or rootful.",
                fg=typer.colors.RED,
                err=True,
            )
            typer.secho(
                "Remediation: check 'docker context ls' and pass the "
                f"correct context via 'ocframework {cmd_name} "
                "--docker-context <name>'.",
                fg=typer.colors.YELLOW,
                err=True,
            )
            raise typer.Exit(1)
        typer.secho(
            "Warning: could not detect the Docker daemon mode; keeping the "
            "REMOTE_USER=root template default.",
            fg=typer.colors.YELLOW,
        )
        return False, None
    if detected:
        typer.echo(
            "Docker daemon: rootless → caps mode (SYS_ADMIN, NET_ADMIN, "
            "SYS_PTRACE; docker engine inside the userns), REMOTE_USER=root"
        )
        return True, "root"
    typer.echo(
        "Docker daemon: rootful → standard mode (no caps, rootless "
        "docker as vscode), REMOTE_USER=vscode"
    )
    return False, "vscode"


def _write_env_line(env_path: Path, key: str, value: str) -> bool:
    """Surgically set ``KEY=value`` in an env file.

    Replaces the existing line in place, or appends it when the key is
    absent; all other lines (comments, ordering, user edits) are
    preserved. Creates the file when missing.

    Args:
        env_path: Path to the .env file.
        key: Variable name.
        value: Value to write.

    Returns:
        True when the file content changed, False when it already held
        the desired line.
    """
    text = env_path.read_text() if env_path.is_file() else ""
    desired = f"{key}={value}"
    out: List[str] = []
    replaced = False
    for existing in text.split("\n"):
        if not replaced and existing.startswith(f"{key}="):
            out.append(desired)
            replaced = True
        else:
            out.append(existing)
    if not replaced:
        if out and out[-1] == "":
            out.insert(len(out) - 1, desired)
        else:
            out.append(desired)
    new_text = "\n".join(out)
    if new_text == text:
        return False
    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text(new_text)
    return True


def _validate_ssh_mounts(
    compose_text: str, final_env: Dict[str, str]
) -> Tuple[List[str], bool]:
    """Validate the ssh mounts for launch.

    Two hard errors:

    - a legacy whole-directory ``~/.ssh`` mount in the compose file
      (pre per-file harnesses): it exposes private key material to the
      sandbox and must be migrated via ``reconfigure`` first
    - an allowlisted file missing on the host: docker's short bind
      syntax would silently create a directory at the missing host
      path, corrupting ``~/.ssh``

    The ssh-agent footprint (static managed lines) is absent on
    harnesses generated before agent forwarding: a YELLOW fail-open
    note recommends ``reconfigure``. Present but unresolvable
    ``OCF_SSH_AGENT_DIR`` (empty in the environment while the mount
    line interpolates ``${OCF_SSH_AGENT_DIR}``) is a hard error — an
    empty bind source breaks every compose invocation.

    Args:
        compose_text: Current docker-compose.yaml content
        final_env: Merged launch environment (path variable source)

    Returns:
        Tuple of (the allowlist of files mounted from ~/.ssh — possibly
        empty —, whether the ssh-agent footprint is present)

    Raises:
        typer.Exit: On the hard errors above.
    """
    if SSH_MOUNT_LINE in compose_text:
        typer.secho(
            "Error: docker-compose.yaml still mounts the whole host "
            "~/.ssh directory (legacy ssh feature format), which exposes "
            "private key material to the sandbox.",
            fg=typer.colors.RED,
            err=True,
        )
        typer.secho(
            "Remediation: run 'ocframework reconfigure' to migrate to per-file mounts.",
            fg=typer.colors.YELLOW,
            err=True,
        )
        raise typer.Exit(1)

    ssh_files = ComposeGenerator.detect_ssh_files(compose_text)
    problems: List[str] = []
    if ssh_files:
        ssh_dir_raw = final_env.get("OCF_SSH_DIR_PATH", "").strip()
        if not ssh_dir_raw:
            problems.append("OCF_SSH_DIR_PATH is not set in the environment")
        else:
            ssh_dir = Path(ssh_dir_raw)
            if not ssh_dir.is_dir():
                problems.append(
                    f"OCF_SSH_DIR_PATH does not point at a directory: {ssh_dir_raw}"
                )
            else:
                problems.extend(
                    f"allowlisted ssh file is missing on the host: {rel}"
                    for rel in ssh_files
                    if not (ssh_dir / rel).is_file()
                )
    if problems:
        typer.secho(
            "Error: invalid ssh file mounts in docker-compose.yaml:",
            fg=typer.colors.RED,
            err=True,
        )
        for problem in problems:
            typer.secho(f"  {problem}", fg=typer.colors.RED, err=True)
        typer.secho(
            "Remediation: run 'ocframework reconfigure' to refresh the "
            "allowlist (launch never creates missing host paths).",
            fg=typer.colors.YELLOW,
            err=True,
        )
        raise typer.Exit(1)

    has_agent_footprint = (
        SSH_AGENT_MOUNT_LINE in compose_text and SSH_AGENT_SOCK_ENV_LINE in compose_text
    )
    if not has_agent_footprint:
        typer.secho(
            "Warning: docker-compose.yaml lacks the ssh-agent socket "
            "mount (harness generated before agent forwarding); agent "
            "forwarding is inactive until 'ocframework reconfigure'.",
            fg=typer.colors.YELLOW,
        )
    elif not final_env.get("OCF_SSH_AGENT_DIR", "").strip():
        typer.secho(
            "Error: docker-compose.yaml mounts ${OCF_SSH_AGENT_DIR} but "
            "OCF_SSH_AGENT_DIR is not set in the environment.",
            fg=typer.colors.RED,
            err=True,
        )
        typer.secho(
            "Remediation: run 'ocframework reconfigure' (or set the key "
            "in .env) so the mount resolves to a host directory.",
            fg=typer.colors.YELLOW,
            err=True,
        )
        raise typer.Exit(1)
    return ssh_files, has_agent_footprint


def _validate_docker_caps_mode(
    compose_text: str,
    final_env: Dict[str, str],
    subprocess_env: Dict[str, str],
    repo_name: str,
    agent_tool: str,
) -> None:
    """Validate a docker-feature harness against the detected daemon mode.

    Skipped silently for harnesses without the docker feature (no managed
    docker volume mount in the compose file). Detection failure is
    fail-open: a YELLOW warning, then continue (transient daemon blips
    must not block work). A mismatch between the detected mode and either
    the harness's REMOTE_USER or its compose security block is a hard
    error naming both sides, with two remediations: switch the daemon
    context or reconfigure the harness.

    Args:
        compose_text: Current docker-compose.yaml content.
        final_env: Merged launch environment (REMOTE_USER source of truth).
        subprocess_env: Environment for the detection subprocess.
        repo_name: Managed docker volume name component.
        agent_tool: Managed docker volume name component.
    """
    marker = f"- {managed_volume_name('docker', repo_name, agent_tool)}:"
    if marker not in compose_text:
        return
    detected = detect_daemon_rootless(subprocess_env)
    if detected is None:
        typer.secho(
            "Warning: could not detect the Docker daemon mode; skipping "
            "caps-mode validation.",
            fg=typer.colors.YELLOW,
        )
        return

    expected_user = "root" if detected else "vscode"
    actual_user = final_env.get("REMOTE_USER", "")
    caps_expected = detected
    caps_present = "SYS_ADMIN" in compose_text
    problems: List[str] = []
    if actual_user != expected_user:
        problems.append(
            f"  REMOTE_USER: harness has '{actual_user}', "
            f"detected daemon mode expects '{expected_user}'"
        )
    if caps_present != caps_expected:
        state = "SYS_ADMIN caps" if caps_present else "no caps"
        expected = "caps" if caps_expected else "no caps"
        problems.append(
            f"  compose security block: has {state}, "
            f"detected daemon mode expects {expected}"
        )
    if not problems:
        return

    typer.secho(
        "Error: docker-feature harness does not match the Docker daemon mode:",
        fg=typer.colors.RED,
        err=True,
    )
    for problem in problems:
        typer.secho(problem, fg=typer.colors.RED, err=True)
    typer.secho(
        "Remediation (either): point launch at a matching daemon "
        "('docker context use <context>' or 'ocframework launch "
        "--docker-context <context>'), or regenerate the harness for this "
        "daemon with 'ocframework reconfigure'.",
        fg=typer.colors.YELLOW,
        err=True,
    )
    raise typer.Exit(1)


def _feature_apt_packages(dc_text: Optional[str]) -> List[str]:
    """Extract the base apt-packages feature list from devcontainer.json.

    Used by the reconfigure engine-migration check: a harness predating
    the Docker engine carries the podman packages here. Parsing the
    feature entry (not a substring scan) keeps script comments in the
    embedded Dockerfile from producing false positives.

    Args:
        dc_text: devcontainer.json content, or None when unreadable.

    Returns:
        The package names in the apt-packages feature entry (empty for
        absent/unparseable entries).
    """
    if not dc_text:
        return []
    try:
        devcontainer = json.loads(dc_text)
    except ValueError:
        return []
    features = devcontainer.get("features", {})
    if not isinstance(features, dict):
        return []
    entry = features.get(DevcontainerGenerator.APT_PACKAGES_FEATURE_URL)
    if not isinstance(entry, dict):
        return []
    return [p.strip() for p in str(entry.get("packages", "")).split(",") if p.strip()]


def _remove_stale_engine_volume(
    repo_name: str, agent_tool: str, subprocess_env: Dict[str, str]
) -> None:
    """Best-effort removal of a podman-era docker volume after migration.

    The managed ``docker-<repo>-<tool>`` volume of a harness that ran
    the podman engine holds a podman graph root; the Docker daemon
    cannot reuse that layout, so the volume is dead storage after the
    engine migration. A failure (e.g. the volume is still in use by a
    container that refused removal) degrades to a warning with the
    manual remedy — never blocks the reconfigure.

    Args:
        repo_name: Repository name (managed docker volume name component).
        agent_tool: Agent tool name (managed docker volume name component).
        subprocess_env: Environment for the docker subprocess.
    """
    volume_name = managed_volume_name("docker", repo_name, agent_tool)
    typer.secho(
        "Migrated the docker feature off the podman engine; removing the "
        f"stale podman storage volume '{volume_name}' (best-effort).",
        fg=typer.colors.YELLOW,
    )
    try:
        proc = subprocess.run(
            ["docker", "volume", "rm", volume_name],
            env=subprocess_env,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        proc = None
        typer.secho(
            f"Warning: stale volume removal failed: {exc}. Remove it "
            f"manually ('docker volume rm {volume_name}') or keep it as "
            "dead storage.",
            fg=typer.colors.YELLOW,
        )
    if proc is not None and proc.returncode != 0:
        typer.secho(
            "Warning: could not remove the stale podman volume: "
            f"{proc.stderr.strip()}. Remove it manually once the container "
            f"is gone ('docker volume rm {volume_name}'), or keep it as "
            "dead storage.",
            fg=typer.colors.YELLOW,
        )


@app.command(
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True}
)
def launch(
    ctx: typer.Context,
    docker_context: str = typer.Option(
        "rootless",
        "--docker-context",
        help="Docker context to use",
    ),
    env_file: Optional[Path] = typer.Option(  # noqa: B008
        None,
        "--env-file",
        help="Path to environment override file (.env format)",
        exists=True,
        file_okay=True,
        dir_okay=False,
    ),
    env_vars: Optional[List[str]] = typer.Option(  # noqa: B008
        None,
        "-e",
        "--env",
        help="Set environment variable (KEY=VALUE). Can be used multiple times.",
    ),
    tool: Optional[str] = typer.Option(
        None,
        "--tool",
        help=(
            "Agent tool to launch (opencode | qwen | dsh-freehand); "
            "auto-detected when omitted"
        ),
    ),
    force: bool = typer.Option(
        False,
        "--force",
        "-f",
        help="Remove any existing container and cached image ID, forcing a fresh build",
    ),
    allow_dirty: bool = typer.Option(
        False,
        "--allow-dirty",
        help=(
            "Launch even when the config worktree has uncommitted changes "
            "(staged, unstaged or untracked)"
        ),
    ),
    acp: Optional[str] = typer.Option(
        None,
        "--acp",
        metavar="POSTFIX",
        help=(
            "Run the agent in ACP (Agent Client Protocol) mode: the editor "
            "speaks JSON-RPC to the sandboxed agent over stdio. POSTFIX is "
            "required and is appended to the container name "
            "(ocf_<repo>_<tool>_<postfix>); an existing container with that "
            "name is replaced, so reuse a postfix to restart a session or "
            "pick a unique one per editor instance"
        ),
    ),
) -> None:
    """Launch the configured agent (opencode, qwen or dsh) in a container.

    Builds the devcontainer image (if needed) and runs the agent using
    docker compose. The config worktree is chosen by --tool when given,
    else by an OCF_AGENT_TOOL override from -e/--env or --env-file, else
    by the machine-default tool from the framework env file
    (~/.config/ocframework/.env, when a valid harness for it exists),
    else by auto-detecting the single valid config directory (a prompt
    is shown when several exist).

    The selected config worktree must be clean: launch refuses to start
    when it has uncommitted changes (staged, unstaged or untracked;
    ignored runtime_data/ excluded) — commit, stash or discard them and
    re-run, or pass --allow-dirty to launch anyway. The check is skipped
    when the config directory is not a registered worktree of this
    repository.

    With --acp the agent runs in ACP mode (Agent Client Protocol): launch
    speaks JSON-RPC over stdio so ACP-compatible editors (Zed, JetBrains,
    Neovim) can drive the sandboxed agent. A POSTFIX is required and is
    appended to the container name (ocf_<repo>_<tool>_<postfix>); any
    existing container with that name is removed first, so reusing a
    postfix replaces the previous session. All launch chatter moves to
    stderr; stdout carries only the protocol stream. --server conflicts
    with --acp, and dsh's ACP mode runs the root router (each editor
    session becomes a dedicated child dsh process). Configured port
    mappings are published as in a plain launch (--service-ports); their
    host ports are fixed, so concurrent sessions of the same tool conflict,
    and launch fails fast with a clear error when a port is already taken.

    Environment variables are loaded with precedence (lowest to highest):
    1. Framework env file (~/.config/ocframework/.env — machine-wide
       values shared by every harness; its OCF_AGENT_TOOL is the
       machine-default tool, and tool-source keys OCF_TOOLS_DIR /
       OCF_<TOOL>_SOURCE are host-side only and never reach the
       container)
    2. Global env file (~/.config/opencode/.env for opencode, ~/.qwen/.env
       for qwen, ~/.dsh/.env for dsh-freehand; auto-loaded if present)
    3. Base <config-dir>/.env file
    4. Override file (--env-file)
    5. Command-line variables (-e KEY=VALUE)

    Supports:
    - Variable interpolation: $VAR, ${VAR}, ${VAR:-default}
    - Export statements: export KEY=VALUE
    - Comments: # comment
    - Quoted values: KEY="value with spaces"

    DOCKER_CONTEXT is set to 'rootless' by default. Use --docker-context to
    override. DOCKER_HOST is removed from the docker/devcontainer subprocess
    environment, so --docker-context (or a shell DOCKER_CONTEXT) is the
    authoritative daemon selector; select non-default daemons via a docker
    context, not a shell DOCKER_HOST.

    Examples:
        ocframework launch
        ocframework launch --tool qwen
        ocframework launch --tool dsh --server
        ocframework launch --env-file prod.env
        ocframework launch -e API_KEY=$HOME/.key -e DEBUG=true
        ocframework launch --server
        ocframework launch --server=5000
        ocframework launch --tool opencode --acp zed
        ocframework launch --allow-dirty
    """
    # In ACP mode the editor owns stdout (JSON-RPC transport), so move
    # launch's own output to stderr before anything is printed. This also
    # redirects chatter cached inside click/typer because it happens at
    # the file-descriptor level.
    acp_stdout: Optional[IO[bytes]] = None
    if acp:
        acp_stdout = _acp_redirect_stdout_to_stderr()

    cwd = Path.cwd()

    repo_root = get_repo_root(cwd)
    if repo_root is None:
        typer.secho(
            "Error: Current directory is not inside a Git working tree",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(1)

    if repo_root != cwd.resolve():
        typer.secho(
            "Error: Current directory is not the repository root. "
            f"Run from: {repo_root}",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(1)

    config_dir, spec = _select_launch_target(repo_root, tool, env_file, env_vars)

    _validate_project_layer(config_dir, spec)

    _warn_stale_project_template(config_dir, spec)

    _require_clean_config(config_dir, spec, repo_root, allow_dirty)

    if acp is not None:
        if not _is_valid_acp_postfix(acp):
            typer.secho(
                f"Error: invalid --acp postfix '{acp}': use letters, digits, "
                "'_', '.' or '-', starting with a letter or digit.",
                fg=typer.colors.RED,
                err=True,
            )
            typer.secho(
                "Remediation: pass a short unique name after --acp, e.g. "
                "'ocframework launch --acp zed'.",
                fg=typer.colors.YELLOW,
                err=True,
            )
            raise typer.Exit(1)
        peek_server, _peek_remaining = _extract_server_arg(list(ctx.args))
        if peek_server is not None:
            typer.secho(
                "Error: --acp and --server are mutually exclusive: --acp "
                "speaks JSON-RPC over stdio, --server serves the Web UI.",
                fg=typer.colors.RED,
                err=True,
            )
            typer.secho(
                "Remediation: use either --acp or --server, not both.",
                fg=typer.colors.YELLOW,
                err=True,
            )
            raise typer.Exit(1)
        if not spec.acp.supported:
            typer.secho(
                f"Error: {spec.name} does not support ACP mode.",
                fg=typer.colors.RED,
                err=True,
            )
            typer.secho(
                f"Remediation: {spec.acp.unsupported_remediation}",
                fg=typer.colors.YELLOW,
                err=True,
            )
            raise typer.Exit(1)

    valid, error = validate_runtime_context(
        cwd, spec.config_dirname, repo_root=repo_root
    )
    if not valid:
        typer.secho(f"Error: {error}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)

    env_path = config_dir / ".env"
    global_env_path = expected_global_env_path(spec)
    warnings: List[str] = []

    try:
        final_env = load_env_with_overrides(
            base_env_path=env_path,
            override_env_path=env_file,
            cli_env_vars=env_vars,
            global_env_path=global_env_path,
            framework_env_path=framework_env_path(),
            warnings=warnings,
        )
    except EnvError as e:
        typer.secho(f"Error: {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from None
    except FileNotFoundError as e:
        typer.secho(f"Error: {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from None
    except Exception as e:
        typer.secho(f"Error loading environment: {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from None

    # Print any warnings (e.g., global env file failed to parse)
    for warning in warnings:
        typer.secho(f"Warning: {warning}", fg=typer.colors.YELLOW)

    _warn_json_env_vars(final_env, spec)

    subprocess_env = build_docker_env(final_env, docker_context)

    local_repo_root, fallback_note = _resolve_local_repo_root(
        final_env, repo_root, global_env_path
    )
    if fallback_note:
        typer.secho(f"Note: {fallback_note}", fg=typer.colors.YELLOW)
    direct_set = bool(final_env.get("OCF_LOCAL_REPO_ROOT", "").strip())
    if Path(local_repo_root).resolve() != repo_root.resolve():
        if direct_set:
            typer.secho(
                f"Error: OCF_LOCAL_REPO_ROOT mismatch: {local_repo_root} does "
                f"not match the actual repository root {repo_root}.",
                fg=typer.colors.RED,
                err=True,
            )
            typer.secho(
                "Remediation: fix or remove OCF_LOCAL_REPO_ROOT in the env "
                "files, or override it for this launch with "
                "'ocframework launch -e OCF_LOCAL_REPO_ROOT=<repo-root>'.",
                fg=typer.colors.YELLOW,
                err=True,
            )
        else:
            typer.secho(
                f"Error: OCF_LOCAL_PROJECTS_DIR mismatch: derived project path "
                f"{local_repo_root} does not match the actual repository root "
                f"{repo_root}.",
                fg=typer.colors.RED,
                err=True,
            )
            typer.secho(
                "Remediation: update OCF_LOCAL_PROJECTS_DIR in "
                f"{global_env_path}, or override it for this project with "
                "'ocframework launch -e OCF_LOCAL_PROJECTS_DIR=<projects-dir>'.",
                fg=typer.colors.YELLOW,
                err=True,
            )
        raise typer.Exit(1)
    subprocess_env["OCF_LOCAL_REPO_ROOT"] = local_repo_root

    compose_path = config_dir / "docker-compose.yaml"

    if not compose_path.exists():
        typer.secho(
            "Error: docker-compose.yaml not found. Run 'ocframework init' first.",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(1)

    compose_text = compose_path.read_text()

    # Caps-mode validation for docker-feature harnesses (single point,
    # before any devcontainer/compose subprocess and before the
    # ACP/plain split, so both launch paths are covered).
    _validate_docker_caps_mode(
        compose_text, final_env, subprocess_env, repo_root.name, spec.name
    )

    # ssh-feature and agent-footprint validation (single point, before
    # the image build, so both launch paths fail fast). Private key
    # material never mounts: the legacy whole-directory line and
    # missing allowlisted files are hard errors. The agent socket mount
    # is a static compose line (fixed OCF_SSH_AGENT_DIR): launch adds
    # nothing to `docker compose run` for forwarding — it only prepares
    # the host directory and reports liveness.
    ssh_files, ssh_agent_mounted = _validate_ssh_mounts(compose_text, final_env)

    ssh_agent_dir = host_ssh_agent_dir(final_env)
    ssh_agent_ready = True
    if ssh_agent_mounted:
        ssh_agent_ready = prepare_ssh_agent_dir(ssh_agent_dir)
    ssh_agent_live = (
        ssh_agent_mounted
        and ssh_agent_ready
        and is_live_ssh_agent_socket(ssh_agent_dir / SSH_AGENT_SOCKET_NAME)
    )

    if force and remove_image_id(config_dir):
        typer.echo("Removed cached image ID; image will be rebuilt.")

    # --force means a fresh build, so the lock file's pinned feature
    # digests must go too: while it exists, the devcontainer CLI resolves
    # each feature by its locked digest instead of the version tag in
    # devcontainer.json. The rebuild re-resolves the tags and rewrites
    # the lock; a corrupt lock heals the same way.
    lock_path = config_dir / DEVCONTAINER_LOCK_FILENAME
    if force and lock_path.exists():
        lock_path.unlink()
        typer.echo("Removed devcontainer-lock.json; features will re-resolve.")

    image_id = load_image_id(config_dir)
    if image_id and _inspect_image_id(image_id, subprocess_env):
        typer.echo(f"Using existing image: {image_id}")
    else:
        if image_id:
            typer.echo(f"Cached image {image_id} not found in Docker; rebuilding...")
        else:
            typer.echo("Building devcontainer image (no cached image ID found)...")
        image_id = _build_image(config_dir, repo_root, subprocess_env, spec.name)

    save_image_id(config_dir, image_id)

    subprocess_env["OCF_IMAGE_ID"] = image_id
    subprocess_env["PWD"] = str(repo_root)

    detected_ports = ComposeGenerator.detect_ports(compose_text)
    reserved_host_ports = _extract_host_ports(detected_ports)

    server, remaining_args = _extract_server_arg(ctx.args)
    ctx.args[:] = remaining_args

    server_host_port: Optional[int] = None
    if server is not None:
        server_host_port = _resolve_server_port(
            server, ctx.args, spec, reserved_host_ports=reserved_host_ports
        )
        _ensure_server_token(final_env, spec)

    container_name = _extract_container_name(compose_path)

    if acp:
        # ACP names the run container deterministically: the compose base
        # name plus the editor-provided postfix, so concurrent ACP sessions
        # (different editors) never collide and a reused postfix
        # deterministically replaces the previous session.
        if not container_name:
            typer.secho(
                f"Error: no 'container_name' entry in {compose_path}; "
                "ACP mode needs a deterministic container name.",
                fg=typer.colors.RED,
                err=True,
            )
            typer.secho(
                "Remediation: run 'ocframework init --force --tool "
                f"{spec.name}' to regenerate the compose file.",
                fg=typer.colors.YELLOW,
                err=True,
            )
            raise typer.Exit(1)
        container_name = f"{container_name}_{acp}"
        # Managed volumes interpolate this suffix into their names
        # (${OCF_SESSION_SUFFIX:-}), so each ACP session gets volumes
        # unique to its container name — concurrent sessions must never
        # share mutable volumes (e.g. the Docker engine data root).
        subprocess_env["OCF_SESSION_SUFFIX"] = f"_{acp}"
    else:
        # Plain launches always use the bare volume names, regardless of
        # any OCF_SESSION_SUFFIX leaked from the shell or env files.
        subprocess_env.pop("OCF_SESSION_SUFFIX", None)

    # Handle existing container: ACP replaces it with a fresh session,
    # plain mode attaches if running, otherwise removes
    if container_name:
        status = _get_container_status(container_name, subprocess_env)
        if acp and status is not None:
            # ACP never attaches: remove any existing container (running
            # or stopped) so the stdio JSON-RPC stream starts with a new
            # session. A removal failure is fatal — a leftover container
            # would surface as a confusing docker name conflict inside
            # the protocol stream.
            typer.secho(
                f"Removing existing container '{container_name}' (status: {status})...",
                fg=typer.colors.YELLOW,
            )
            if not _remove_container(container_name, subprocess_env):
                typer.secho(
                    f"Error: failed to remove container '{container_name}'.",
                    fg=typer.colors.RED,
                    err=True,
                )
                typer.secho(
                    f"Remediation: run 'docker rm -f {container_name}' and retry.",
                    fg=typer.colors.YELLOW,
                    err=True,
                )
                raise typer.Exit(1)
            typer.secho(f"Removed container '{container_name}'.", fg=typer.colors.GREEN)
        elif status == "running" and not force:
            typer.echo(f"Container '{container_name}' is already running. Attaching...")
            ports = _get_container_ports(container_name, subprocess_env)
            if ports:
                typer.echo("Port mappings:")
                for line in ports.splitlines():
                    typer.echo(f"  {line}")
            attach_result = subprocess.run(
                ["docker", "attach", container_name],
                env=subprocess_env,
                cwd=repo_root,
            )
            attach_rc = attach_result.returncode
            if attach_rc < 128 and attach_rc != 0:
                # Attach failure (not a signal). 128+N = killed by signal N
                # (e.g. 130 = SIGINT/Ctrl+C), which is an intentional interrupt,
                # not a failure.
                typer.secho(
                    f"Failed to attach to container '{container_name}' "
                    f"(exit code {attach_rc}).",
                    fg=typer.colors.RED,
                    err=True,
                )
                typer.secho(
                    "Run 'ocframework launch --force' to remove the running container "
                    "and start a new one.",
                    fg=typer.colors.YELLOW,
                    err=True,
                )
            raise typer.Exit(attach_rc)
        elif status is not None:
            # Stopped container (can't attach) or --force on any existing
            prefix = "Force-removing" if force else "Found stopped"
            typer.secho(
                f"{prefix} container '{container_name}' "
                f"(status: {status}). Removing...",
                fg=typer.colors.YELLOW,
            )
            if _remove_container(container_name, subprocess_env):
                typer.secho(
                    f"Removed container '{container_name}'.", fg=typer.colors.GREEN
                )
            else:
                typer.secho(
                    f"Failed to remove container '{container_name}'; continuing.",
                    fg=typer.colors.YELLOW,
                    err=True,
                )

    if acp and detected_ports:
        _preflight_acp_ports(detected_ports)

    ssh_notes: List[str] = []
    if ssh_files:
        ssh_notes.append(f"~/.ssh mounted read-only ({len(ssh_files)} file(s))")
    if ssh_agent_live:
        ssh_notes.append("agent forwarded")
    if ssh_notes:
        typer.echo(f"SSH: {'; '.join(ssh_notes)}")
    if ssh_agent_mounted and not ssh_agent_ready:
        # Fail-open: the sandbox runs, it just cannot reach any agent.
        typer.secho(
            "Warning: could not create the ssh-agent socket directory "
            f"at {ssh_agent_dir}; the sandbox starts without agent "
            "forwarding.",
            fg=typer.colors.YELLOW,
        )
    elif ssh_agent_mounted and not ssh_agent_live:
        # Fail-open (unencrypted mounted keys still work), but
        # passphrase-protected keys need the agent — show the
        # idempotent start script. Starting it works even while this
        # sandbox is running.
        typer.secho(
            "Warning: no ssh-agent is listening at "
            f"{host_ssh_agent_socket(final_env)}; passphrase-protected "
            "keys will not authenticate inside the sandbox. Start one "
            "at any time — the running sandbox picks it up without a "
            "restart:",
            fg=typer.colors.YELLOW,
        )
        for line in ssh_agent_start_commands(host_ssh_agent_socket(final_env)):
            typer.echo(f"  {line}")

    typer.echo(f"Launching {spec.name}...")

    args = ctx.args

    run_cmd = [
        "docker",
        "compose",
        "-f",
        str(compose_path),
        "run",
        "--rm",
    ]

    if server_host_port is not None:
        # --service-ports and --publish are mutually exclusive in
        # `docker compose run`, so when --server is active we explicitly
        # republish every wizard-declared port instead.
        for mapping in detected_ports:
            run_cmd.extend(["--publish", mapping])
        run_cmd.extend(["--publish", f"{server_host_port}:{spec.serve.port}"])
    elif detected_ports:
        # ACP sessions publish the wizard ports too: the README contract
        # says ports stay exactly as in a normal launch. Concurrent
        # sessions conflict on the fixed host ports; the ACP pre-flight
        # probe turns that into a clear error before the session starts.
        run_cmd.append("--service-ports")

    if acp:
        # No TTY: the JSON-RPC stdio transport is not interactive, and a
        # pty would corrupt the protocol stream.
        run_cmd.append("-T")

    if container_name:
        run_cmd.extend(["--name", container_name])

    for key, value in final_env.items():
        if key == "SSH_AUTH_SOCK":
            # The managed compose environment entry owns the container
            # value (the mounted socket path); a raw host path from the
            # env layer would override it.
            continue
        run_cmd.extend(["--env", f"{key}={value}"])

    # The compose SERVICE is spec.name; the container command follows
    # (the entrypoint provides the binary). opencode/qwen have
    # name == binary, but dsh-freehand does not — the service is the
    # tool name, never the binary.
    run_cmd.append(spec.name)
    if server_host_port is not None:
        run_cmd.extend(spec.serve.serve_args)
    elif acp:
        run_cmd.extend(spec.acp.args)
    elif spec.tui_args and not args:
        # Bare interactive launch: tools whose plain invocation needs
        # flags get them (opencode v2: --standalone, a private server
        # that dies with the client — a bare `opencode` would otherwise
        # attach to a shared background service an ephemeral sandbox
        # must not rely on). User args after `--` pass through
        # untouched.
        run_cmd.extend(spec.tui_args)
    run_cmd.extend(args)

    if acp:
        assert acp_stdout is not None
        _run_acp_launch(
            run_cmd,
            acp_stdout,
            subprocess_env,
            repo_root,
            compose_path,
            container_name,
        )

    try:
        run_result = subprocess.run(run_cmd, env=subprocess_env, cwd=repo_root)
    except KeyboardInterrupt:
        # Cleanup: stop the container if it's still running
        _compose_cleanup(container_name, compose_path, subprocess_env)
        raise typer.Exit(130) from None  # 130 is standard exit code for SIGINT

    raise typer.Exit(run_result.returncode)


def _echo_usage_commands(
    agent_tool: str,
    config_dir: Optional[Path] = None,
    env: Optional[Dict[str, str]] = None,
) -> None:
    """Print the per-tool command summary shared by init and reconfigure.

    Always includes the idempotent stable-path ssh-agent start script
    (``ssh_agent_start_commands``: reuse a live agent, replace a stale
    socket, else start one — a running sandbox picks it up without a
    restart) and the matching stop command (``ssh-agent -k`` via the
    socket; ``pkill`` and more detail live in README).

    When config_dir is given and has uncommitted changes, also print the
    commit-or-flag hint: launch refuses a dirty config worktree unless
    ``--allow-dirty`` is passed (fail-open: a git failure prints nothing).

    Args:
        agent_tool: Agent tool name ("opencode" | "qwen" | "dsh-freehand").
        config_dir: Config worktree directory, when known.
        env: Launch environment consulted for the ``OCF_SSH_AGENT_DIR``
            override; None resolves from the process environment.
    """
    commands = DocumentationGenerator.get_launch_commands(agent_tool)
    typer.echo("\nCommands:")
    typer.echo(f"  Launch:      {commands['launch']}")
    typer.echo(f"  Reconfigure: {commands['reconfigure']}")
    typer.echo(f"  Debug:       {commands['debug']}")
    typer.echo(f"  Shell:       {commands['shell']}")
    agent_cmds = ssh_agent_start_commands(host_ssh_agent_socket(env))
    typer.echo(f"  SSH agent:   {agent_cmds[0]}")
    for line in agent_cmds[1:]:
        typer.echo(f"               {line}")
    typer.echo(
        "               (idempotent: reuses a live agent, replaces a "
        "stale socket; start any time — a running sandbox picks it up "
        "without a restart; line 3 loads keys, prompting once per "
        "agent — shell profiles want lines 1-2 only)"
    )
    typer.echo(
        f"  Stop agent:  SSH_AUTH_SOCK={host_ssh_agent_socket(env)} ssh-agent -k"
    )
    if config_dir is not None and uncommitted_changes(config_dir):
        typer.secho(
            f"\nNote: uncommitted changes in {config_dir.name}/ — commit them "
            f"before launch (cd {config_dir.name}/ && git add -A && git commit) "
            "or run 'ocframework launch --allow-dirty'.",
            fg=typer.colors.YELLOW,
        )


def _image_rebuild_reason(
    dc_before: Optional[str],
    dc_after: Optional[str],
    config_dir: Path,
    subprocess_env: dict,
) -> Optional[str]:
    """Decide whether ``reconfigure`` must rebuild the cached image.

    The image is built from ``devcontainer.json`` alone (features plus
    the Dockerfile-generating ``initializeCommand``), so a reconcile
    that leaves that file byte-identical cannot change the image:
    runtime-only files (``.env``, ``docker-compose.yaml``) never feed
    the build. Unknown states — a missing/unreadable/invalid
    devcontainer.json or a cached image gone from Docker — always
    rebuild, keeping the loud failure semantics of the unconditional
    build this replaces.

    Args:
        dc_before: devcontainer.json content before the reconcile, or
            None when it could not be read
        dc_after: devcontainer.json content after the reconcile, or
            None when it can no longer be read
        config_dir: The tool's config worktree directory (image ID cache)
        subprocess_env: Environment for the docker inspect subprocess

    Returns:
        None when the cached image can be kept, otherwise the reason
        (used verbatim in the rebuild log line).
    """
    if dc_after is None:
        return "devcontainer.json is missing or unreadable"
    try:
        json.loads(dc_after)
    except ValueError:
        return "devcontainer.json is invalid"
    if dc_before != dc_after:
        return "devcontainer.json changed"
    image_id = load_image_id(config_dir)
    if not image_id:
        return "no cached image ID"
    if not _inspect_image_id(image_id, subprocess_env):
        return f"cached image {image_id} is not present in Docker"
    return None


@app.command()
def reconfigure(
    tool: Optional[str] = typer.Option(
        None,
        "--tool",
        help=(
            "Agent CLI tool to configure (opencode | qwen | dsh-freehand); "
            "auto-detected when omitted"
        ),
    ),
    docker_context: str = typer.Option(
        "rootless",
        "--docker-context",
        help="Docker context to use",
    ),
    same: bool = typer.Option(
        False,
        "--same",
        help=(
            "Run non-interactively like redirected stdin: keep the current "
            "feature/port selection, skip prompts, only reconcile (the "
            "image rebuilds only when devcontainer.json changed)"
        ),
    ),
) -> None:
    """Reconfigure an existing framework harness interactively.

    Prompts for devcontainer feature changes (docker/python/nodejs/java/ssh,
    Maven/Gradle for Java), reconciles devcontainer.json,
    .env and docker-compose.yaml, syncs the project template into the
    config worktree (three-way merge against the locked template
    commit; the user wins conflicts), and removes the tool's existing
    container (never starts one) so the next launch picks up the new
    configuration.
    The image rebuild is conditional: it runs only when devcontainer.json
    changed during the reconcile or the cached image is gone — runtime-only
    changes (ports, .env, compose) keep the existing image. Feature prompts
    are skipped silently when stdin is not a TTY; --same forces the same
    non-interactive mode even on a TTY.
    """
    cwd = Path.cwd()

    repo_root = get_repo_root(cwd)
    if repo_root is None:
        typer.secho(
            "Error: Current directory is not inside a Git working tree",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(1)

    if repo_root != cwd.resolve():
        typer.secho(
            "Error: Current directory is not the repository root. "
            f"Run from: {repo_root}",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(1)

    config_dir, spec = _select_launch_target(repo_root, tool, None, None, same=same)

    valid, error = validate_runtime_context(
        cwd, spec.config_dirname, repo_root=repo_root
    )
    if not valid:
        typer.secho(f"Error: {error}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)

    compose_path = config_dir / "docker-compose.yaml"
    if not compose_path.exists():
        typer.secho(
            "Error: docker-compose.yaml not found. Run 'ocframework init' first.",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(1)

    _sync_project_layer(config_dir, spec)

    env_path = config_dir / ".env"
    global_env_path = expected_global_env_path(spec)
    warnings: List[str] = []

    try:
        final_env = load_env_with_overrides(
            base_env_path=env_path,
            global_env_path=global_env_path,
            framework_env_path=framework_env_path(),
            warnings=warnings,
        )
    except EnvError as e:
        typer.secho(f"Error: {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from None
    except FileNotFoundError as e:
        typer.secho(f"Error: {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from None
    except Exception as e:
        typer.secho(f"Error loading environment: {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from None

    for warning in warnings:
        typer.secho(f"Warning: {warning}", fg=typer.colors.YELLOW)

    subprocess_env = build_docker_env(final_env, docker_context)

    # Caps-mode detection (honors --docker-context via subprocess_env),
    # gated on the current devcontainer.json feature set: with the docker
    # feature selected a detection failure is a hard error. The text is
    # kept (not just the parsed features) for the rebuild decision below.
    dc_before: Optional[str] = None
    try:
        dc_before = (config_dir / "devcontainer.json").read_text()
        current_features = DevcontainerGenerator.detect(json.loads(dc_before))
    except (OSError, ValueError):
        current_features = []
    docker_caps, remote_user = _detect_docker_caps_or_exit(
        subprocess_env, "docker" in current_features, "reconfigure"
    )

    typer.echo("Checking feature configuration...")
    update_features(
        config_dir, repo_root.name, spec.name, docker_caps=docker_caps, same=same
    )

    # Enforce the derived REMOTE_USER unconditionally (no custom-value
    # preservation for this key — it encodes the caps-mode contract).
    if remote_user is not None and _write_env_line(
        env_path, "REMOTE_USER", remote_user
    ):
        typer.secho(
            f"Updated {config_dir.name}/.env (REMOTE_USER={remote_user})",
            fg=typer.colors.GREEN,
        )

    # Build only when necessary: devcontainer.json is the image's sole
    # input reconciled here (features + the Dockerfile-generating
    # initializeCommand), so a run that leaves it byte-identical while
    # the cached image is live cannot change the image — runtime-only
    # changes (ports, .env, compose) skip the build. Unknown states
    # fall back to rebuilding so failures stay as loud as before.
    try:
        dc_after = (config_dir / "devcontainer.json").read_text()
    except OSError:
        dc_after = None
    rebuild_reason = _image_rebuild_reason(
        dc_before, dc_after, config_dir, subprocess_env
    )

    image_id: Optional[str]
    if rebuild_reason is not None:
        typer.echo(f"Building devcontainer image ({rebuild_reason})...")
        image_id = _build_image(config_dir, repo_root, subprocess_env, spec.name)
        save_image_id(config_dir, image_id)
    else:
        image_id = load_image_id(config_dir)
        typer.echo(f"Keeping existing image: {image_id}")

    container_name = _extract_container_name(compose_path)
    if container_name and _get_container_status(container_name, subprocess_env):
        typer.secho(
            f"Removing stale container '{container_name}'...",
            fg=typer.colors.YELLOW,
        )
        if _remove_container(container_name, subprocess_env):
            typer.secho(f"Removed container '{container_name}'.", fg=typer.colors.GREEN)
        else:
            typer.secho(
                f"Warning: failed to remove container '{container_name}'; "
                "remove it manually before the next launch.",
                fg=typer.colors.YELLOW,
                err=True,
            )

    # A harness migrated off the podman engine keeps its named docker
    # volume full of podman graph-root content — a foreign layout the
    # Docker daemon cannot reuse (fresh Docker content simply grows
    # alongside the dead bytes otherwise). Remove the stale volume
    # best-effort once, after the stale container is gone (a volume
    # still in use cannot be removed).
    if "podman" in _feature_apt_packages(dc_before) and "podman" not in (
        _feature_apt_packages(dc_after)
    ):
        _remove_stale_engine_volume(repo_root.name, spec.name, subprocess_env)

    typer.secho("Reconfiguration complete!", fg=typer.colors.GREEN)
    if rebuild_reason is not None:
        typer.echo(f"Image rebuilt: {image_id}")
    else:
        typer.echo(f"Image kept: {image_id}")
    typer.echo("Run 'ocframework launch' to start a session.")
    _echo_usage_commands(spec.name, config_dir, env=final_env)


@app.command()
def diff(
    tool: Optional[str] = typer.Option(
        None,
        "--tool",
        help=(
            "Agent CLI tool to inspect (opencode | qwen | dsh-freehand); "
            "auto-detected when omitted"
        ),
    ),
) -> None:
    """Preview project drift without applying anything (read-only).

    Two sections, matching the two update models that live in the
    harness directory:

    - Project template drift: the same three-way merge 'ocframework
      reconfigure' would apply (current template vs the locked
      template commit vs the config worktree), per file. The source is
      the framework repo for builtin profiles (opencode, qwen) or the
      tool-repo clone for external flavors (dsh-freehand); it is
      resolved locally — diff never clones.
    - Sandbox harness drift: a shadow run of the non-interactive
      reconcile over docker-compose.yaml, devcontainer.json and .env;
      reports which files 'ocframework reconfigure' would change. User
      edits survive reconciliation, so only real managed-line drift
      lights up.

    Nothing is written: worktree files, the template lock and the
    harness files stay untouched.
    """
    cwd = Path.cwd()

    repo_root = get_repo_root(cwd)
    if repo_root is None:
        typer.secho(
            "Error: Current directory is not inside a Git working tree",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(1)

    if repo_root != cwd.resolve():
        typer.secho(
            "Error: Current directory is not the repository root. "
            f"Run from: {repo_root}",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(1)

    config_dir, spec = _select_launch_target(repo_root, tool, None, None, same=True)

    _echo_template_drift(config_dir, spec)
    _echo_sandbox_drift(config_dir, spec, repo_root)


if __name__ == "__main__":
    app()
