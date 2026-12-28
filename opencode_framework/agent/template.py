"""Project-layer template sync: materialize, drift, three-way merge.

The framework layer is gone as a runtime config layer. Project
configuration is materialized into the tool's config worktree as
ordinary tracked project files (the project layer is mandatory). A
lock file records the single source commit the template set was
applied from; ``reconfigure`` three-way merges the current template
into the worktree against that base, and the user always wins
conflicts.

The engine is source-agnostic: it works against one source repository
plus a path view of it (:class:`TemplateSource`). Builtin profiles
(opencode, qwen) read the framework repo under
``framework-config/<tool>/project-template/`` — every file under the
prefix. External flavors (dsh-freehand) read the tool repository's
clone against an explicit declared path list, so the tool repo's own
README and state stay out of the project layer.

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
    read_file_at_commit,
    run_git_command,
)

TEMPLATE_LOCK_NAME = ".ocf-template.lock"
TEMPLATE_DIR_NAME = "project-template"

# Lock keys. ``source_commit`` is canonical (the SHA of whatever
# repository the content was materialized from — framework repo for
# builtin profiles, tool repo for external flavors); locks written by
# older framework versions carry ``framework_commit`` and are still
# honored (dual read), degrading honestly when the SHA does not exist
# in the actual source repository.
LOCK_SOURCE_KEY = "source_commit"
LOCK_LEGACY_KEY = "framework_commit"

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
    """Detected drift between the locked and current source template.

    Attributes:
        locked_commit: Source commit the template was applied from.
        head_commit: Source repo HEAD at check time.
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
            — absent, unreadable, or unknown to the source repo).
        degraded: True when the base could not be reconstructed and the
            run fell back to additive semantics (base = empty tree).
        head_commit: Source repo HEAD at run time (None when the
            source repo could not be resolved).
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


@dataclass(frozen=True)
class TemplateSource:
    """Path view of one source repository for a tool's project layer.

    Builtin profiles: the framework repository, ``prefix`` pointing at
    ``framework-config/<tool>/project-template`` and every file under
    it managed (empty ``declared_paths``). External flavors: the tool
    repository clone, ``prefix`` "" (repo root) and an explicit
    declared path list — a declared entry may be a file or a directory
    (materialized recursively); everything else in the repository
    (README, state, dotfiles) stays out of the project layer.
    """

    repo: Path
    prefix: str = ""
    declared_paths: Tuple[str, ...] = ()

    def _repo_relpath(self, relpath: str) -> str:
        """Map a worktree-relative path to a repo-relative blob path."""
        if self.prefix:
            return f"{self.prefix}/{relpath}"
        return relpath

    def worktree_file(self, relpath: str) -> Path:
        """Path of one managed file in the source repository worktree."""
        return self.repo / self._repo_relpath(relpath)

    def worktree_files(self) -> List[str]:
        """Sorted worktree-relative paths the source currently ships.

        Empty when the source ships nothing (the tool has no project
        template / the declared paths are all absent).
        """
        if not self.declared_paths:
            template_dir = self.repo / self.prefix
            if not template_dir.is_dir():
                return []
            return sorted(
                str(path.relative_to(template_dir))
                for path in template_dir.rglob("*")
                if path.is_file()
            )
        found: List[str] = []
        for declared in self.declared_paths:
            path = self.repo / declared
            if path.is_file():
                found.append(declared)
            elif path.is_dir():
                found.extend(
                    str(entry.relative_to(self.repo))
                    for entry in path.rglob("*")
                    if entry.is_file()
                )
        return sorted(set(found))

    def files_at_commit(self, commit: str) -> List[str]:
        """Sorted worktree-relative blob paths under the source's paths."""
        result = run_git_command(
            ["ls-tree", "-r", "--name-only", commit, "--", *self.diff_pathspecs()],
            cwd=self.repo,
        )
        if result.returncode != 0:
            return []
        paths = [line for line in result.stdout.splitlines() if line.strip()]
        return sorted(self.to_worktree_relpaths(paths))

    def to_worktree_relpaths(self, paths: List[str]) -> List[str]:
        """Map repo-relative blob paths to worktree-relative paths.

        Builtin sources strip the template prefix; external sources
        (prefix "") pass paths through. Paths outside the prefix (or
        outside the declared set — best-effort here) are dropped.
        """
        if not self.prefix:
            return list(paths)
        marker = self.prefix + "/"
        return [path[len(marker) :] for path in paths if path.startswith(marker)]

    def read_at_commit(self, commit: str, relpath: str) -> Optional[str]:
        """Read one managed file's blob content at a commit (fail-open)."""
        return read_file_at_commit(commit, self._repo_relpath(relpath), self.repo)

    def diff_pathspecs(self) -> List[str]:
        """Git pathspecs covering every managed path of this source."""
        if self.prefix:
            return [self.prefix]
        return list(self.declared_paths)


