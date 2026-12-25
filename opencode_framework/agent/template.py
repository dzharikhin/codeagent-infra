"""Project-layer template sync: materialize, drift, three-way merge.

The framework layer is gone as a runtime config layer. Framework-curated
project configuration lives in ``framework-config/<tool>/project-template/``
and is materialized into the tool's config worktree as ordinary tracked
project files (the project layer is mandatory). A lock file records the
single framework commit the template set was applied from; ``reconfigure``
three-way merges the current template into the worktree against that base,
and the user always wins conflicts.

Merge semantics per file (``.json``: recursive key-path merge, anything
else: ``git merge-file`` line-based with ``--ours`` favoring). The lock is
one SHA: the whole template set applies atomically, and the SHA advances
only when every managed file was processed (a held file keeps the old SHA
so the next sync re-drives to completion).
"""

import json
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from opencode_framework.agent.registry import ToolSpec
from opencode_framework.git_ops import (
    changed_files_between,
    commit_exists,
    head_commit,
    list_files_at_commit,
    read_file_at_commit,
    run_git_command,
)

TEMPLATE_LOCK_NAME = ".ocf-template.lock"
TEMPLATE_DIR_NAME = "project-template"

# FileSync.action values.
ACTION_UNCHANGED = "unchanged"
ACTION_ADDED = "added"
ACTION_FAST_FORWARD = "fast-forward"
ACTION_MERGED = "merged"
ACTION_KEPT = "kept"
ACTION_REMOVED = "removed"
ACTION_HELD = "held"

# Sentinel for keys absent from a mapping during JSON merging.
_MISSING = object()


@dataclass
class TemplateStaleness:
    """Detected drift between the locked and current framework template.

    Attributes:
        locked_commit: Framework commit the template was applied from.
        head_commit: Framework repo HEAD at check time.
        changed_files: Template files that differ between the two
            commits (worktree-relative paths, sorted).
    """

    locked_commit: str
    head_commit: str
    changed_files: List[str]


@dataclass
class FileSync:
    """Outcome of the template sync for one managed file."""

    relpath: str
    action: str
    detail: Optional[str] = None


@dataclass
class SyncReport:
    """Result of a template materialize/sync/drift run.

    Attributes:
        tool: Agent tool the template belongs to.
        base_commit: Effective base SHA (lock value; None when degraded
            — absent, unreadable, or unknown to the framework repo).
        degraded: True when the base could not be reconstructed and the
            run fell back to additive semantics (base = empty tree).
        head_commit: Framework repo HEAD at run time (None when the
            framework repo could not be resolved).
        complete: False when at least one managed file could not be
            processed; the lock is never advanced past a partial run.
        lock_written: True when this run created or advanced the lock.
        changed: True when the run would write (drift) or wrote (sync)
            at least one managed file.
        files: Per-file outcomes, sorted by relpath.
        warnings: Human-readable warnings for the caller to surface.
    """

    tool: str
    base_commit: Optional[str] = None
    degraded: bool = False
    head_commit: Optional[str] = None
    complete: bool = True
    lock_written: bool = False
    files: List[FileSync] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        """Whether any managed file has a content-changing outcome."""
        return any(
            entry.action
            in (ACTION_ADDED, ACTION_FAST_FORWARD, ACTION_MERGED, ACTION_REMOVED)
            for entry in self.files
        )


def template_prefix(spec: ToolSpec) -> str:
    """Repo-relative prefix of the tool's project template directory.

    Args:
        spec: ToolSpec providing the framework-config subdir.

    Returns:
        ``framework-config/<subdir>/project-template`` (no trailing
        slash).
    """
    return f"framework-config/{spec.framework_config_subdir}/{TEMPLATE_DIR_NAME}"


def template_dir_path(framework_repo: Path, spec: ToolSpec) -> Path:
    """Absolute path of the tool's project template directory.

    Args:
        framework_repo: Framework repository root.
        spec: ToolSpec providing the framework-config subdir.

    Returns:
        The template directory (may not exist).
    """
    return (
        framework_repo
        / "framework-config"
        / spec.framework_config_subdir
        / TEMPLATE_DIR_NAME
    )


def has_project_template(framework_repo: Path, spec: ToolSpec) -> bool:
    """Whether the tool ships a project template at all.

    Args:
        framework_repo: Framework repository root.
        spec: ToolSpec providing the framework-config subdir.

    Returns:
        True when the template directory exists and is non-empty.
    """
    template_dir = template_dir_path(framework_repo, spec)
    return template_dir.is_dir() and any(template_dir.iterdir())


