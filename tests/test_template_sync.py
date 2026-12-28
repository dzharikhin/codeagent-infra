"""Tests for the project-layer template sync engine."""

import json
import shutil
import subprocess
from pathlib import Path
from typing import Optional

import pytest

from opencode_framework.agent.registry import get_tool_spec
from opencode_framework.agent.template import (
    ACTION_ADDED,
    ACTION_FAST_FORWARD,
    ACTION_HELD,
    ACTION_KEPT,
    ACTION_MERGED,
    ACTION_REMOVED,
    TEMPLATE_LOCK_NAME,
    has_project_template,
    materialize,
    read_template_lock,
    sync,
    template_source,
    template_staleness,
    write_template_lock,
)
from opencode_framework.git_ops import head_commit

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None,
    reason="git not installed",
)


def _git(repo: Path, *args: str) -> None:
    """Run a git command in repo, failing the test on non-zero exit."""
    subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )


def _commit_all(repo: Path, message: str) -> str:
    """Stage everything in repo, commit (allowing empty), return the SHA."""
    _git(repo, "add", "-A")
    _git(
        repo,
        "-c",
        "commit.gpgsign=false",
        "commit",
        "--allow-empty",
        "-m",
        message,
    )
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


@pytest.fixture
def framework_repo(tmp_path: Path) -> Path:
    """Framework repository shipping an opencode project template."""
    repo = tmp_path / "framework"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    template = repo / "framework-config" / "opencode" / "project-template"
    template.mkdir(parents=True)
    (template / "config.json").write_text(
        json.dumps({"model": "glm-5.3", "plugin": "cost-guard"}, indent=2) + "\n"
    )
    (template / "NOTES.md").write_text("# Template notes\n\nbody\n")
    _commit_all(repo, "Initial template")
    return repo


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    """Plain config worktree directory (the engine needs no worktree)."""
    config = tmp_path / "harness" / ".opencode"
    config.mkdir(parents=True)
    return config


def _update_template(repo: Path, relpath: str, content: str) -> str:
    """Change one template file, commit, return the new HEAD SHA."""
    path = repo / "framework-config" / "opencode" / "project-template" / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return _commit_all(repo, f"Update template: {relpath}")


def _write(config_dir: Path, relpath: str, content: str) -> None:
    """Write one file into the config worktree."""
    target = config_dir / relpath
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)


def _read(config_dir: Path, relpath: str) -> Optional[str]:
    """Read one file from the config worktree (None when absent)."""
    path = config_dir / relpath
    return path.read_text() if path.exists() else None


def _action(report, relpath: str) -> str:
    """Action reported for one managed file."""
    for entry in report.files:
        if entry.relpath == relpath:
            return entry.action
    raise AssertionError(f"no report entry for {relpath}: {report.files}")


class TestHasProjectTemplate:
    def test_true_when_template_dir_non_empty(self, framework_repo: Path):
        spec = get_tool_spec("opencode")
        assert has_project_template(framework_repo, spec) is True

    def test_false_when_template_dir_missing(self, tmp_path: Path):
        spec = get_tool_spec("opencode")
        assert has_project_template(tmp_path, spec) is False


class TestTemplateLock:
    def test_roundtrip(self, config_dir: Path):
        write_template_lock(config_dir, "abc123")
        assert read_template_lock(config_dir) == "abc123"

    def test_missing_lock_reads_none(self, config_dir: Path):
        assert read_template_lock(config_dir) is None

    def test_unreadable_lock_reads_none(self, config_dir: Path):
        (config_dir / TEMPLATE_LOCK_NAME).write_text("not json")
        assert read_template_lock(config_dir) is None

    def test_roundtrip_writes_source_commit_key(self, config_dir: Path):
        write_template_lock(config_dir, "abc123")
        import json

        data = json.loads((config_dir / TEMPLATE_LOCK_NAME).read_text())
        assert data == {"source_commit": "abc123"}

    def test_legacy_framework_commit_is_dual_read(self, config_dir: Path):
        (config_dir / TEMPLATE_LOCK_NAME).write_text(
            '{"framework_commit": "legacy-sha"}\n'
        )
        assert read_template_lock(config_dir) == "legacy-sha"

    def test_source_commit_wins_over_legacy_key(self, config_dir: Path):
        (config_dir / TEMPLATE_LOCK_NAME).write_text(
            '{"framework_commit": "legacy-sha", "source_commit": "new-sha"}\n'
        )
        assert read_template_lock(config_dir) == "new-sha"


