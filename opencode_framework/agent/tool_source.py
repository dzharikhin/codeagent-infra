"""External tool-repository source resolution and update.

Flavors (``ToolSpec.content_source`` is an :class:`ExternalContent`)
materialize their project layer from a clone of the tool repository.
This module resolves that clone for the host-side commands:

1. ``OCF_<TOOL>_SOURCE`` (e.g. ``OCF_DSH_FREEHAND_SOURCE``) — a
   per-tool override pointing at an existing local repository (the
   dev case: the developer's working clone). The framework treats it
   as read-only: never fetched, never reset, never auto-cloned.
2. ``$OCF_TOOLS_DIR/<tool>`` (default ``~/.ocframework/tools/<tool>``)
   — the framework-managed clone. ``init``/``reconfigure`` auto-clone
   it from the spec's git spec when missing and fetch it on
   ``reconfigure``.

``OCF_TOOLS_DIR`` is a process-env machine preference (like
``DOCKER_CONTEXT``), deliberately not part of any harness: the
container never needs the source — the materialized content lives in
the config worktree.

Both resolution paths require a git repository (the template engine
reconstructs merge bases with ``git show``); a non-git source is a
hard error at ``init``/``reconfigure`` and a YELLOW note at
``launch``/``diff`` (fail-open: the project layer is already
materialized). A remote URL that differs from the spec's git spec is
only a note — forking a tool repo is a legitimate intent.
"""

import os
import subprocess
from pathlib import Path
from typing import List, Mapping, Optional, Tuple

from opencode_framework.agent.registry import ToolSpec
from opencode_framework.config import get_local_home
from opencode_framework.git_ops import run_git_command

# Process env variable holding the base directory of framework-managed
# tool-repo clones (default ~/.ocframework/tools).
TOOLS_DIR_ENV = "OCF_TOOLS_DIR"

# Suffix appended to the per-tool override variable name.
_SOURCE_SUFFIX = "_SOURCE"


def tool_source_env_name(tool: str) -> str:
    """Build the per-tool source override variable name.

    Args:
        tool: Tool name (e.g. "dsh-freehand").

    Returns:
        The variable name, e.g. ``OCF_DSH_FREEHAND_SOURCE``.
    """
    return f"OCF_{tool.upper().replace('-', '_')}{_SOURCE_SUFFIX}"


def default_tools_dir() -> Path:
    """Default base directory of framework-managed tool-repo clones."""
    return get_local_home() / ".ocframework" / "tools"


def tools_dir(env: Optional[Mapping[str, str]] = None) -> Path:
    """Resolve the tool-clone base directory.

    Args:
        env: Environment to read ``OCF_TOOLS_DIR`` from (defaults to
            the process environment).

    Returns:
        The absolute base directory for framework-managed clones.
    """
    source = os.environ if env is None else env
    override = str(source.get(TOOLS_DIR_ENV, "")).strip()
    if override:
        return Path(override).expanduser()
    return default_tools_dir()


def _is_git_repo(path: Path) -> bool:
    """Whether path is an existing git working tree."""
    if not path.is_dir():
        return False
    return (path / ".git").exists() or run_git_command(
        ["rev-parse", "--is-inside-work-tree"], cwd=path
    ).returncode == 0


def _git(args: List[str], cwd: Path, timeout: int = 120) -> subprocess.CompletedProcess:
    """Run a git command with captured output (fail-open)."""
    try:
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError) as e:
        return subprocess.CompletedProcess(
            args=["git", *args],
            returncode=-1,
            stdout="",
            stderr=str(e),
        )


def _remote_note(path: Path, git_spec: str) -> Optional[str]:
    """Note about a managed clone whose origin differs from the spec."""
    result = run_git_command(["remote", "get-url", "origin"], cwd=path)
    if result.returncode != 0:
        return None
    origin = result.stdout.strip()
    if origin and origin != git_spec:
        return (
            f"tool source at {path} tracks {origin}, the framework spec "
            f"pins {git_spec} (a fork is fine; fetches use the clone's own origin)"
        )
    return None