def template_files(framework_repo: Path, spec: ToolSpec) -> List[str]:
    """List template files as worktree-relative paths.

    Args:
        framework_repo: Framework repository root.
        spec: ToolSpec providing the framework-config subdir.

    Returns:
        Sorted relative paths (template-dir-relative); empty when the
        tool ships no template.
    """
    template_dir = template_dir_path(framework_repo, spec)
    if not template_dir.is_dir():
        return []
    return sorted(
        str(path.relative_to(template_dir))
        for path in template_dir.rglob("*")
        if path.is_file()
    )


def _lock_path(config_dir: Path) -> Path:
    """Path of the template lock inside a config worktree."""
    return config_dir / TEMPLATE_LOCK_NAME


def read_template_lock(config_dir: Path) -> Optional[str]:
    """Read the locked framework commit from a config worktree.

    Args:
        config_dir: Config worktree directory.

    Returns:
        The locked full SHA, or None when the lock is absent,
        unreadable, or does not carry a usable commit value.
    """
    try:
        data = json.loads(_lock_path(config_dir).read_text())
    except (OSError, ValueError):
        return None
    if isinstance(data, dict):
        commit = data.get("framework_commit")
        if isinstance(commit, str) and commit:
            return commit
    return None


def write_template_lock(config_dir: Path, commit: str) -> None:
    """Write the template lock recording the applied framework commit.

    Args:
        config_dir: Config worktree directory.
        commit: Full framework repo SHA the template was applied from.
    """
    config_dir.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"framework_commit": commit}, indent=2) + "\n"
    _lock_path(config_dir).write_text(payload)


def materialize(
    framework_repo: Path,
    spec: ToolSpec,
    config_dir: Path,
) -> SyncReport:
    """Write missing template files into a config worktree (init path).

    Only-if-missing by design: existing files are never touched, so
    ``init --force`` and re-runs preserve user edits. The lock is
    created only when the worktree ends up matching the current
    template exactly (fresh init, or an old harness that happens to
    already carry the current content); otherwise the caller is warned
    to run ``reconfigure`` for the merge.

    Args:
        framework_repo: Framework repository root.
        spec: ToolSpec of the tool being initialized.
        config_dir: Config worktree directory.

    Returns:
        SyncReport with per-file outcomes.
    """
    report = SyncReport(tool=spec.name, head_commit=head_commit(framework_repo))
    if not has_project_template(framework_repo, spec):
        return report
    existing_lock = read_template_lock(config_dir)
    matches_template = True
    template_dir = template_dir_path(framework_repo, spec)
    for relpath in template_files(framework_repo, spec):
        try:
            theirs = _read_file(template_dir / relpath)
            ours = _read_file(config_dir / relpath)
        except OSError:
            matches_template = False
            report.files.append(FileSync(relpath, ACTION_HELD, detail="unreadable"))
            continue
        if theirs is None:
            matches_template = False
            report.warnings.append(f"{relpath}: unreadable template file")
            continue
        if ours is None:
            _write_worktree_file(config_dir, relpath, theirs)
            report.files.append(FileSync(relpath, ACTION_ADDED))
            continue
        if ours == theirs:
            report.files.append(FileSync(relpath, ACTION_UNCHANGED))
            continue
        matches_template = False
        report.files.append(
            FileSync(
                relpath,
                ACTION_KEPT,
                detail="differs from the current template; "
                "'ocframework reconfigure' merges it",
            )
        )
    if existing_lock is not None:
        return report
    if report.head_commit is None:
        report.warnings.append("framework repo HEAD unknown; template lock not written")
        return report
    if matches_template:
        write_template_lock(config_dir, report.head_commit)
        report.lock_written = True
    else:
        report.warnings.append(
            "some project files differ from the current template; the "
            "template lock was not written — run 'ocframework reconfigure' "
            "to merge them"
        )
    return report