class TestMaterialize:
    def test_fresh_init_writes_files_and_lock(
        self, framework_repo: Path, config_dir: Path
    ):
        report = materialize(framework_repo, get_tool_spec("opencode"), config_dir)
        assert _action(report, "config.json") == ACTION_ADDED
        assert _action(report, "NOTES.md") == ACTION_ADDED
        assert _read(config_dir, "config.json") is not None
        lock = read_template_lock(config_dir)
        assert lock is not None and len(lock) >= 40

    def test_existing_files_never_touched(self, framework_repo: Path, config_dir: Path):
        _write(config_dir, "config.json", '{"model": "custom"}')
        report = materialize(framework_repo, get_tool_spec("opencode"), config_dir)
        assert _action(report, "config.json") == ACTION_KEPT
        assert _read(config_dir, "config.json") == '{"model": "custom"}'
        assert read_template_lock(config_dir) is None
        assert any("reconfigure" in w for w in report.warnings)

    def test_matching_existing_files_adopt_lock(
        self, framework_repo: Path, config_dir: Path
    ):
        template = framework_repo / "framework-config" / "opencode" / "project-template"
        for path in template.iterdir():
            _write(config_dir, path.name, path.read_text())
        report = materialize(framework_repo, get_tool_spec("opencode"), config_dir)
        assert read_template_lock(config_dir) is not None
        assert all(entry.action == "unchanged" for entry in report.files)

    def test_existing_lock_is_never_clobbered(
        self, framework_repo: Path, config_dir: Path
    ):
        write_template_lock(config_dir, "deadbeef" * 5)
        materialize(framework_repo, get_tool_spec("opencode"), config_dir)
        assert read_template_lock(config_dir) == "deadbeef" * 5


class TestSyncRules:
    def test_fast_forward_untouched_file(self, framework_repo: Path, config_dir: Path):
        spec = get_tool_spec("opencode")
        materialize(framework_repo, spec, config_dir)
        _update_template(framework_repo, "config.json", '{"model": "updated"}\n')
        report = sync(framework_repo, spec, config_dir, apply=True)
        assert _action(report, "config.json") == ACTION_FAST_FORWARD
        assert _read(config_dir, "config.json") == '{"model": "updated"}\n'
        assert report.lock_written is True

    def test_user_modified_template_unchanged(
        self, framework_repo: Path, config_dir: Path
    ):
        spec = get_tool_spec("opencode")
        materialize(framework_repo, spec, config_dir)
        _write(config_dir, "NOTES.md", "# My local notes\n")
        report = sync(framework_repo, spec, config_dir, apply=True)
        assert _action(report, "NOTES.md") == ACTION_KEPT
        assert _read(config_dir, "NOTES.md") == "# My local notes\n"

    def test_new_template_file_is_added(self, framework_repo: Path, config_dir: Path):
        spec = get_tool_spec("opencode")
        materialize(framework_repo, spec, config_dir)
        _update_template(framework_repo, "extra.json", '{"new": true}\n')
        report = sync(framework_repo, spec, config_dir, apply=True)
        assert _action(report, "extra.json") == ACTION_ADDED
        assert _read(config_dir, "extra.json") == '{"new": true}\n'

    def test_removed_template_file_deleted_when_untouched(
        self, framework_repo: Path, config_dir: Path
    ):
        spec = get_tool_spec("opencode")
        materialize(framework_repo, spec, config_dir)
        _git(
            framework_repo,
            "rm",
            "-q",
            "framework-config/opencode/project-template/NOTES.md",
        )
        _commit_all(framework_repo, "Remove NOTES.md from template")
        report = sync(framework_repo, spec, config_dir, apply=True)
        assert _action(report, "NOTES.md") == ACTION_REMOVED
        assert _read(config_dir, "NOTES.md") is None

    def test_removed_template_file_kept_when_modified(
        self, framework_repo: Path, config_dir: Path
    ):
        spec = get_tool_spec("opencode")
        materialize(framework_repo, spec, config_dir)
        _write(config_dir, "NOTES.md", "# My local notes\n")
        _git(
            framework_repo,
            "rm",
            "-q",
            "framework-config/opencode/project-template/NOTES.md",
        )
        _commit_all(framework_repo, "Remove NOTES.md from template")
        report = sync(framework_repo, spec, config_dir, apply=True)
        assert _action(report, "NOTES.md") == ACTION_KEPT
        assert _read(config_dir, "NOTES.md") == "# My local notes\n"

    def test_user_file_at_new_template_path_is_user_wins(
        self, framework_repo: Path, config_dir: Path
    ):
        spec = get_tool_spec("opencode")
        materialize(framework_repo, spec, config_dir)
        _write(config_dir, "extra.json", '{"mine": 1}\n')
        _update_template(framework_repo, "extra.json", '{"new": true}\n')
        report = sync(framework_repo, spec, config_dir, apply=True)
        assert _action(report, "extra.json") == ACTION_MERGED
        content = json.loads(_read(config_dir, "extra.json") or "{}")
        assert content == {"mine": 1, "new": True}

    def test_user_deleted_file_stays_deleted(
        self, framework_repo: Path, config_dir: Path
    ):
        spec = get_tool_spec("opencode")
        materialize(framework_repo, spec, config_dir)
        (config_dir / "NOTES.md").unlink()
        _update_template(framework_repo, "NOTES.md", "# Updated notes\n")
        report = sync(framework_repo, spec, config_dir, apply=True)
        assert _action(report, "NOTES.md") == ACTION_KEPT
        assert _read(config_dir, "NOTES.md") is None


