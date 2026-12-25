"""Tests for external tool-repository source resolution and update."""

import shutil
import subprocess
from pathlib import Path

import pytest

from opencode_framework.agent.registry import DSH_FREEHAND_TOOL_SPEC
from opencode_framework.agent.tool_source import (
    TOOLS_DIR_ENV,
    default_tools_dir,
    resolve_source,
    tool_source_env_name,
    tools_dir,
    update_source,
)

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None,
    reason="git not installed",
)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )


def _commit_all(repo: Path, message: str) -> str:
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
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _origin_repo(tmp_path: Path) -> Path:
    """A bare-ish origin the managed clone is cloned from."""
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init")
    _git(origin, "config", "user.email", "tool@example.com")
    _git(origin, "config", "user.name", "Tool Dev")
    (origin / "root.patch.yml").write_text("# root wiring\n")
    _commit_all(origin, "origin initial")
    return origin


class TestEnvNames:
    def test_tool_source_env_name(self):
        assert tool_source_env_name("dsh-freehand") == "OCF_DSH_FREEHAND_SOURCE"
        assert tool_source_env_name("opencode") == "OCF_OPENCODE_SOURCE"

    def test_tools_dir_default(self):
        assert default_tools_dir().name == "tools"
        assert default_tools_dir().parent.name == ".ocframework"

    def test_tools_dir_env_override(self, tmp_path: Path):
        assert tools_dir({TOOLS_DIR_ENV: str(tmp_path)}) == tmp_path
        assert tools_dir({}) == default_tools_dir()


class TestResolveOverride:
    def test_override_git_repo_wins(self, tmp_path: Path):
        repo = tmp_path / "worktree-clone"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.email", "tool@example.com")
        _git(repo, "config", "user.name", "Tool Dev")
        _commit_all(repo, "clone initial")
        path, notes = resolve_source(
            DSH_FREEHAND_TOOL_SPEC,
            env={tool_source_env_name("dsh-freehand"): str(repo)},
        )
        assert path == repo
        assert notes == []

    def test_override_not_a_git_repo(self, tmp_path: Path):
        plain = tmp_path / "plain"
        plain.mkdir()
        path, notes = resolve_source(
            DSH_FREEHAND_TOOL_SPEC,
            env={tool_source_env_name("dsh-freehand"): str(plain)},
        )
        assert path is None
        assert any("not a git repository" in note for note in notes)

    def test_override_missing_dir(self, tmp_path: Path):
        path, notes = resolve_source(
            DSH_FREEHAND_TOOL_SPEC,
            env={tool_source_env_name("dsh-freehand"): str(tmp_path / "gone")},
        )
        assert path is None
        assert notes


class TestResolveManaged:
    def test_existing_clone_resolves(self, tmp_path: Path):
        clone = tmp_path / "tools" / "dsh-freehand"
        clone.parent.mkdir(parents=True)
        clone.mkdir()
        _git(clone, "init")
        _git(clone, "config", "user.email", "t@example.com")
        _git(clone, "config", "user.name", "T")
        _commit_all(clone, "seed")
        path, notes = resolve_source(
            DSH_FREEHAND_TOOL_SPEC,
            env={TOOLS_DIR_ENV: str(tmp_path / "tools")},
        )
        assert path == clone
        assert notes == []

    def test_remote_mismatch_is_a_note(self, tmp_path: Path):
        clone = tmp_path / "tools" / "dsh-freehand"
        clone.parent.mkdir(parents=True)
        clone.mkdir()
        _git(clone, "init")
        _git(clone, "config", "user.email", "t@example.com")
        _git(clone, "config", "user.name", "T")
        _git(clone, "remote", "add", "origin", "https://example.com/fork.git")
        _commit_all(clone, "seed")
        path, notes = resolve_source(
            DSH_FREEHAND_TOOL_SPEC,
            env={TOOLS_DIR_ENV: str(tmp_path / "tools")},
        )
        assert path == clone
        assert any("fork is fine" in note for note in notes)

    def test_missing_clone_without_allow_clone(self, tmp_path: Path):
        path, notes = resolve_source(
            DSH_FREEHAND_TOOL_SPEC,
            env={TOOLS_DIR_ENV: str(tmp_path / "tools")},
            allow_clone=False,
        )
        assert path is None
        assert any("reconfigure" in note for note in notes)


class TestResolveAutoclone:
    def test_autoclones_from_git_spec(self, tmp_path: Path):
        origin = _origin_repo(tmp_path)
        tools = tmp_path / "tools"
        path, notes = _resolve_with_spec(tmp_path, tools, str(origin))
        assert path is not None and path.is_dir()
        assert (path / "root.patch.yml").is_file()
        assert notes == []
        # Second resolve reuses the managed clone (no re-clone).
        again, _ = _resolve_with_spec(tmp_path, tools, str(origin))
        assert again == path

    def test_failed_clone_reports_reason(self, tmp_path: Path):
        tools = tmp_path / "tools"
        path, notes = _resolve_with_spec(
            tmp_path, tools, str(tmp_path / "no-such-origin")
        )
        assert path is None
        assert any("failed to clone" in note for note in notes)


def _resolve_with_spec(tmp_path: Path, tools: Path, git_spec: str):
    """resolve_source against a spec whose git_spec is a local origin."""
    from dataclasses import replace

    spec = replace(
        DSH_FREEHAND_TOOL_SPEC,
        content_source=replace(
            DSH_FREEHAND_TOOL_SPEC.content_source, git_spec=git_spec
        ),
    )
    return resolve_source(spec, env={TOOLS_DIR_ENV: str(tools)})


class TestUpdateSource:
    def _managed_clone(self, tmp_path: Path):
        origin = _origin_repo(tmp_path)
        tools = tmp_path / "tools"
        clone = _resolve_with_spec(tmp_path, tools, str(origin))
        assert clone is not None
        return origin, tools, clone

    def test_fetch_advances_head(self, tmp_path: Path):
        origin, tools, clone = self._managed_clone(tmp_path)
        (origin / "root.patch.yml").write_text("# root wiring v2\n")
        new_head = _commit_all(origin, "origin update")

        new_sha, notes = _update_with_spec(tmp_path, tools, str(origin))

        assert new_sha == new_head
        assert notes == []

    def test_no_fetch_for_override_source(self, tmp_path: Path):
        origin, tools, clone = self._managed_clone(tmp_path)
        (origin / "root.patch.yml").write_text("# root wiring v2\n")
        _commit_all(origin, "origin update")

        new_sha, notes = _update_with_spec(
            tmp_path,
            tools,
            str(origin),
            override=str(clone),
        )

        assert new_sha is None
        assert any("read-only" in note for note in notes)

    def test_no_managed_clone_reports(self, tmp_path: Path):
        tools = tmp_path / "tools"
        new_sha, notes = _update_with_spec(tmp_path, tools, str(tmp_path / "origin"))
        assert new_sha is None
        assert any("no managed tool source" in note for note in notes)


def _update_with_spec(
    tmp_path: Path,
    tools: Path,
    git_spec: str,
    override: str = "",
):
    from dataclasses import replace

    spec = replace(
        DSH_FREEHAND_TOOL_SPEC,
        content_source=replace(
            DSH_FREEHAND_TOOL_SPEC.content_source, git_spec=git_spec
        ),
    )
    env = {TOOLS_DIR_ENV: str(tools)}
    if override:
        env[tool_source_env_name("dsh-freehand")] = override
    return update_source(spec, env=env)