def sync(
    framework_repo: Path,
    spec: ToolSpec,
    config_dir: Path,
    apply: bool = True,
) -> SyncReport:
    """Three-way merge the current template into a config worktree.

    The base is the locked framework commit reconstructed via git; a
    missing or unrecoverable lock degrades to additive semantics (base
    = empty tree). Conflicts resolve to the user's version and are
    reported. With ``apply=False`` nothing is written (drift preview);
    with ``apply=True`` the lock advances to framework HEAD only when
    every managed file was processed.

    Args:
        framework_repo: Framework repository root.
        spec: ToolSpec of the tool being synced.
        config_dir: Config worktree directory.
        apply: Write merged content when True; compute only when False.

    Returns:
        SyncReport with per-file outcomes and warnings.
    """
    report = SyncReport(tool=spec.name, head_commit=head_commit(framework_repo))
    if not has_project_template(framework_repo, spec):
        return report
    prefix = template_prefix(spec)
    lock = read_template_lock(config_dir)
    base_commit: Optional[str] = lock
    if lock is None:
        report.degraded = True
        base_commit = None
        report.warnings.append(
            "no template lock found; merging additively (base = empty)"
        )
    elif not commit_exists(lock, cwd=framework_repo):
        report.degraded = True
        base_commit = None
        report.warnings.append(
            f"locked template commit {lock[:12]} not found in the "
            "framework repo; merging additively (base = empty)"
        )
    report.base_commit = base_commit
    base_files: List[str] = (
        []
        if base_commit is None
        else [
            path[len(prefix) + 1 :]
            for path in list_files_at_commit(base_commit, prefix, framework_repo)
            if path.startswith(prefix + "/")
        ]
    )
    template_dir = template_dir_path(framework_repo, spec)
    theirs_files = template_files(framework_repo, spec)
    theirs_set = set(theirs_files)
    managed = sorted(set(base_files) | set(theirs_files))
    complete = True
    wrote_any = False
    for relpath in managed:
        try:
            ours = _read_file(config_dir / relpath)
            theirs = (
                _read_file(template_dir / relpath) if relpath in theirs_set else None
            )
        except OSError:
            report.files.append(
                FileSync(relpath, ACTION_HELD, detail="unreadable worktree file")
            )
            report.warnings.append(
                f"{relpath}: unreadable; file held, lock not advanced"
            )
            complete = False
            continue
        base = (
            None
            if base_commit is None
            else read_file_at_commit(base_commit, f"{prefix}/{relpath}", framework_repo)
        )
        new_content, entry, notes = _sync_file(
            relpath, ours, base, theirs, framework_repo
        )
        report.files.append(entry)
        report.warnings.extend(f"{relpath}: {note}" for note in notes)
        if entry.action == ACTION_HELD:
            complete = False
            continue
        if not apply:
            continue
        if entry.action == ACTION_REMOVED:
            target = config_dir / relpath
            if target.exists():
                target.unlink()
                wrote_any = True
        elif new_content is not None:
            _write_worktree_file(config_dir, relpath, new_content)
            wrote_any = True
    report.complete = complete
    if not apply:
        return report
    if complete and report.head_commit is not None and lock != report.head_commit:
        write_template_lock(config_dir, report.head_commit)
        report.lock_written = True
    elif not complete:
        report.warnings.append(
            "sync incomplete: the template lock was not advanced; fix the "
            "held file(s) and re-run 'ocframework reconfigure'"
        )
    elif report.head_commit is None:
        report.warnings.append("framework repo HEAD unknown; lock not advanced")
    if wrote_any:
        report.warnings.append(
            f"project layer updated — commit it when reviewed, e.g.: git -C "
            f"{config_dir.name} add -A && git -C {config_dir.name} commit "
            f"-m 'ocframework: template {spec.name} sync'"
        )
    return report


def template_staleness(
    framework_repo: Path,
    spec: ToolSpec,
    config_dir: Path,
) -> Optional[TemplateStaleness]:
    """Check whether the framework's template moved past the project lock.

    Compares the locked framework commit with the repo HEAD through
    ``git diff <lock> <head> -- <template prefix>``, so framework
    commits that do not touch the tool's template do not count as
    drift. Fail-open: a missing lock, an unknown HEAD or a lost SHA
    yield None (launch's mandatory-layer validation owns the
    missing-lock hard error).

    Args:
        framework_repo: Framework repository root.
        spec: ToolSpec of the selected tool.
        config_dir: Config worktree directory carrying the lock.

    Returns:
        TemplateStaleness when the template content differs between the
        locked and current commits; None when fresh or undecidable.
    """
    if not has_project_template(framework_repo, spec):
        return None
    head = head_commit(framework_repo)
    if head is None:
        return None
    lock = read_template_lock(config_dir)
    if lock is None or lock == head:
        return None
    if not commit_exists(lock, cwd=framework_repo):
        return None
    prefix = template_prefix(spec)
    changed = changed_files_between(lock, head, prefix, framework_repo)
    changed_files = sorted(
        path[len(prefix) + 1 :] for path in changed if path.startswith(prefix + "/")
    )
    if not changed_files:
        return None
    return TemplateStaleness(
        locked_commit=lock,
        head_commit=head,
        changed_files=changed_files,
    )