class TestJsonMerge:
    def test_nonconflicting_keys_merge_and_conflicts_user_wins(
        self, framework_repo: Path, config_dir: Path
    ):
        spec = get_tool_spec("opencode")
        materialize(framework_repo, spec, config_dir)
        # Local edit to one key; template edits another key and adds one.
        _write(
            config_dir,
            "config.json",
            json.dumps({"model": "user-model", "plugin": "cost-guard"}, indent=2)
            + "\n",
        )
        _update_template(
            framework_repo,
            "config.json",
            json.dumps(
                {"model": "glm-5.3", "plugin": "cost-guard-v2", "added": 1}, indent=2
            )
            + "\n",
        )
        report = sync(framework_repo, spec, config_dir, apply=True)
        assert _action(report, "config.json") == ACTION_MERGED
        content = json.loads(_read(config_dir, "config.json") or "{}")
        # Conflict: both changed "model" — the local version wins.
        assert content["model"] == "user-model"
        # Non-conflicting template change and addition land.
        assert content["plugin"] == "cost-guard-v2"
        assert content["added"] == 1

    def test_template_removed_key_dropped_when_untouched(
        self, framework_repo: Path, config_dir: Path
    ):
        spec = get_tool_spec("opencode")
        materialize(framework_repo, spec, config_dir)
        _update_template(framework_repo, "config.json", '{"model": "glm-5.3"}\n')
        report = sync(framework_repo, spec, config_dir, apply=True)
        # The user never touched the file, so the whole-file replacement
        # is a fast-forward rather than a key-level merge.
        assert _action(report, "config.json") == ACTION_FAST_FORWARD
        content = json.loads(_read(config_dir, "config.json") or "{}")
        assert content == {"model": "glm-5.3"}

    def test_key_user_deleted_stays_deleted(
        self, framework_repo: Path, config_dir: Path
    ):
        spec = get_tool_spec("opencode")
        materialize(framework_repo, spec, config_dir)
        _write(config_dir, "config.json", '{"model": "glm-5.3"}\n')
        report = sync(framework_repo, spec, config_dir, apply=True)
        assert _action(report, "config.json") == ACTION_KEPT
        content = json.loads(_read(config_dir, "config.json") or "{}")
        assert content == {"model": "glm-5.3"}


class TestTextMerge:
    def test_nonconflicting_hunks_merge(self, framework_repo: Path, config_dir: Path):
        spec = get_tool_spec("opencode")
        materialize(framework_repo, spec, config_dir)
        # Local edit at the top; template edit at the bottom.
        _write(config_dir, "NOTES.md", "# Mine\n\nbody\n")
        _update_template(framework_repo, "NOTES.md", "# Template notes\n\nbody\nmore\n")
        report = sync(framework_repo, spec, config_dir, apply=True)
        assert _action(report, "NOTES.md") == ACTION_MERGED
        content = _read(config_dir, "NOTES.md") or ""
        assert "# Mine" in content
        assert "more" in content

    def test_conflicting_hunk_keeps_local(self, framework_repo: Path, config_dir: Path):
        spec = get_tool_spec("opencode")
        materialize(framework_repo, spec, config_dir)
        _write(config_dir, "NOTES.md", "# Mine\n")
        _update_template(framework_repo, "NOTES.md", "# Template notes v2\n")
        report = sync(framework_repo, spec, config_dir, apply=True)
        assert _action(report, "NOTES.md") == ACTION_KEPT
        assert _read(config_dir, "NOTES.md") == "# Mine\n"