def template_source(spec: ToolSpec, source_repo: Path) -> TemplateSource:
    """Build the template source view of a repository for one tool.

    Args:
        spec: ToolSpec whose ``content_source`` selects the view.
        source_repo: Source repository root (framework repo for
            builtin profiles, the tool repo clone for external
            flavors).

    Returns:
        The TemplateSource view; callers surface the empty-file case
        (no project template) themselves.
    """
    content = spec.content_source
    if content is None:
        prefix = f"framework-config/{spec.framework_config_subdir}/{TEMPLATE_DIR_NAME}"
        return TemplateSource(repo=source_repo, prefix=prefix)
    return TemplateSource(
        repo=source_repo,
        prefix="",
        declared_paths=tuple(content.paths),
    )


def has_project_template(source_repo: Path, spec: ToolSpec) -> bool:
    """Whether the source currently ships project content for the tool.

    Args:
        source_repo: Source repository root (framework or tool repo).
        spec: ToolSpec providing the content-source view.

    Returns:
        True when the source ships at least one managed file.
    """
    return bool(template_source(spec, source_repo).worktree_files())


def _lock_path(config_dir: Path) -> Path:
    """Path of the template lock inside a config worktree."""
    return config_dir / TEMPLATE_LOCK_NAME


def read_template_lock(config_dir: Path) -> Optional[str]:
    """Read the locked source commit from a config worktree.

    Args:
        config_dir: Config worktree directory.

    Returns:
        The locked full SHA, or None when the lock is absent,
        unreadable, or does not carry a usable commit value. The
        canonical ``source_commit`` key is preferred; locks written by
        older framework versions (``framework_commit``) are still
        honored.
    """
    try:
        data = json.loads(_lock_path(config_dir).read_text())
    except (OSError, ValueError):
        return None
    if isinstance(data, dict):
        commit = data.get(LOCK_SOURCE_KEY)
        if not (isinstance(commit, str) and commit):
            commit = data.get(LOCK_LEGACY_KEY)
        if isinstance(commit, str) and commit:
            return commit
    return None


def write_template_lock(config_dir: Path, commit: str) -> None:
    """Write the template lock recording the applied source commit.

    Args:
        config_dir: Config worktree directory.
        commit: Full SHA of the source repository (framework repo for
            builtin profiles, tool repo for external flavors) the
            template was applied from.
    """
    config_dir.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({LOCK_SOURCE_KEY: commit}, indent=2) + "\n"
    _lock_path(config_dir).write_text(payload)