def _sync_file(
    relpath: str,
    ours: Optional[str],
    base: Optional[str],
    theirs: Optional[str],
    framework_repo: Path,
) -> Tuple[Optional[str], FileSync, List[str]]:
    """Compute one managed file's outcome from the (ours, base, theirs) triple.

    Args:
        relpath: Worktree-relative path of the file.
        ours: Current worktree content (None when absent).
        base: Template content at the locked commit (None when absent
            or degraded).
        theirs: Current template content (None when the template no
            longer ships the file).
        framework_repo: Framework repository root (text merges run
            git merge-file from here).

    Returns:
        (new content or None to keep the file as-is, FileSync outcome,
        warning notes).
    """
    if ours is None:
        if theirs is not None and base is None:
            return theirs, FileSync(relpath, ACTION_ADDED), []
        if theirs is None and base is not None:
            # Deleted by the user and dropped by the template: nothing
            # to do either way.
            return None, FileSync(relpath, ACTION_REMOVED, detail="already absent"), []
        if theirs is not None and base is not None:
            return (
                None,
                FileSync(
                    relpath,
                    ACTION_KEPT,
                    detail="absent from the worktree (deleted?); template "
                    "still provides it — restore manually or delete the "
                    "template row",
                ),
                [],
            )
        return None, FileSync(relpath, ACTION_UNCHANGED, detail="absent everywhere"), []
    if theirs is None:
        if base is None:
            return (
                None,
                FileSync(relpath, ACTION_KEPT, detail="unmanaged by the template"),
                [],
            )
        if ours == base:
            return None, FileSync(relpath, ACTION_REMOVED), []
        return (
            None,
            FileSync(
                relpath,
                ACTION_KEPT,
                detail="removed from the template but modified locally",
            ),
            [],
        )
    if ours == theirs:
        return None, FileSync(relpath, ACTION_UNCHANGED), []
    if base is not None and ours == base:
        return theirs, FileSync(relpath, ACTION_FAST_FORWARD), []
    if base is not None and theirs == base:
        return (
            None,
            FileSync(
                relpath, ACTION_KEPT, detail="modified locally; template unchanged"
            ),
            [],
        )
    if relpath.endswith(".json"):
        return _merge_json_file(relpath, ours, base, theirs)
    return _merge_text_file(relpath, ours, base, theirs, framework_repo)


def _merge_json_file(
    relpath: str,
    ours: str,
    base: Optional[str],
    theirs: str,
) -> Tuple[Optional[str], FileSync, List[str]]:
    """Three-way merge one JSON file via recursive key-path merge."""
    try:
        ours_value = json.loads(ours)
        theirs_value = json.loads(theirs)
    except ValueError as e:
        return (
            None,
            FileSync(relpath, ACTION_HELD, detail="not valid JSON"),
            [f"could not parse as JSON ({e}); file held, lock not advanced"],
        )
    base_value: Dict[str, object] = {}
    if base is not None:
        try:
            parsed_base = json.loads(base)
        except ValueError:
            parsed_base = {}
        if isinstance(parsed_base, dict):
            base_value = parsed_base
    if not isinstance(ours_value, dict) or not isinstance(theirs_value, dict):
        return (
            None,
            FileSync(relpath, ACTION_HELD, detail="top level is not a JSON object"),
            ["top level must be a JSON object; file held, lock not advanced"],
        )
    merged, conflicts, changes = _merge_maps(ours_value, base_value, theirs_value)
    if changes == 0:
        detail = "local version kept"
        if conflicts:
            detail += f"; {conflicts} template change(s) conflicted and were "
            detail += "resolved to the local version"
        return None, FileSync(relpath, ACTION_KEPT, detail=detail), []
    text = json.dumps(merged, indent=2, ensure_ascii=False) + "\n"
    detail_bits = [f"{changes} key change(s) applied"]
    if conflicts:
        detail_bits.append(f"{conflicts} conflict(s) resolved to the local version")
    return text, FileSync(relpath, ACTION_MERGED, detail="; ".join(detail_bits)), []