class TestDegradation:
    def test_missing_lock_merges_additively(
        self, framework_repo: Path, config_dir: Path
    ):
        """Qwen-stub-style migration: no lock, empty stub gains all keys."""
        spec = get_tool_spec("opencode")
        _write(config_dir, "config.json", "{}\n")
        report = sync(framework_repo, spec, config_dir, apply=True)
        assert report.degraded is True
        assert _action(report, "config.json") == ACTION_MERGED
        content = json.loads(_read(config_dir, "config.json") or "{}")
        assert content == {"model": "glm-5.3", "plugin": "cost-guard"}
        assert report.lock_written is True

    def test_missing_lock_preserves_user_values(
        self, framework_repo: Path, config_dir: Path
    ):
        spec = get_tool_spec("opencode")
        _write(
            config_dir,
            "config.json",
            json.dumps({"model": "custom"}, indent=2) + "\n",
        )
        sync(framework_repo, spec, config_dir, apply=True)
        content = json.loads(_read(config_dir, "config.json") or "{}")
        assert content["model"] == "custom"
        assert content["plugin"] == "cost-guard"

    def test_unknown_lock_sha_degrades(self, framework_repo: Path, config_dir: Path):
        spec = get_tool_spec("opencode")
        materialize(framework_repo, spec, config_dir)
        write_template_lock(config_dir, "0" * 40)
        _update_template(framework_repo, "NOTES.md", "# Template notes\nappended\n")
        report = sync(framework_repo, spec, config_dir, apply=True)
        assert report.degraded is True
        assert any("not found" in w for w in report.warnings)

    def test_degraded_missing_file_is_still_added(
        self, framework_repo: Path, config_dir: Path
    ):
        spec = get_tool_spec("opencode")
        write_template_lock(config_dir, "0" * 40)
        report = sync(framework_repo, spec, config_dir, apply=True)
        assert report.degraded is True
        assert _action(report, "config.json") == ACTION_ADDED


class TestAtomicity:
    def _break_config(self, framework_repo: Path, config_dir: Path) -> str:
        """Break the local JSON while the template changes both files."""
        spec = get_tool_spec("opencode")
        materialize(framework_repo, spec, config_dir)
        old_lock = read_template_lock(config_dir)
        _write(config_dir, "config.json", "{ broken json")
        _update_template(
            framework_repo,
            "config.json",
            json.dumps({"model": "glm-5.4", "plugin": "cost-guard"}, indent=2) + "\n",
        )
        _update_template(framework_repo, "NOTES.md", "# Template notes\n\nbody\nmore\n")
        return old_lock or ""

    def test_held_file_blocks_lock_advance(
        self, framework_repo: Path, config_dir: Path
    ):
        spec = get_tool_spec("opencode")
        old_lock = self._break_config(framework_repo, config_dir)
        report = sync(framework_repo, spec, config_dir, apply=True)
        assert report.complete is False
        assert _action(report, "config.json") == ACTION_HELD
        # The healthy file still gets its content change applied.
        assert "more" in (_read(config_dir, "NOTES.md") or "")
        assert read_template_lock(config_dir) == old_lock

    def test_fixing_held_file_completes_next_sync(
        self, framework_repo: Path, config_dir: Path
    ):
        spec = get_tool_spec("opencode")
        self._break_config(framework_repo, config_dir)
        sync(framework_repo, spec, config_dir, apply=True)
        _write(config_dir, "config.json", '{"fixed": true}\n')
        report = sync(framework_repo, spec, config_dir, apply=True)
        assert report.complete is True
        assert report.lock_written is True


