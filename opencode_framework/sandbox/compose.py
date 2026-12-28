"""Docker Compose file generation."""

import re
from typing import List, Optional

from opencode_framework.agent.registry import (
    DEFAULT_TOOL,
    get_tool_spec,
    managed_volume_keys,
    managed_volume_name,
)
from opencode_framework.config import host_ssh_dir_path
from opencode_framework.generators.base import FileGenerator, GenerationContext
from opencode_framework.generators.templates import (
    BASE_SECURITY_LINES,
    DOCKER_CAPS_DATA_ROOT_TARGET,
    DOCKER_CAPS_SECURITY_LINES,
    DOCKER_DATA_ROOT_TARGET,
    DOCKER_HOST_ENV_LINE,
    DOCKER_SECURITY_LINES,
    GITCONFIG_MOUNT_LINE,
    M2_SETTINGS_MOUNT_LINE,
    NPMRC_MOUNT_LINE,
    SSH_AGENT_MOUNT_LINE,
    SSH_AGENT_SOCK_ENV_LINE,
    SSH_FILE_MOUNT_PREFIX,
    SSH_MOUNT_LINE,
    TESTCONTAINERS_RYUK_ENV_LINE,
    TemplateHandler,
    managed_entrypoint,
    ssh_file_mount_line,
)