def materialize(
    source_repo: Path,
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
        source_repo: Source repository root (framework repo for
            builtin profiles, tool repo clone for external flavors).
        spec: ToolSpec of the tool being initialized.
        config_dir: Config worktree directory.

    Returns:
        SyncReport with per-file outcomes.
    """
    report = SyncReport(tool=spec.name, head_commit=head_commit(source_repo))
    source = template_source(spec, source_repo)
    theirs_files = source.worktree_files()
    if not theirs_files:
        return report
    existing_lock = read_template_lock(config_dir)
    matches_template = True
    for relpath in theirs_files:
        try:
            theirs = _read_file(source.worktree_file(relpath))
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
        report.warnings.append("source repo HEAD unknown; template lock not written")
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
    source_repo: Path,
    spec: ToolSpec,
    config_dir: Path,
    apply: bool = True,
) -> SyncReport:
    """Three-way merge the current template into a config worktree.

    The base is the locked source commit reconstructed via git; a
    missing or unrecoverable lock degrades to additive semantics (base
    = empty tree). Conflicts resolve to the user's version and are
    reported. With ``apply=False`` nothing is written (drift preview);
    with ``apply=True`` the lock advances to the source HEAD only when
    every managed file was processed.

    Args:
        source_repo: Source repository root (framework repo for
            builtin profiles, tool repo clone for external flavors).
        spec: ToolSpec of the tool being synced.
        config_dir: Config worktree directory.
        apply: Write merged content when True; compute only when False.

    Returns:
        SyncReport with per-file outcomes and warnings.
    """
    report = SyncReport(tool=spec.name, head_commit=head_commit(source_repo))
    source = template_source(spec, source_repo)
    theirs_files = source.worktree_files()
    if not theirs_files:
        return report
    lock = read_template_lock(config_dir)
    base_commit: Optional[str] = lock
    if lock is None:
        report.degraded = True
        base_commit = None
        report.warnings.append(
            "no template lock found; merging additively (base = empty)"
        )
    elif not commit_exists(lock, cwd=source_repo):
        report.degraded = True
        base_commit = None
        report.warnings.append(
            f"locked template commit {lock[:12]} not found in the "
            "source repo; merging additively (base = empty)"
        )
    report.base_commit = base_commit
    base_files: List[str] = (
        [] if base_commit is None else source.files_at_commit(base_commit)
    )
    theirs_set = set(theirs_files)
    managed = sorted(set(base_files) | set(theirs_files))
    complete = True
    wrote_any = False
    for relpath in managed:
        try:
            ours = _read_file(config_dir / relpath)
            theirs = (
                _read_file(source.worktree_file(relpath))
                if relpath in theirs_set
                else None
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
            None if base_commit is None else source.read_at_commit(base_commit, relpath)
        )
        new_content, entry, notes = _sync_file(relpath, ours, base, theirs, source_repo)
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
        report.warnings.append("source repo HEAD unknown; lock not advanced")
    if wrote_any:
        report.warnings.append(
            f"project layer updated — commit it when reviewed, e.g.: git -C "
            f"{config_dir.name} add -A && git -C {config_dir.name} commit "
            f"-m 'ocframework: template {spec.name} sync'"
        )
    return report


def template_staleness(
    source_repo: Path,
    spec: ToolSpec,
    config_dir: Path,
) -> Optional[TemplateStaleness]:
    """Check whether the source's template moved past the project lock.

    Compares the locked source commit with the repo HEAD through
    ``git diff <lock> <head> -- <source pathspecs>``, so source
    commits that do not touch the tool's template paths do not count
    as drift. Fail-open: a missing lock, an unknown HEAD or a lost SHA
    yield None (launch's mandatory-layer validation owns the
    missing-lock hard error).

    Args:
        source_repo: Source repository root (framework repo for
            builtin profiles, tool repo clone for external flavors).
        spec: ToolSpec of the selected tool.
        config_dir: Config worktree directory carrying the lock.

    Returns:
        TemplateStaleness when the template content differs between the
        locked and current commits; None when fresh or undecidable.
    """
    source = template_source(spec, source_repo)
    if not source.worktree_files():
        return None
    head = head_commit(source_repo)
    if head is None:
        return None
    lock = read_template_lock(config_dir)
    if lock is None or lock == head:
        return None
    if not commit_exists(lock, cwd=source_repo):
        return None
    changed = changed_files_between(lock, head, source.diff_pathspecs(), source_repo)
    changed_files = sorted(source.to_worktree_relpaths(changed))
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
    source_repo: Path,
) -> Tuple[Optional[str], FileSync, List[str]]:
    """Compute one managed file's outcome from the (ours, base, theirs) triple.

    Args:
        relpath: Worktree-relative path of the file.
        ours: Current worktree content (None when absent).
        base: Template content at the locked commit (None when absent
            or degraded).
        theirs: Current template content (None when the template no
            longer ships the file).
        source_repo: Source repository the text merge runs git
            merge-file in.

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
    return _merge_text_file(relpath, ours, base, theirs, source_repo)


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
    source_repo: Path,
) -> Tuple[Optional[str], FileSync, List[str]]:
    """Three-way merge one text file via ``git merge-file --ours``.

    Non-conflicting template changes merge in; conflicting hunks keep
    the local version.
    """
    merged, conflicts = _git_merge_file(ours, base or "", theirs, source_repo)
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
    source_repo: Path,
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
        source_repo: Repository the command runs in.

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
            cwd=source_repo,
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
            cwd=source_repo,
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