class TestDrift:
    def test_drift_writes_nothing(self, framework_repo: Path, config_dir: Path):
        spec = get_tool_spec("opencode")
        materialize(framework_repo, spec, config_dir)
        _update_template(framework_repo, "config.json", '{"model": "updated"}\n')
        before = {
            path.name: path.read_text()
            for path in config_dir.iterdir()
            if path.is_file()
        }
        report = sync(framework_repo, spec, config_dir, apply=False)
        assert _action(report, "config.json") == ACTION_FAST_FORWARD
        assert report.changed is True
        after = {
            path.name: path.read_text()
            for path in config_dir.iterdir()
            if path.is_file()
        }
        assert before == after


class TestTemplateStaleness:
    """Launch-time staleness detection: framework template vs the lock."""

    def test_fresh_after_materialize(self, framework_repo: Path, config_dir: Path):
        spec = get_tool_spec("opencode")
        materialize(framework_repo, spec, config_dir)
        assert template_staleness(framework_repo, spec, config_dir) is None

    def test_stale_when_template_changed(self, framework_repo: Path, config_dir: Path):
        spec = get_tool_spec("opencode")
        materialize(framework_repo, spec, config_dir)
        _update_template(framework_repo, "config.json", '{"model": "new"}\n')
        staleness = template_staleness(framework_repo, spec, config_dir)
        assert staleness is not None
        assert staleness.changed_files == ["config.json"]
        assert staleness.locked_commit != staleness.head_commit

    def test_silent_when_framework_moved_without_template_changes(
        self, framework_repo: Path, config_dir: Path
    ):
        spec = get_tool_spec("opencode")
        materialize(framework_repo, spec, config_dir)
        _commit_all(framework_repo, "unrelated empty commit")
        assert template_staleness(framework_repo, spec, config_dir) is None

    def test_silent_when_lock_sha_lost(self, framework_repo: Path, config_dir: Path):
        spec = get_tool_spec("opencode")
        materialize(framework_repo, spec, config_dir)
        _update_template(framework_repo, "config.json", '{"model": "new"}\n')
        write_template_lock(config_dir, "0" * 40)
        assert template_staleness(framework_repo, spec, config_dir) is None

    def test_silent_without_lock(self, framework_repo: Path, config_dir: Path):
        spec = get_tool_spec("opencode")
        assert template_staleness(framework_repo, spec, config_dir) is None

    def test_silent_without_template(self, tmp_path: Path, config_dir: Path):
        spec = get_tool_spec("opencode")
        assert template_staleness(tmp_path, spec, config_dir) is None


class TestGitOpsHelpers:
    def test_read_file_at_commit(self, framework_repo: Path):
        from opencode_framework.git_ops import read_file_at_commit

        sha = _commit_all(framework_repo, "recommit")
        content = read_file_at_commit(
            sha,
            "framework-config/opencode/project-template/config.json",
            framework_repo,
        )
        assert content is not None and "cost-guard" in content

    def test_read_file_at_commit_missing_blob(self, framework_repo: Path):
        from opencode_framework.git_ops import read_file_at_commit

        sha = _commit_all(framework_repo, "recommit")
        assert read_file_at_commit(sha, "no/such/file", framework_repo) is None

    def test_list_files_at_commit(self, framework_repo: Path):
        from opencode_framework.git_ops import list_files_at_commit

        sha = _commit_all(framework_repo, "recommit")
        files = list_files_at_commit(
            sha, "framework-config/opencode/project-template", framework_repo
        )
        assert files == [
            "framework-config/opencode/project-template/NOTES.md",
            "framework-config/opencode/project-template/config.json",
        ]

    def test_commit_exists(self, framework_repo: Path):
        from opencode_framework.git_ops import commit_exists

        sha = _commit_all(framework_repo, "recommit")
        assert commit_exists(sha, framework_repo) is True
        assert commit_exists("0" * 40, framework_repo) is False

    def test_changed_files_between(self, framework_repo: Path):
        from opencode_framework.git_ops import changed_files_between

        base = _commit_all(framework_repo, "base")
        _update_template(framework_repo, "config.json", '{"x": 1}\n')
        tip = _commit_all(framework_repo, "template change")
        prefix = "framework-config/opencode/project-template"
        assert changed_files_between(base, tip, [prefix], framework_repo) == [
            f"{prefix}/config.json"
        ]
        later = _commit_all(framework_repo, "empty commit")
        assert changed_files_between(tip, later, [prefix], framework_repo) == []


# ---------------------------------------------------------------------------
# External tool-repository sources (flavors: dsh-freehand)
# ---------------------------------------------------------------------------