class ComposeGenerator(FileGenerator):
    """Generates docker-compose.yaml for the tool's config directory."""

    def generate(self, ctx: GenerationContext) -> None:
        """Generate docker-compose.yaml from template.

        The template uses environment variable interpolation:
        - PWD: Set at launch time to repo root
        - Other vars: Loaded from the config dir's .env

        Args:
            ctx: Generation context with repo_root, optional_features, etc.
        """
        compose_path = ctx.config_dir / "docker-compose.yaml"
        compose_content = TemplateHandler.render_compose_template(
            repo_root_name=ctx.repo_root.name,
            optional_features=ctx.optional_features,
            port_mappings=ctx.port_mappings,
            java_build_tools=ctx.java_build_tools,
            agent_tool=ctx.agent_tool,
            docker_caps=ctx.docker_caps,
            ssh_files=ctx.ssh_files,
        )
        compose_path.write_text(compose_content)

    @staticmethod
    def detect_ports(compose_text: str) -> List[str]:
        """Extract port mappings from an existing compose file.

        Scans for a service-level ``ports:`` key and collects its list
        children (``- <spec>`` lines).

        Args:
            compose_text: Current docker-compose.yaml content

        Returns:
            List of port specs (e.g. ``["8080:8080", "3000:3000"]``)
        """
        lines = compose_text.split("\n")
        ports: List[str] = []
        in_ports = False
        for line in lines:
            if not in_ports:
                if line == "    ports:":
                    in_ports = True
                continue
            if line.startswith("      - "):
                ports.append(line.strip()[2:])
            elif line.strip() == "":
                continue
            else:
                in_ports = False
        return ports

    @staticmethod
    def detect_ssh_files(compose_text: str) -> List[str]:
        """Extract the ssh-feature file allowlist from a compose file.

        Scans for managed per-file mount lines
        (``- ${OCF_SSH_DIR_PATH}/<rel>:...:ro``) and collects the
        relative paths. The legacy whole-directory mount line does not
        match the prefix and is ignored here (it carries no list).

        Args:
            compose_text: Current docker-compose.yaml content

        Returns:
            List of file paths relative to the host ~/.ssh directory
        """
        pattern = re.compile(
            r"^      - \$\{OCF_SSH_DIR_PATH\}/(.+):"
            r"/home/\$\{REMOTE_USER\}/\.ssh/\1:ro$"
        )
        files: List[str] = []
        for line in compose_text.split("\n"):
            match = pattern.match(line)
            if match and match.group(1) not in files:
                files.append(match.group(1))
        return files

    @staticmethod
    def rebuild_features(
        compose_text: str,
        repo_name: str,
        optional_features: List[str],
        port_mappings: Optional[List[str]] = None,
        java_build_tools: Optional[List[str]] = None,
        agent_tool: str = DEFAULT_TOOL,
        docker_caps: bool = False,
        ssh_files: Optional[List[str]] = None,
    ) -> str:
        """Surgically update feature-dependent parts of a compose file.

        Strips the managed feature footprints (security block, python/java
        volume mounts and their top-level volume keys, the entrypoint, the
        managed ports block, the host dotfile mirror mounts, the managed
        DOCKER_HOST environment entry, the ssh per-file mounts and the
        legacy whole-directory ~/.ssh mount, the managed ssh-agent socket
        directory mount with its SSH_AUTH_SOCK entry, the tool's legacy
        agent environment lines, plus the legacy DinD privileged line
        and the engine-era docker volume mount targets) and re-injects
        only those for the requested feature set. Missing current agent
        environment entries (``spec.compose_env_fragment``) are restored;
        existing ones are never rewritten. All other lines (environment,
        custom mounts, user-added security list entries, user-added
        volumes) are preserved.

        The ssh-agent footprint is not feature-gated and is always
        re-injected (fixed host path via ``OCF_SSH_AGENT_DIR``), so
        pre-change harnesses gain agent forwarding on any rebuild.

        When ``port_mappings`` is ``None`` the ports block is left untouched.
        When it is a list (including empty) the ports block is reconciled to
        exactly that set. ``ssh_files`` follows the same contract for the
        ssh-feature per-file mounts (including the legacy whole-directory
        line, which is always dropped when the list is reconciled).

        ``docker_caps`` selects the docker feature's mode: caps mode
        (rootless outer daemon) mounts the data root at ``/var/lib/docker``
        and injects the caps security block (``SYS_ADMIN``/``NET_ADMIN``/
        ``SYS_PTRACE``);
        standard mode mounts the rootless data root under /home/vscode and
        injects the cap-free docker security block. Both modes' managed
        lines — and the retired podman-era mount targets — are always
        stripped, so a mode flip or an engine migration reconciles
        cleanly from any state.

        Idempotent: applying the same feature set twice yields identical output.

        Args:
            compose_text: Current docker-compose.yaml content
            repo_name: Repository name (used in managed volume names)
            optional_features: Final feature set to apply
            port_mappings: Desired port mappings, or None to leave ports as-is
            java_build_tools: Enabled Java build tools (e.g., ["maven"], ["gradle"]).
                Empty/None mounts no build-tool volumes.
            agent_tool: Agent tool name ("opencode" | "qwen" | "dsh-freehand")
            docker_caps: Caps-mode selector for the docker feature
            ssh_files: Desired ssh-feature file allowlist (paths relative
                to the host ~/.ssh), or None to leave the mounts as-is

        Returns:
            Updated compose file content
        """
        spec = get_tool_spec(agent_tool)
        venv_mount = (
            f"      - {managed_volume_name('venv', repo_name, spec.name)}:"
            f"${{OCF_LOCAL_REPO_ROOT:-${{PWD}}}}/.venv"
        )
        # Pre-OCF_LOCAL_REPO_ROOT files mounted the venv at /<repo>/.venv;
        # kept here so feature rebuilds strip the legacy line too.
        legacy_venv_mount = (
            f"      - {managed_volume_name('venv', repo_name, spec.name)}:"
            f"/{repo_name}/.venv"
        )
        m2_mount = (
            f"      - {managed_volume_name('m2', repo_name, spec.name)}:"
            f"/home/${{REMOTE_USER}}/.m2"
        )
        gradle_mount = (
            f"      - {managed_volume_name('gradle', repo_name, spec.name)}:"
            f"/home/${{REMOTE_USER}}/.gradle"
        )
        # Retired podman-era mount targets, kept here so feature
        # rebuilds strip the lines from older harnesses: the
        # standard-mode podman graph root (pinned to the vscode home,
        # pre-wrapper harnesses used REMOTE_USER) and the caps-mode
        # podman root.
        legacy_podman_mount = (
            f"      - {managed_volume_name('docker', repo_name, spec.name)}:"
            f"/home/vscode/.local/share/containers"
        )
        legacy_podman_user_mount = (
            f"      - {managed_volume_name('docker', repo_name, spec.name)}:"
            f"/home/${{REMOTE_USER}}/.local/share/containers"
        )
        legacy_podman_caps_mount = (
            f"      - {managed_volume_name('docker', repo_name, spec.name)}:"
            f"/var/lib/containers"
        )
        docker_mount = (
            f"      - {managed_volume_name('docker', repo_name, spec.name)}:"
            f"{DOCKER_DATA_ROOT_TARGET}"
        )
        # Caps-mode data root (rootless outer daemon): dockerd runs as
        # the root agent, classic Docker data root (see
        # DOCKER_CAPS_DATA_ROOT_TARGET / DOCKER_DOCKERFILE_BLOCK).
        caps_docker_mount = (
            f"      - {managed_volume_name('docker', repo_name, spec.name)}:"
            f"{DOCKER_CAPS_DATA_ROOT_TARGET}"
        )
        # Pre-podman Docker-in-Docker mount (the very first harness
        # generation): same managed volume name and — deliberately —
        # the same target as today's caps mode, so the line doubles as
        # the legacy strip marker and the current caps injection.
        legacy_dind_mount = caps_docker_mount
        m2_settings_mount = M2_SETTINGS_MOUNT_LINE
        npmrc_mount = NPMRC_MOUNT_LINE
        gitconfig_mount = GITCONFIG_MOUNT_LINE
        managed_volume_entries = (
            managed_volume_keys("venv", repo_name, spec.name)
            + managed_volume_keys("m2", repo_name, spec.name)
            + managed_volume_keys("gradle", repo_name, spec.name)
            + managed_volume_keys("docker", repo_name, spec.name)
        )
        # Security-block lines are managed: the base, docker and caps
        # variants are all stripped, then the desired variant is
        # re-injected. The retired podman-era variant is content-identical
        # to the docker one (apparmor/seccomp unconfined, /dev/fuse), so
        # no extra strip entries are needed for it. ``privileged: true``
        # is legacy (pre-podman DinD) and only ever stripped. Block keys
        # (security_opt/cap_add/devices) are kept when they carry
        # non-managed children (user additions).
        security_lines = list(
            dict.fromkeys(
                DOCKER_CAPS_SECURITY_LINES + DOCKER_SECURITY_LINES + BASE_SECURITY_LINES
            )
        )
        block_keys = ("    security_opt:", "    cap_add:", "    devices:")
        managed_lines = {
            venv_mount,
            legacy_venv_mount,
            m2_mount,
            m2_settings_mount,
            gradle_mount,
            docker_mount,
            caps_docker_mount,
            legacy_podman_mount,
            legacy_podman_user_mount,
            legacy_podman_caps_mount,
            legacy_dind_mount,
            npmrc_mount,
            gitconfig_mount,
            f"  {managed_volume_name('venv', repo_name, spec.name)}:",
            f"  {managed_volume_name('m2', repo_name, spec.name)}:",
            f"  {managed_volume_name('gradle', repo_name, spec.name)}:",
            f"  {managed_volume_name('docker', repo_name, spec.name)}:",
            *managed_volume_entries,
            *security_lines,
            *spec.legacy_env_lines,
            *spec.legacy_mount_lines,
            DOCKER_HOST_ENV_LINE,
            TESTCONTAINERS_RYUK_ENV_LINE,
            SSH_AGENT_MOUNT_LINE,
            SSH_AGENT_SOCK_ENV_LINE,
            "    privileged: true",
        }

        has_docker = "docker" in optional_features
        # Managed line: the reconciler rewrites any existing entrypoint
        # value (legacy ["<binary>"], legacy DinD docker-init lists and
        # the current docker-feature wrapper alike) to the desired one,
        # so entrypoint changes propagate via reconfigure alone.
        desired_entrypoint = managed_entrypoint(spec.binary, has_docker)

        # Determine which Java build tools are enabled
        tools = java_build_tools or []
        has_maven = "maven" in tools
        has_gradle = "gradle" in tools

        lines = compose_text.split("\n")

        if port_mappings is not None:
            lines = ComposeGenerator._strip_managed_ports(lines)
        if ssh_files is not None:
            lines = ComposeGenerator._strip_managed_ssh_files(lines)

        # Pass 1: drop managed footprints, rewrite entrypoint value.
        # Block keys (security_opt/cap_add/devices) survive when they
        # carry non-managed list children (user additions); otherwise
        # they are dropped along with their managed children.
        out: List[str] = []
        i = 0
        while i < len(lines):
            line = lines[i]
            if line in block_keys and line in managed_lines:
                j = i + 1
                has_custom_child = False
                while j < len(lines) and lines[j].startswith("      - "):
                    if lines[j] not in managed_lines:
                        has_custom_child = True
                    j += 1
                if has_custom_child:
                    out.append(line)
                    i += 1
                    continue
            if line in managed_lines:
                i += 1
                continue
            match = re.match(r"^(\s*entrypoint:\s*)(.*)$", line)
            if match:
                out.append(f"{match.group(1)}{desired_entrypoint}")
                i += 1
                continue
            out.append(line)
            i += 1
        lines = out

        # Pass 2: drop orphaned empty top-level volumes: header.
        lines = ComposeGenerator._drop_empty_volumes_header_lines(lines)

        # Normalize: collapse trailing blank lines before re-injecting.
        lines = ComposeGenerator._strip_trailing_blank_lines(lines)

        # Pass 3: re-inject footprints for the desired feature set.
        if has_docker:
            security_block = list(
                DOCKER_CAPS_SECURITY_LINES if docker_caps else DOCKER_SECURITY_LINES
            )
        else:
            security_block = list(BASE_SECURITY_LINES)
        lines = ComposeGenerator._insert_after_block(
            lines, "    working_dir", security_block
        )

        # Managed sandbox-interior endpoints (environment block):
        # anchored after the XDG entries so the reconciled file matches
        # the fresh render byte for byte. The ssh-agent entry is always
        # on (not feature-gated); the Docker API entry and the Ryuk
        # reaper entry are docker-feature-gated. Insert the agent line
        # first so the Docker pair lands between XDG and the agent
        # entry, matching the fresh render order.
        lines = ComposeGenerator._insert_after_line(
            lines, "      - XDG_CACHE_HOME", SSH_AGENT_SOCK_ENV_LINE
        )
        if has_docker:
            # Reverse order on the same anchor: both lines land directly
            # after XDG_CACHE_HOME, DOCKER_HOST first, Ryuk second.
            lines = ComposeGenerator._insert_after_line(
                lines, "      - XDG_CACHE_HOME", TESTCONTAINERS_RYUK_ENV_LINE
            )
            lines = ComposeGenerator._insert_after_line(
                lines, "      - XDG_CACHE_HOME", DOCKER_HOST_ENV_LINE
            )

        # Managed agent environment entries: legacy lines (removed
        # keys, e.g. the pre-v2 OPENCODE_TUI_CONFIG entry) were stripped
        # in pass 1; any current entries missing from a stale or
        # hand-edited file (e.g. the v2 step-limit defaults on a
        # migrated harness) are injected before the OCF_LOCAL_REPO_ROOT
        # line, matching the fresh render's environment order. Existing
        # entries are never rewritten — user edits survive.
        agent_env_missing = [
            line
            for line in spec.compose_env_fragment.splitlines()
            if line.startswith("      - ")
            and line not in lines
            and line not in spec.legacy_env_lines
        ]
        if agent_env_missing and any(
            existing.startswith("      - OCF_LOCAL_REPO_ROOT=") for existing in lines
        ):
            lines = ComposeGenerator._insert_before_line(
                lines, "      - OCF_LOCAL_REPO_ROOT=", agent_env_missing
            )

        # Injection order must match render_compose_template exactly so a
        # fresh render survives the reconciler unchanged.
        mounts: List[str] = []
        mounts.append(npmrc_mount)
        mounts.append(gitconfig_mount)
        if "python" in optional_features:
            mounts.append(venv_mount)
        if "java" in optional_features:
            if has_maven:
                mounts.append(m2_mount)
                mounts.append(m2_settings_mount)
            if has_gradle:
                mounts.append(gradle_mount)
        if has_docker:
            mounts.append(caps_docker_mount if docker_caps else docker_mount)
        # Directory target: no /dev/null fallback, so the lines are only
        # injected when the feature is on, the host ~/.ssh exists and
        # the allowlist is non-empty (mirrors the fresh-render gate in
        # render_compose_template). Private key material never enters
        # the allowlist (prompt-time validation).
        if ssh_files and "ssh" in optional_features and host_ssh_dir_path(True):
            mounts.extend(ssh_file_mount_line(rel) for rel in ssh_files)
        # Managed ssh-agent socket directory mount, always on: last
        # managed mount, after the ssh per-file block (fresh-render
        # order). The fixed host path (OCF_SSH_AGENT_DIR in .env) is
        # what makes this a static compose line — launch adds nothing
        # to `docker compose run` for agent forwarding.
        mounts.append(SSH_AGENT_MOUNT_LINE)
        if mounts:
            lines = ComposeGenerator._insert_before_line(
                lines, "    entrypoint", mounts
            )

        vol_keys: List[str] = []
        if "python" in optional_features:
            vol_keys.extend(managed_volume_keys("venv", repo_name, spec.name))
        if has_docker:
            vol_keys.extend(managed_volume_keys("docker", repo_name, spec.name))
        if "java" in optional_features:
            if has_maven:
                vol_keys.extend(managed_volume_keys("m2", repo_name, spec.name))
            if has_gradle:
                vol_keys.extend(managed_volume_keys("gradle", repo_name, spec.name))
        if vol_keys:
            lines = ComposeGenerator._ensure_volumes_block_lines(lines, vol_keys)

        if port_mappings:
            port_block = ["    ports:"] + [f"      - {p}" for p in port_mappings]
            lines = ComposeGenerator._insert_after_block(
                lines, "    working_dir", port_block
            )

        return "\n".join(lines) + "\n"

    @staticmethod
    def _strip_managed_ssh_files(lines: List[str]) -> List[str]:
        """Remove ssh-feature mount lines.

        Drops every managed per-file mount (``${OCF_SSH_DIR_PATH}/...``
        prefix family) and the legacy whole-directory ``~/.ssh`` mount
        line from pre-change harnesses. User-added volumes are kept.
        """
        return [
            line
            for line in lines
            if line != SSH_MOUNT_LINE and not line.startswith(SSH_FILE_MOUNT_PREFIX)
        ]

    @staticmethod
    def _strip_managed_ports(lines: List[str]) -> List[str]:
        """Remove a managed '    ports:' key and its list children."""
        out: List[str] = []
        in_ports = False
        for line in lines:
            if not in_ports:
                if line == "    ports:":
                    in_ports = True
                else:
                    out.append(line)
                continue
            if line.startswith("      - "):
                continue
            if line.strip() == "":
                continue
            in_ports = False
            out.append(line)
        return out

    @staticmethod
    def _strip_trailing_blank_lines(lines: List[str]) -> List[str]:
        result = list(lines)
        while result and result[-1].strip() == "":
            result.pop()
        return result

    @staticmethod
    def _drop_empty_volumes_header_lines(lines: List[str]) -> List[str]:
        out: List[str] = []
        i = 0
        while i < len(lines):
            if ComposeGenerator._is_top_level_key(lines[i], "volumes:"):
                j = i + 1
                while j < len(lines) and lines[j].strip() == "":
                    j += 1
                has_child = j < len(lines) and (
                    lines[j].startswith(" ") or lines[j].startswith("\t")
                )
                if not has_child:
                    i += 1
                    continue
            out.append(lines[i])
            i += 1
        return out

    @staticmethod
    def _insert_after_line(lines: List[str], prefix: str, content: str) -> List[str]:
        out: List[str] = []
        inserted = False
        for line in lines:
            out.append(line)
            if not inserted and line.startswith(prefix):
                out.append(content)
                inserted = True
        return out

    @staticmethod
    def _insert_after_block(
        lines: List[str], prefix: str, contents: List[str]
    ) -> List[str]:
        out: List[str] = []
        inserted = False
        for line in lines:
            out.append(line)
            if not inserted and line.startswith(prefix):
                out.extend(contents)
                inserted = True
        return out

    @staticmethod
    def _insert_before_line(
        lines: List[str], prefix: str, contents: List[str]
    ) -> List[str]:
        out: List[str] = []
        inserted = False
        for line in lines:
            if not inserted and line.startswith(prefix):
                out.extend(contents)
                inserted = True
            out.append(line)
        return out

    @staticmethod
    def _ensure_volumes_block_lines(lines: List[str], vol_keys: List[str]) -> List[str]:
        idx: int = -1
        for i, line in enumerate(lines):
            if ComposeGenerator._is_top_level_key(line, "volumes:"):
                idx = i
                break
        if idx >= 0:
            return lines[: idx + 1] + vol_keys + lines[idx + 1 :]
        return lines + ["", "volumes:"] + vol_keys

    @staticmethod
    def _is_top_level_key(line: str, key: str) -> bool:
        """True if line is a YAML key at column 0 (no indentation)."""
        return not line[:1].isspace() and line.strip() == key