def resolve_source(
    spec: ToolSpec,
    env: Optional[Mapping[str, str]] = None,
    allow_clone: bool = True,
) -> Tuple[Optional[Path], List[str]]:
    """Resolve the local source repository of an external tool.

    Args:
        spec: ToolSpec carrying the ``ExternalContent``.
        env: Environment to read the overrides from (defaults to the
            process environment).
        allow_clone: Auto-clone the framework-managed clone when
            missing (init/reconfigure). Launch and diff pass False:
            they never touch the network.

    Returns:
        (source repository path, notes). The path is None when no
        usable source exists; the notes carry the reason (and
        soft warnings like a remote mismatch) for the caller to
        surface — as a hard error (init/reconfigure) or a warning
        (launch/diff).
    """
    content = spec.content_source
    if content is None:
        return None, [f"{spec.name} is a builtin profile; no external source"]
    notes: List[str] = []
    source_env = os.environ if env is None else env

    override = str(source_env.get(tool_source_env_name(spec.name), "")).strip()
    if override:
        path = Path(override).expanduser()
        if _is_git_repo(path):
            return path, notes
        return None, [
            f"{tool_source_env_name(spec.name)}={override} is not a git "
            "repository — the template engine needs one (git show) as "
            "its merge base"
        ]

    target = tools_dir(source_env) / spec.name
    if _is_git_repo(target):
        remote_note = _remote_note(target, content.git_spec)
        if remote_note:
            notes.append(remote_note)
        return target, notes

    if not allow_clone:
        return None, [
            f"no local source for {spec.name}: {target} is missing — run "
            "'ocframework reconfigure' (auto-clones) or set "
            f"{tool_source_env_name(spec.name)} to an existing clone"
        ]

    target.parent.mkdir(parents=True, exist_ok=True)
    result = _git(["clone", content.git_spec, str(target)], target.parent, timeout=600)
    if result.returncode != 0:
        detail = (result.stderr or "").strip().splitlines()
        return None, [
            f"failed to clone {content.git_spec} into {target}: "
            + (detail[-1] if detail else "git clone failed")
        ]
    return target, notes


def update_source(
    spec: ToolSpec,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[str], List[str]]:
    """Fetch and fast-forward the framework-managed source clone.

    Never touches an override source (``OCF_<TOOL>_SOURCE`` points at
    the developer's working clone — read-only by contract). The
    managed clone is only ever fast-forwarded: the framework never
    commits into it, so a non-ff outcome means someone worked inside
    it and gets a manual-resolution note instead of a reset.

    Args:
        spec: ToolSpec carrying the ``ExternalContent``.
        env: Environment to read the overrides from (defaults to the
            process environment).

    Returns:
        (new HEAD SHA or None when unchanged/failed, notes).
    """
    content = spec.content_source
    if content is None:
        return None, [f"{spec.name} is a builtin profile; nothing to fetch"]
    source_env = os.environ if env is None else env
    if str(source_env.get(tool_source_env_name(spec.name), "")).strip():
        return None, [
            f"{tool_source_env_name(spec.name)} override is active: the "
            "tool source is read-only, nothing fetched"
        ]
    target = tools_dir(source_env) / spec.name
    if not _is_git_repo(target):
        return None, [
            f"no managed tool source at {target}; re-run init or "
            "reconfigure to (re-)create it"
        ]
    before = run_git_command(["rev-parse", "HEAD"], cwd=target)
    before_sha = before.stdout.strip() if before.returncode == 0 else None
    pulled = _git(["pull", "--ff-only"], target, timeout=300)
    if pulled.returncode != 0:
        detail = (pulled.stderr or "").strip().splitlines()
        return None, [
            f"could not update the {spec.name} source at {target} "
            "(git pull --ff-only failed: "
            + (detail[-1] if detail else "unknown reason")
            + ") — resolve it manually or remove the directory to "
            "re-clone on the next reconfigure"
        ]
    after = run_git_command(["rev-parse", "HEAD"], cwd=target)
    after_sha = after.stdout.strip() if after.returncode == 0 else None
    if before_sha and after_sha and before_sha != after_sha:
        return after_sha, []
    return None, []