@pytest.fixture
def tool_repo(tmp_path: Path) -> Path:
    """A dsh-freehand-like tool repository (flat layout, runtime state)."""
    repo = tmp_path / "tool-repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "tool@example.com")
    _git(repo, "config", "user.name", "Tool Dev")
    (repo / "cordis.patch.yml").write_text("# preset\n- id: hmr\n  disabled: false\n")
    (repo / "root.patch.yml").write_text("# root wiring\n- id: acp\n  disabled: true\n")
    (repo / "AGENTS.md").write_text("# tool conventions\n")
    (repo / "package.json").write_text('{"name": "dsh-freehand-project"}\n')
    (repo / "README.md").write_text("# dsh-freehand\nThe tool's own readme.\n")
    plugin = repo / "plugins" / "acp-sandbox"
    plugin.mkdir(parents=True)
    (plugin / "index.js").write_text("// router\n")
    state = repo / "state"
    state.mkdir()
    (state / "root.sock").write_text("socket-pointer\n")
    _commit_all(repo, "tool repo initial")
    return repo


@pytest.fixture
def external_spec():
    """A spec whose project layer comes from the external tool repo."""
    from dataclasses import replace

    from opencode_framework.agent.registry import (
        DSH_FREEHAND_TOOL_SPEC,
        ExternalContent,
    )

    return replace(
        DSH_FREEHAND_TOOL_SPEC,
        content_source=ExternalContent(
            git_spec="file:///nowhere/dsh-freehand.git",
            paths=("AGENTS.md", "cordis.patch.yml", "package.json", "plugins"),
        ),
    )


class TestExternalTemplateSource:
    """The engine works against a tool repo via its declared path list."""

    def test_declared_paths_only(self, tool_repo: Path, external_spec):
        source = template_source(external_spec, tool_repo)
        files = source.worktree_files()
        assert "AGENTS.md" in files
        assert "cordis.patch.yml" in files
        assert "package.json" in files
        # Directory entries expand recursively.
        assert "plugins/acp-sandbox/index.js" in files
        # Undeclared repo content stays out (README, runtime state).
        assert "README.md" not in files
        assert not any(path.startswith("state/") for path in files)

    def test_has_project_template_declared_only(self, tool_repo: Path, external_spec):
        assert has_project_template(tool_repo, external_spec) is True
        # A repo where all declared paths are gone ships no template.
        assert has_project_template(tool_repo, get_tool_spec("opencode")) is False

    def test_files_at_commit(self, tool_repo: Path, external_spec):
        source = template_source(external_spec, tool_repo)
        sha = _commit_all(tool_repo, "recommit")
        files = source.files_at_commit(sha)
        assert "AGENTS.md" in files
        assert "plugins/acp-sandbox/index.js" in files
        assert "README.md" not in files

    def test_diff_pathspecs_are_the_declared_paths(
        self, tool_repo: Path, external_spec
    ):
        source = template_source(external_spec, tool_repo)
        assert source.diff_pathspecs() == [
            "AGENTS.md",
            "cordis.patch.yml",
            "package.json",
            "plugins",
        ]


class TestExternalMaterialize:
    def test_writes_declared_paths_only(
        self, tool_repo: Path, external_spec, config_dir
    ):
        report = materialize(tool_repo, external_spec, config_dir)
        assert _action(report, "cordis.patch.yml") == ACTION_ADDED
        assert _action(report, "plugins/acp-sandbox/index.js") == ACTION_ADDED
        assert (config_dir / "plugins" / "acp-sandbox" / "index.js").is_file()
        # The tool repo's own files never land in the project layer.
        assert not (config_dir / "README.md").exists()
        assert not (config_dir / "state").exists()

    def test_lock_is_tool_repo_head(self, tool_repo: Path, external_spec, config_dir):
        materialize(tool_repo, external_spec, config_dir)
        lock = read_template_lock(config_dir)
        head = head_commit(tool_repo)
        assert lock is not None and head is not None and lock == head

    def test_existing_files_never_touched(
        self, tool_repo: Path, external_spec, config_dir
    ):
        _write(config_dir, "cordis.patch.yml", "# user preset\n")
        report = materialize(tool_repo, external_spec, config_dir)
        assert _action(report, "cordis.patch.yml") == ACTION_KEPT
        assert _read(config_dir, "cordis.patch.yml") == "# user preset\n"


