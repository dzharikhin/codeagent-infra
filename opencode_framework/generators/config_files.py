"""Configuration file generation (.env, .gitignore)."""

import os
from pathlib import Path
from typing import Optional

from opencode_framework.agent.layers import (
    discover_global_layer,
    framework_auth_stub_reference,
    framework_stub_reference,
)
from opencode_framework.agent.registry import get_tool_spec
from opencode_framework.config import (
    host_gitconfig_path,
    host_m2_settings_path,
    host_npmrc_path,
    host_ssh_dir_path,
)
from opencode_framework.sandbox.runtime import host_ssh_agent_dir

from .base import FileGenerator, GenerationContext
from .templates import TemplateHandler


def _ensure_owner_only(path: str) -> None:
    """Best-effort chmod 0600 on a credentials fallback stub.

    dsh refuses to boot when its ``.credentials.yaml`` is readable
    beyond its owner (``credentials-local`` enforces owner-only mode),
    and git does not track file modes, so a fresh framework clone
    checks the stub out world-readable. The mount is consumed read-
    only by root inside the sandbox, so owner-only mode stays usable.
    Failures are ignored: a read-only framework checkout must not
    block init.

    Args:
        path: absolute path of the framework stub being wired in as the
            auth fallback.
    """
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


class ConfigFilesGenerator(FileGenerator):
    """Generates the config worktree's .env and .gitignore files."""

    def generate(self, ctx: GenerationContext) -> None:
        """Generate all configuration files."""
        self._generate_env_file(ctx)
        self._generate_gitignore(ctx)

    @staticmethod
    def _generate_env_file(ctx: GenerationContext) -> None:
        """Generate the config worktree's .env from template.

        Template contains defaults with placeholders; global-layer paths
        are resolved per the tool spec (dir + auth for opencode,
        settings file for qwen, settings + credentials files for dsh)
        with framework stub fallback.
        """
        settings = ctx.global_settings
        spec = get_tool_spec(ctx.agent_tool)

        layer = discover_global_layer(
            spec, framework_repo_path=settings.framework_repo_path
        )
        stub_ref = framework_stub_reference(spec, settings.framework_repo_path)
        auth_stub_ref = framework_auth_stub_reference(
            spec, settings.framework_repo_path
        )

        global_config_path = layer.global_path
        if global_config_path is None and not spec.global_config_is_dir:
            # File-slot tools (qwen, dsh) fall back to the framework
            # config stub so the slot always holds a valid file; a
            # directory slot (opencode) has no stub to stand in.
            global_config_path = stub_ref
        global_auth_path: Optional[str] = None
        if spec.auth_relpath is not None:
            if spec.mirror_host_auth:
                global_auth_path = layer.auth_path or auth_stub_ref
                if layer.auth_path is None and auth_stub_ref is not None:
                    auth_stub_fs_path: Optional[Path] = None
                    if settings.framework_repo_path:
                        auth_stub_fs_path = Path(settings.framework_repo_path).joinpath(
                            "framework-config",
                            *(spec.auth_stub_relpath or spec.stub_relpath),
                        )
                    if auth_stub_fs_path:
                        _ensure_owner_only(str(auth_stub_fs_path))
            else:
                # opencode (v2) never mirrors the host auth file: v2
                # copies a legacy auth.json once into its sandbox
                # credential store, persisting credentials there and
                # outranking env-provided keys. The empty stub keeps
                # the copy a no-op, so auth stays env-only.
                global_auth_path = auth_stub_ref

        env_content = TemplateHandler.render_env_template(
            global_config_path=global_config_path or "",
            global_auth_path=global_auth_path or "",
            framework_repo_path=settings.framework_repo_path,
            agent_tool=ctx.agent_tool,
            npmrc_path=host_npmrc_path(),
            m2_settings_path=host_m2_settings_path("maven" in ctx.java_build_tools),
            java_build_tools=ctx.java_build_tools,
            gitconfig_path=host_gitconfig_path(),
            ssh_dir_path=host_ssh_dir_path("ssh" in (ctx.optional_features or [])),
            ssh_agent_dir=str(host_ssh_agent_dir()),
            models_enabled="models" in (ctx.optional_features or []),
        )

        env_path = ctx.config_dir / ".env"
        env_path.write_text(env_content)

    @staticmethod
    def _generate_gitignore(ctx: GenerationContext) -> None:
        """Generate the config worktree's .gitignore."""
        gitignore_content = """# Runtime data - not intended for versioning
runtime_data/

# Node modules (created by bun install for OpenCode plugins)
node_modules/

# Local overrides
.env.local
*.local.json
"""
        # Per-tool extras from the content source: the external
        # flavor's runtime state (dsh-freehand: the session router's
        # state/ dir with child DSH_HOME, logs and the control-socket
        # pointer, plus pnpm's lockfile for promoted plugins).
        content = get_tool_spec(ctx.agent_tool).content_source
        if content is not None and content.gitignore_extra:
            gitignore_content += (
                "\n# Tool runtime state (from the tool repository)\n"
                + "\n".join(content.gitignore_extra)
                + "\n"
            )

        gitignore_path = ctx.config_dir / ".gitignore"
        gitignore_path.write_text(gitignore_content)