def _merge_maps(
    ours: Dict[str, object],
    base: Dict[str, object],
    theirs: Dict[str, object],
) -> Tuple[Dict[str, object], int, int]:
    """Recursive three-way dict merge, user-wins on conflicts.

    Args:
        ours: Parsed current worktree object.
        base: Parsed template-at-lock object ({} in degraded mode).
        theirs: Parsed current template object.

    Returns:
        (merged object, conflict count, change count). A change is any
        applied template addition, update, or removal; a conflict is a
        hunk where both sides changed and the local version won.
    """
    merged = dict(ours)
    conflicts = 0
    changes = 0
    keys = set(ours) | set(base) | set(theirs)
    for key in sorted(keys):
        ours_v = ours.get(key, _MISSING)
        base_v = base.get(key, _MISSING)
        theirs_v = theirs.get(key, _MISSING)
        if theirs_v is _MISSING:
            if ours_v is _MISSING:
                continue
            if base_v is not _MISSING and ours_v == base_v:
                del merged[key]
                changes += 1
            # else: locally added or locally modified — keep.
            continue
        if ours_v is _MISSING:
            if base_v is _MISSING:
                merged[key] = theirs_v
                changes += 1
            else:
                # Deleted locally; the template still provides it. The
                # user wins: the key stays deleted.
                conflicts += 1
            continue
        if base_v is not _MISSING and ours_v == base_v:
            if theirs_v != base_v:
                merged[key] = theirs_v
                changes += 1
            continue
        if theirs_v == base_v or ours_v == theirs_v:
            continue
        if isinstance(ours_v, dict) and isinstance(theirs_v, dict):
            base_map = base_v if isinstance(base_v, dict) else {}
            sub, sub_conflicts, sub_changes = _merge_maps(ours_v, base_map, theirs_v)
            merged[key] = sub
            conflicts += sub_conflicts
            changes += sub_changes
            continue
        conflicts += 1
    return merged, conflicts, changes


def _merge_text_file(
    relpath: str,
    ours: str,
    base: Optional[str],
    theirs: str,
    framework_repo: Path,
) -> Tuple[Optional[str], FileSync, List[str]]:
    """Three-way merge one text file via ``git merge-file --ours``.

    Non-conflicting template changes merge in; conflicting hunks keep
    the local version.
    """
    merged, conflicts = _git_merge_file(ours, base or "", theirs, framework_repo)
    if merged is None:
        return (
            None,
            FileSync(relpath, ACTION_HELD, detail="git merge-file failed"),
            ["text merge failed; file held, lock not advanced"],
        )
    if conflicts == 0:
        return (
            merged,
            FileSync(relpath, ACTION_MERGED, detail="template changes applied"),
            [],
        )
    if merged == ours:
        return (
            None,
            FileSync(
                relpath,
                ACTION_KEPT,
                detail=f"{conflicts} template change(s) conflicted; local kept",
            ),
            [],
        )
    detail = f"merged with {conflicts} conflicted hunk(s) resolved to the local version"
    return merged, FileSync(relpath, ACTION_MERGED, detail=detail), []


def _git_merge_file(
    ours: str,
    base: str,
    theirs: str,
    framework_repo: Path,
) -> Tuple[Optional[str], int]:
    """Run ``git merge-file`` over three text buffers.

    Two passes: without ``--ours`` to count conflicts (its exit status
    is the conflict count), then with ``--ours`` for the favored
    content — ``--ours`` resolves conflicts, so its own exit status is
    always 0 and cannot serve as the count.

    Args:
        ours: Local content (wins conflicts).
        base: Common ancestor content ("" when unknown).
        theirs: Template content.
        framework_repo: Repository the command runs in.

    Returns:
        (merged text, conflict count); merged is None on git failure.
    """
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        ours_path = tmp_dir / "ours"
        base_path = tmp_dir / "base"
        theirs_path = tmp_dir / "theirs"
        ours_path.write_text(ours)
        base_path.write_text(base)
        theirs_path.write_text(theirs)
        count = run_git_command(
            [
                "merge-file",
                "-q",
                "-p",
                str(ours_path),
                str(base_path),
                str(theirs_path),
            ],
            cwd=framework_repo,
        )
        favored = run_git_command(
            [
                "merge-file",
                "--ours",
                "-q",
                "-p",
                str(ours_path),
                str(base_path),
                str(theirs_path),
            ],
            cwd=framework_repo,
        )
    if favored.returncode < 0 or count.returncode < 0:
        return None, 0
    # The unfavored run's exit status is the number of conflicts.
    conflicts = max(count.returncode, 0)
    return favored.stdout, conflicts


def _read_file(path: Path) -> Optional[str]:
    """Read a text file.

    Args:
        path: File to read.

    Returns:
        File content, or None when the file does not exist.

    Raises:
        OSError: When the file exists but cannot be read (callers turn
            this into a held outcome rather than overwriting).
    """
    if not path.exists():
        return None
    return path.read_text()


def _write_worktree_file(config_dir: Path, relpath: str, content: str) -> None:
    """Write one worktree file, creating parent directories."""
    target = config_dir / relpath
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)