class TestExternalSync:
    def test_user_edit_wins_over_template_change(
        self, tool_repo: Path, external_spec, config_dir
    ):
        materialize(tool_repo, external_spec, config_dir)
        _write(config_dir, "cordis.patch.yml", "# user preset\n")
        (tool_repo / "cordis.patch.yml").write_text("# tool v2 preset\n")
        _commit_all(tool_repo, "tool template change")

        report = sync(tool_repo, external_spec, config_dir, apply=True)

        assert _action(report, "cordis.patch.yml") == ACTION_KEPT
        assert _read(config_dir, "cordis.patch.yml") == "# user preset\n"

    def test_untouched_file_fast_forwards(
        self, tool_repo: Path, external_spec, config_dir
    ):
        materialize(tool_repo, external_spec, config_dir)
        (tool_repo / "cordis.patch.yml").write_text("# tool v2 preset\n")
        _commit_all(tool_repo, "tool template change")

        report = sync(tool_repo, external_spec, config_dir, apply=True)

        assert _action(report, "cordis.patch.yml") == ACTION_FAST_FORWARD
        assert _read(config_dir, "cordis.patch.yml") == "# tool v2 preset\n"
        assert read_template_lock(config_dir) == head_commit(tool_repo)

    def test_new_file_under_declared_dir_is_added(
        self, tool_repo: Path, external_spec, config_dir
    ):
        materialize(tool_repo, external_spec, config_dir)
        meter = tool_repo / "plugins" / "meter"
        meter.mkdir()
        (meter / "index.js").write_text("// meter\n")
        _commit_all(tool_repo, "new plugin")

        report = sync(tool_repo, external_spec, config_dir, apply=True)

        assert _action(report, "plugins/meter/index.js") == ACTION_ADDED
        assert (config_dir / "plugins" / "meter" / "index.js").is_file()

    def test_dropped_file_removed_when_untouched(
        self, tool_repo: Path, external_spec, config_dir
    ):
        materialize(tool_repo, external_spec, config_dir)
        (tool_repo / "AGENTS.md").unlink()
        _commit_all(tool_repo, "drop conventions")

        report = sync(tool_repo, external_spec, config_dir, apply=True)

        assert _action(report, "AGENTS.md") == ACTION_REMOVED
        assert not (config_dir / "AGENTS.md").exists()

    def test_framework_commit_lock_degrades_additively(
        self, tool_repo: Path, external_spec, config_dir
    ):
        """A lock SHA from the framework repo (a migrated harness) does
        not exist in the tool repo: the sync degrades to additive
        (user files keep), never crashes."""
        materialize(tool_repo, external_spec, config_dir)
        (config_dir / TEMPLATE_LOCK_NAME).write_text(
            '{"framework_commit": "' + "f" * 40 + '"}\n'
        )
        _write(config_dir, "package.json", '{"name": "user-project"}\n')

        report = sync(tool_repo, external_spec, config_dir, apply=True)

        assert report.degraded is True
        assert _read(config_dir, "package.json") == '{"name": "user-project"}\n'


class TestExternalTemplateStaleness:
    def test_stale_when_declared_file_changes(
        self, tool_repo: Path, external_spec, config_dir
    ):
        materialize(tool_repo, external_spec, config_dir)
        (tool_repo / "cordis.patch.yml").write_text("# tool v2 preset\n")
        _commit_all(tool_repo, "tool change")

        staleness = template_staleness(tool_repo, external_spec, config_dir)

        assert staleness is not None
        assert staleness.changed_files == ["cordis.patch.yml"]

    def test_silent_when_undeclared_file_changes(
        self, tool_repo: Path, external_spec, config_dir
    ):
        materialize(tool_repo, external_spec, config_dir)
        (tool_repo / "README.md").write_text("# tool readme v2\n")
        _commit_all(tool_repo, "readme change")

        assert template_staleness(tool_repo, external_spec, config_dir) is None

    def test_silent_when_tool_repo_has_no_declared_content(
        self, tmp_path: Path, external_spec, config_dir
    ):
        empty_repo = tmp_path / "empty-tool"
        empty_repo.mkdir()
        _git(empty_repo, "init")
        _git(empty_repo, "config", "user.email", "t@example.com")
        _git(empty_repo, "config", "user.name", "T")
        _commit_all(empty_repo, "empty")
        assert template_staleness(empty_repo, external_spec, config_dir) is None
