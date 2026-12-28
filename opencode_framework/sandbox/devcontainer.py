"""Devcontainer file generation and feature reconciliation."""

import json
from typing import List, Optional, Tuple

from opencode_framework.agent.registry import DEFAULT_TOOL, ToolSpec, get_tool_spec
from opencode_framework.generators.base import FileGenerator, GenerationContext
from opencode_framework.generators.templates import (
    DOCKER_API_SOCKET_PATH,
    TemplateHandler,
)

# Lock file the devcontainer CLI writes next to devcontainer.json during
# builds: it pins the resolved feature digests (the version tags in
# devcontainer.json are ignored for matching entries). ``launch --force``
# removes it so the rebuild re-resolves features.
DEVCONTAINER_LOCK_FILENAME = "devcontainer-lock.json"


def _printf_script_stage(script_lines: Tuple[str, ...]) -> str:
    """Render script lines into a Dockerfile ``RUN printf`` stage.

    Each script line becomes one single-quoted ``printf '%s\\n'``
    argument followed by a Dockerfile line continuation; ``%s`` emits
    argument bytes verbatim (no escape interpretation), so backslashes
    and dollar signs pass through untouched, and the quoting keeps the
    build-time shell away from them. Script lines must not contain
    single quotes — the callers are plain shell with double quotes
    only, and the Dockerfile stage ends with ``sh -n`` as a belt-and-
    suspenders syntax check.

    Args:
        script_lines: Lines of the script to bake.

    Returns:
        The ``RUN printf ... > <target>`` Dockerfile stage up to (not
        including) the redirect target.
    """
    body = "".join(f"      '{line}' \\\n" for line in script_lines)
    return f"RUN printf '%s\\n' \\\n{body}"


class DevcontainerGenerator(FileGenerator):
    """Generates devcontainer.json in the tool's config directory."""

    PLACEHOLDER_DOCKERFILE_INITIALIZER = "{{DOCKERFILE_INITIALIZER}}"

    APT_PACKAGES_FEATURE_URL = "ghcr.io/devcontainers-extra/features/apt-packages:1"
    LEGACY_DIND_FEATURE_URL = "ghcr.io/devcontainers/features/docker-in-docker:2"

    # Docker ships as plain apt packages merged into the base
    # apt-packages feature (the one that also installs ripgrep), keeping
    # the engine distro-tracked instead of pulling a third-party repo
    # with GPG keys into the image build. docker.io is the daemon+CLI
    # (29.x on resolute; also provides dockerd-rootless.sh for standard
    # mode); docker-compose-v2 and docker-buildx register the docker
    # CLI plugins; rootlesskit, slirp4netns, passt and uidmap
    # (newuidmap/newgidmap, setuid) are the Rootless Docker requirements
    # for the standard-mode vscode agent; fuse-overlayfs/fuse3 cover the
    # rootless storage-driver fallback (the security block passes
    # /dev/fuse for exactly that). Validated on resolute with docker.io
    # 29.1.3 / containerd 2.2.2 / runc 1.4.0.
    DOCKER_PACKAGES = (
        "docker.io,docker-compose-v2,docker-buildx,rootlesskit,"
        "slirp4netns,passt,uidmap,fuse-overlayfs,fuse3,iptables"
    )

    # The engine-specific names of the pre-Docker (podman) package set,
    # kept only as a migration marker: the reconfigure package refresh
    # filters exactly these out and merges DOCKER_PACKAGES so the
    # rebuilt image carries the Docker engine. The rootless extras
    # (fuse-overlayfs, fuse3, uidmap, slirp4netns, passt) are shared by
    # both engines and deliberately NOT stripped — a filter/re-add of
    # shared names would reorder the list on every run and break the
    # reconfigure byte-stability contract.
    LEGACY_PODMAN_ENGINE_PACKAGES = "podman,podman-docker,podman-compose,nftables"

    # Dockerfile slot rendered when the docker feature is enabled. ONE
    # block for both daemon modes: the baked ocf-dockerd-start script
    # branches on the agent uid at runtime, so the image is
    # mode-independent and a daemon-mode flip never needs an image
    # rebuild (compose and REMOTE_USER carry the whole mode delta).
    #
    # What the block bakes:
    #   - /home/vscode/.local/share/docker, vscode-owned: the
    #     standard-mode data root. Ownership matters because the data
    #     root is a named volume and a fresh volume inherits copy-up
    #     ownership from the image (an empty root-owned directory would
    #     leave the rootless daemon unable to write its data root).
    #   - /var/lib/docker: the caps-mode data root (root writes freely).
    #   - /usr/local/bin/ocf-dockerd-start: the engine starter, shared
    #     by the compose entrypoint (managed_entrypoint). Mode branches:
    #
    #     * caps mode (rootless outer daemon, agent root): the agent
    #       already sits in the outer rootlesskit user namespace with a
    #       full multi-uid map (uid_map: 0->host-user, 1..65536 -> its
    #       subuid range), so dockerd running as that root is confined
    #       by the same namespace - rootless from the host perspective,
    #       never host root - without another rootlesskit layer
    #       (a nested rootlesskit needs setuid newuidmap for multi-line
    #       uid_map, which is EPERM at userns depth 1: probed, "write to
    #       uid_map failed: Operation not permitted"). The sandbox
    #       mounts /sys/fs/cgroup read-only and cgroup2 per-mount ro
    #       cannot be remounted rw (EACCES), but a tmpfs shadow followed
    #       by a fresh cgroup2 mount IS permitted and writable - so the
    #       script remounts /proc/sys rw (rootful bridge networking
    #       writes ip_forward et al; the inherited ro flag is the outer
    #       rootless daemon legacy), shadows /sys/fs/cgroup, and then
    #       enables the cgroup controllers. runc (cgroupfs driver, no
    #       systemd here) enables controllers in the cgroup-namespace root
    #       subtree_ control; the kernel no-internal-process rule blocks
    #       domain controllers (memory) while any process lives in the root,
    #       and once runc hit that wall it left /docker in threaded
    #       mode and every resource-flagged docker run failed with
    #       "cannot enter cgroupv2 /sys/fs/cgroup/docker with domain
    #       controllers" (probed both ways). Relocating the sandbox
    #       processes into a child cgroup FIRST keeps the root
    #       process-free; +cpu +memory +pids then enable cleanly and
    #       inner containers get real limits (verified: memory.max,
    #       pids.max, cpu.max land in docker/<id>). Order is critical:
    #       after a runc write has poisoned the state, process moves
    #       themselves fail (EOPNOTSUPP) until the controllers are
    #       disabled again. Every step is tolerant: without them plain
    #       docker runs still work, limits are just ignored.
    #     * standard mode (rootful outer daemon, agent vscode): Rootless
    #       Docker proper - dockerd-rootless.sh starts dockerd under
    #       rootlesskit (pasta/slirp4netns networking) as the
    #       unprivileged vscode account, the upstream-documented
    #       pattern for running Docker inside an unprivileged container.
    #       Needs the subuid/subgid ranges the base image useradd
    #       already allocated, the setuid uidmap helpers and a writable
    #       XDG_RUNTIME_DIR (rootlesskit state; /run is root-owned).
    #
    #   - /var/run/docker.sock -> /tmp/ocf-docker.sock symlink: the
    #     daemon binds in /tmp (the standard-mode vscode agent cannot
    #     bind under root-owned /run) while default-path Docker clients
    #     keep working - and testcontainers-java, which prefers the
    #     local unix socket over DOCKER_HOST (1.21 behavior, probed:
    #     "Found Docker environment with local Unix socket"), lands on
    #     the sandbox engine deterministically.
    #   - Ryuk (testcontainers' reaper) runs UNPRIVILEGED via the
    #     TESTCONTAINERS_RYUK_CONTAINER_PRIVILEGED compose environment
    #     entry (TESTCONTAINERS_RYUK_ENV_LINE in generators/templates.py,
    #     not here): privileged inner containers cannot mount a fresh
    #     sysfs from inside a user namespace (kernel rule; probed with
    #     both runc and crun). The entry is not baked by this block so
    #     the image stays daemon-mode-independent and the value rides
    #     the managed compose environment like DOCKER_HOST.
    #   - storage driver stays auto-detected: overlay2 on the
    #     volume-backed data root (caps mode, probed; also the rootless
    #     default on kernels >= 5.11) with the fuse-overlayfs fallback
    #     for older ones.
    #   - Build-time assertions: sh -n validates the starter script
    #     syntax, test -L the socket symlink (fail the build loudly if
    #     either regresses).
    #
    # Validated end-to-end in a caps-mode sandbox (docker.io 29.1.3):
    # docker run/build/compose, port publishing via iptables DNAT,
    # user-defined networks (the allocator skips the sandbox subnet on
    # its own - no --default-address-pool needed), embedded DNS by
    # container name and alias, exec/logs/cp, resource limits, and the
    # testcontainers suites: python 4.15 fully, java 2.0.5 fully (java
    # 1.x is rejected by the daemon: Docker 29 dropped API < 1.44 and
    # old docker-java speaks 1.32 - documented for users).
    # The ocf-dockerd-start script, one entry per output line (see the
    # block comment above for the design). Plain tuple plus the
    # _printf_script_stage render below: hand-rolled printf-quoted
    # literals are brittle across ~60 wrapped lines, and the render is
    # byte-deterministic for the reconciler's strip/re-inject contract.
    # Constraint inherited from the render: no single quotes in lines.
    _DOCKER_STARTER_SCRIPT: Tuple[str, ...] = (
        "#!/bin/sh",
        "# OCF docker feature: start the Docker engine, wait for readiness,",
        "# then return so the entrypoint can exec the agent. Fail-soft: the",
        "# agent still starts when the daemon cannot; errors land in the log.",
        "SOCKET=/tmp/ocf-docker.sock",
        "LOG=/tmp/ocf-docker.log",
        "PIDFILE=/tmp/ocf-dockerd.pid",
        'rm -f "$SOCKET" "$PIDFILE"',
        'if [ "$(id -u)" = "0" ]; then',
        "  # Caps mode (rootless outer daemon): the agent is root inside the",
        "  # outer rootlesskit userns, so dockerd runs confined by that",
        "  # namespace too - rootless from the host perspective, without",
        "  # another rootlesskit layer (nested newuidmap is EPERM at depth 1).",
        "  mount -o remount,rw /proc/sys 2>/dev/null || true",
        "  if mount -t tmpfs tmpfs /sys/fs/cgroup 2>/dev/null; then",
        "    mount -t cgroup2 none /sys/fs/cgroup 2>/dev/null || true",
        "  fi",
        "  # Enable the cgroup controllers for inner containers: runc needs",
        "  # the cgroup-ns root process-free (kernel no-internal-process",
        "  # rule), so the sandbox processes relocate into a child cgroup",
        "  # FIRST. Tolerant: without it plain runs still work, limits are",
        "  # just ignored (the degraded state the retired engine shipped).",
        "  if [ -w /sys/fs/cgroup/cgroup.procs ] && \\",
        "    mkdir -p /sys/fs/cgroup/agent 2>/dev/null; then",
        "    for p in $(cat /sys/fs/cgroup/cgroup.procs); do",
        '      echo "$p" > /sys/fs/cgroup/agent/cgroup.procs \\',
        "        2>/dev/null || true",
        "    done",
        "    echo +cpu +memory +pids > /sys/fs/cgroup/cgroup.subtree_control \\",
        "      2>/dev/null || true",
        "  fi",
        "  dockerd \\",
        "    --data-root=/var/lib/docker \\",
        "    --exec-root=/tmp/ocf-docker-exec \\",
        "    -H unix://$SOCKET \\",
        "    --pidfile=$PIDFILE \\",
        "    --exec-opt native.cgroupdriver=cgroupfs \\",
        "    --log-level=warn > $LOG 2>&1 &",
        "else",
        "  # Standard mode (rootful outer daemon): Rootless Docker proper -",
        "  # dockerd-rootless.sh (rootlesskit + pasta/slirp4netns) as vscode.",
        "  XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-/tmp/ocf-docker-xdg}",
        "  export XDG_RUNTIME_DIR",
        '  mkdir -p "$XDG_RUNTIME_DIR" 2>/dev/null || true',
        '  chmod 700 "$XDG_RUNTIME_DIR" 2>/dev/null || true',
        "  dockerd-rootless.sh \\",
        "    --data-root=/home/vscode/.local/share/docker \\",
        '    --exec-root="$XDG_RUNTIME_DIR/docker" \\',
        "    -H unix://$SOCKET \\",
        "    --pidfile=$PIDFILE \\",
        "    --exec-opt native.cgroupdriver=cgroupfs \\",
        "    --log-level=warn > $LOG 2>&1 &",
        "fi",
        "# Bounded readiness wait: the agent starts anyway after it.",
        "i=0",
        'while [ "$i" -lt 30 ]; do',
        "  DOCKER_HOST=unix://$SOCKET /usr/bin/docker info >/dev/null 2>&1 \\",
        "    && exit 0",
        "  sleep 1",
        "  i=$((i + 1))",
        "done",
        'echo "Warning: dockerd not ready within 30s; see $LOG" >&2',
        "exit 0",
    )

    DOCKER_DOCKERFILE_BLOCK = (
        "RUN mkdir -p /home/vscode/.local/share/docker && \\\n"
        "    chown vscode:vscode /home/vscode/.local/share/docker\n"
        "RUN mkdir -p /var/lib/docker\n"
        + _printf_script_stage(_DOCKER_STARTER_SCRIPT)
        + "      > /usr/local/bin/ocf-dockerd-start && \\\n"
        "    chmod +x /usr/local/bin/ocf-dockerd-start && \\\n"
        "    sh -n /usr/local/bin/ocf-dockerd-start\n"
        + f"RUN ln -sf {DOCKER_API_SOCKET_PATH} /var/run/docker.sock && \\\n"
        "    test -L /var/run/docker.sock"
    )

    FEATURE_URL_MAP: dict = {
        "python": "ghcr.io/devcontainers/features/python:1",
        "nodejs": "ghcr.io/devcontainers/features/node:1",
        "java": "ghcr.io/devcontainers/features/java:1",
    }

    _JAVA_BUILD_TOOL_PARAM = {"maven": "installMaven", "gradle": "installGradle"}

    _FEATURE_DEFAULTS: dict = {
        "python": {
            "version": "${localEnv:PYTHON_VERSION:3.14}",
            "toolsToInstall": "uv,poetry,virtualenv,pipenv,black,pytest",
        },
        "nodejs": {
            "version": "${localEnv:NODE_VERSION:lts}",
        },
        "java": {
            "version": "${localEnv:JAVA_VERSION:25}",
        },
    }

    def generate(self, ctx: GenerationContext) -> None:
        """Generate devcontainer configuration (build-only)."""
        devcontainer = self._generate_scratch(ctx)

        dc_path = ctx.config_dir / "devcontainer.json"
        dc_path.write_text(json.dumps(devcontainer, indent=2) + "\n")

    @staticmethod
    def _load_template() -> dict:
        """Load devcontainer template from package resources."""
        return TemplateHandler.load_devcontainer_template()

    @staticmethod
    def _build_install_block(spec: ToolSpec) -> str:
        """Build the Dockerfile install block for a tool spec.

        ARG declarations for the spec's build args followed by the
        install snippet; empty when the tool installs via a
        devcontainer feature instead.

        Args:
            spec: Tool spec providing build args and install snippet

        Returns:
            Install block lines, or "" for feature-installed tools
        """
        lines: List[str] = [f"ARG {arg}=latest" for arg in spec.install.build_args]
        if spec.install.dockerfile_snippet:
            lines.append(spec.install.dockerfile_snippet)
        return "\n".join(lines)

    @staticmethod
    def _build_dockerfile_initializer(
        agent_tool: str = DEFAULT_TOOL,
        optional_features: Optional[List[str]] = None,
    ) -> str:
        """Build the initializeCommand for Dockerfile generation.

        Loads the dockerfile template, injects the tool's install block
        into the {{AGENT_INSTALL}} slot and the Docker engine setup into
        the {{DOCKER_SUPPORT}} slot, and wraps the content in a quoted
        heredoc that writes the Dockerfile into the tool's config
        directory (workspace-relative at initializeCommand runtime).
        The quoted delimiter keeps the content byte-for-byte verbatim —
        no shell expansion and no backslash-sequence interpretation.
        A ``mkdir -p`` guard ensures the gitignored ``runtime_data/``
        exists on config worktrees recreated from a pushed branch.

        The engine block is mode-independent (the baked
        ocf-dockerd-start script branches on the agent uid at runtime),
        so a daemon-mode flip never changes the rendered Dockerfile and
        the image does not need a rebuild: compose and REMOTE_USER carry
        the whole mode delta.

        Args:
            agent_tool: Agent tool name ("opencode" | "qwen" | "dsh-freehand")
            optional_features: Enabled optional features; the docker
                feature renders the Docker Dockerfile block, others drop
                the slot line

        Returns:
            Shell command string for initializeCommand
        """
        spec = get_tool_spec(agent_tool)
        dockerfile_content = TemplateHandler.load_dockerfile_template()
        install_block = DevcontainerGenerator._build_install_block(spec)
        if install_block:
            dockerfile_content = dockerfile_content.replace(
                "{{AGENT_INSTALL}}", install_block
            )
        else:
            dockerfile_content = dockerfile_content.replace("\n{{AGENT_INSTALL}}", "")
        if optional_features and "docker" in optional_features:
            dockerfile_content = dockerfile_content.replace(
                "{{DOCKER_SUPPORT}}\n",
                DevcontainerGenerator.DOCKER_DOCKERFILE_BLOCK + "\n",
            )
        else:
            dockerfile_content = dockerfile_content.replace("{{DOCKER_SUPPORT}}\n", "")
        return (
            f"mkdir -p {spec.config_dirname}/runtime_data"
            f" && cat > {spec.config_dirname}/runtime_data/Dockerfile"
            f" <<'OCF_DOCKERFILE_EOF'\n"
            f"{dockerfile_content}"
            "OCF_DOCKERFILE_EOF"
        )

    @staticmethod
    def _reconcile_java_build_tools(
        features: dict, java_build_tools: List[str]
    ) -> None:
        """Set installMaven and installGradle flags on the Java feature.

        Args:
            features: The features dict (mutated in place)
            java_build_tools: List of enabled tools (e.g. ["maven"],
                ["gradle"], ["maven", "gradle"])
        """
        java_url = DevcontainerGenerator.FEATURE_URL_MAP["java"]
        if java_url not in features:
            return

        maven_installed = "maven" in java_build_tools
        gradle_installed = "gradle" in java_build_tools

        features[java_url]["installMaven"] = maven_installed
        features[java_url]["installGradle"] = gradle_installed

    def _generate_scratch(self, ctx: GenerationContext) -> dict:
        """Generate devcontainer config from template (build-only)."""
        template = DevcontainerGenerator._load_template()
        spec = get_tool_spec(ctx.agent_tool)

        features = dict(template.get("features", {}))
        devcontainer = dict(template)
        self._add_agent_install(devcontainer, features, spec)
        self._add_optional_features(
            features,
            ctx.optional_features,
            java_build_tools=ctx.java_build_tools,
        )

        devcontainer["features"] = features

        if self.PLACEHOLDER_DOCKERFILE_INITIALIZER in devcontainer.get(
            "initializeCommand", ""
        ):
            devcontainer["initializeCommand"] = self._build_dockerfile_initializer(
                ctx.agent_tool, ctx.optional_features
            )

        return devcontainer

    @staticmethod
    def _add_agent_install(devcontainer: dict, features: dict, spec: ToolSpec) -> None:
        """Fill the agent install slots in the devcontainer config.

        Feature-installed tools get their devcontainer feature entry with
        a localEnv version pin; Dockerfile-installed tools get their
        build args on the build section instead.

        Args:
            devcontainer: Devcontainer config dict (mutated for build args)
            features: Features dict (mutated for feature-installed tools)
            spec: Tool spec providing the install mechanism
        """
        install = spec.install
        if install.devcontainer_feature:
            version_env = install.feature_version_env or "OCF_AGENT_VERSION"
            features[install.devcontainer_feature] = {
                "version": f"${{localEnv:{version_env}:latest}}"
            }
        if install.build_args:
            build = devcontainer.setdefault("build", {})
            build["args"] = {
                arg: f"${{localEnv:{arg}:latest}}" for arg in install.build_args
            }

    @staticmethod
    def _merge_apt_packages(features: dict, packages_to_add: List[str]) -> None:
        """Merge packages into the base apt-packages feature entry.

        Preserves the packages already listed (e.g. ripgrep); creates
        the entry when absent.

        Args:
            features: The features dict (mutated in place)
            packages_to_add: apt package names to merge in
        """
        entry = features.setdefault(DevcontainerGenerator.APT_PACKAGES_FEATURE_URL, {})
        packages = [
            p.strip() for p in str(entry.get("packages", "")).split(",") if p.strip()
        ]
        for pkg in packages_to_add:
            if pkg not in packages:
                packages.append(pkg)
        entry["packages"] = ",".join(packages)

    @staticmethod
    def _filter_apt_packages(features: dict, packages_to_remove: List[str]) -> None:
        """Filter packages out of the base apt-packages feature entry.

        Keeps unrelated packages (ripgrep); a no-op when the entry is
        absent.

        Args:
            features: The features dict (mutated in place)
            packages_to_remove: apt package names to drop
        """
        entry = features.get(DevcontainerGenerator.APT_PACKAGES_FEATURE_URL)
        if not isinstance(entry, dict):
            return
        packages = [
            p.strip() for p in str(entry.get("packages", "")).split(",") if p.strip()
        ]
        remove = set(packages_to_remove)
        entry["packages"] = ",".join(p for p in packages if p not in remove)

    @staticmethod
    def _add_one_feature(features: dict, key: str) -> None:
        """Add a single optional feature by its key.

        The docker feature has no devcontainer feature URL of its own;
        its apt packages are merged into the base apt-packages feature
        (preserving the packages already listed, e.g. ripgrep). The
        ssh feature has no devcontainer footprint at all: the ssh
        binary comes from the base image's common-utils feature and
        the feature's state lives in the compose per-file mounts.
        """
        if key == "docker":
            DevcontainerGenerator._merge_apt_packages(
                features, DevcontainerGenerator.DOCKER_PACKAGES.split(",")
            )
            return
        url = DevcontainerGenerator.FEATURE_URL_MAP.get(key)
        if url is not None:
            features[url] = dict(DevcontainerGenerator._FEATURE_DEFAULTS[key])

    @staticmethod
    def _remove_one_feature(features: dict, key: str) -> None:
        """Remove a single optional feature by its key.

        The docker feature filters its apt packages out of the base
        apt-packages feature, keeping unrelated packages (ripgrep).
        The ssh feature is a no-op here (no devcontainer footprint;
        its state lives in the compose per-file mounts).
        """
        if key == "docker":
            DevcontainerGenerator._filter_apt_packages(
                features, DevcontainerGenerator.DOCKER_PACKAGES.split(",")
            )
            return
        url = DevcontainerGenerator.FEATURE_URL_MAP.get(key)
        if url is not None:
            features.pop(url, None)

    @staticmethod
    def _add_optional_features(
        features: dict,
        optional_features: List[str],
        java_build_tools: Optional[List[str]] = None,
    ) -> None:
        """Add optional features to the features dict.

        Uses variable substitution for configurable values with defaults.
        """
        for key in optional_features:
            DevcontainerGenerator._add_one_feature(features, key)

        # Reconcile Java build tools after all features are added
        if java_build_tools is not None:
            DevcontainerGenerator._reconcile_java_build_tools(
                features, java_build_tools
            )

    @staticmethod
    def detect_build_tools(devcontainer: dict) -> List[str]:
        """Detect currently-enabled Java build tools from devcontainer config.

        Args:
            devcontainer: Parsed devcontainer.json content

        Returns:
            List of enabled build tools (e.g. ["maven"], ["gradle"],
            ["maven","gradle"]). Empty when Java is present without
            explicit install flags.
        """
        raw_features = devcontainer.get("features", {})
        features = raw_features if isinstance(raw_features, dict) else {}
        java_url = DevcontainerGenerator.FEATURE_URL_MAP.get("java")

        if java_url is None or java_url not in features:
            return []

        java_feature = features[java_url]
        if not isinstance(java_feature, dict):
            return []

        tools: List[str] = []
        if java_feature.get("installMaven"):
            tools.append("maven")
        if java_feature.get("installGradle"):
            tools.append("gradle")

        return tools

    @classmethod
    def detect(cls, devcontainer: dict) -> List[str]:
        """Detect currently-enabled optional features.

        The legacy ``docker-in-docker`` feature URL (pre-Docker
        harnesses) and the old podman package set (pre-Docker engines)
        are reported as the ``docker`` feature so the feature menu and
        reconcilers treat old configs as docker-enabled.

        Args:
            devcontainer: Parsed devcontainer.json content

        Returns:
            List of enabled optional feature keys
        """
        raw_features = devcontainer.get("features", {})
        features = raw_features if isinstance(raw_features, dict) else {}
        detected = [key for key, url in cls.FEATURE_URL_MAP.items() if url in features]
        entry = features.get(cls.APT_PACKAGES_FEATURE_URL)
        packages = (
            [p.strip() for p in str(entry.get("packages", "")).split(",")]
            if isinstance(entry, dict)
            else []
        )
        has_docker = (
            cls.LEGACY_DIND_FEATURE_URL in features
            or "podman" in packages
            or "docker.io" in packages
        )
        if has_docker and "docker" not in detected:
            detected.append("docker")
        # The ssh feature has no devcontainer footprint (the ssh binary
        # comes from common-utils); its state is detected from the
        # compose per-file mounts by update_features, not here.
        return detected

    @classmethod
    def reconcile_agent_install(cls, devcontainer: dict, spec: ToolSpec) -> bool:
        """Reconcile the agent tool's devcontainer feature entry.

        The optional-feature delta above never touches the agent install
        entry, so a tool that moved to a different feature (opencode:
        the jsburckhardt v1-era feature → the OCF feature resolving the
        v2 line) keeps pulling the old one until it is swapped
        explicitly. Legacy keys listed in
        ``InstallSpec.legacy_devcontainer_features`` are removed and the
        current key is added with the standard version pin when absent;
        an existing current entry is left untouched so user-edited
        options survive.

        Args:
            devcontainer: Parsed devcontainer.json content (mutated)
            spec: Tool spec providing the install mechanism

        Returns:
            True when a legacy key was removed or the current key added.
        """
        install = spec.install
        if not install.devcontainer_feature:
            return False
        raw_features = devcontainer.setdefault("features", {})
        features = raw_features if isinstance(raw_features, dict) else {}
        if raw_features is not features:
            devcontainer["features"] = features
        changed = False
        for legacy in install.legacy_devcontainer_features:
            if legacy in features:
                del features[legacy]
                changed = True
        if install.devcontainer_feature not in features:
            version_env = install.feature_version_env or "OCF_AGENT_VERSION"
            features[install.devcontainer_feature] = {
                "version": f"${{localEnv:{version_env}:latest}}"
            }
            changed = True
        return changed

    @classmethod
    def migrate_legacy_dind(
        cls, devcontainer: dict, active_features: List[str]
    ) -> bool:
        """Migrate the legacy docker-in-docker feature key to packages.

        Pre-Docker harnesses carry the upstream ``docker-in-docker:2``
        feature; detect() reports it as the ``docker`` feature. The
        stale key is removed and, when docker stays active, the Docker
        apt packages are merged into the base apt-packages feature so
        the rebuilt image carries the Docker engine. A harness with
        docker deselected keeps the key removal only.

        Args:
            devcontainer: Parsed devcontainer.json content (mutated)
            active_features: Final feature selection after prompts

        Returns:
            True when a legacy key was migrated.
        """
        raw_features = devcontainer.setdefault("features", {})
        features = raw_features if isinstance(raw_features, dict) else {}
        if raw_features is not features:
            devcontainer["features"] = features
        if cls.LEGACY_DIND_FEATURE_URL not in features:
            return False
        del features[cls.LEGACY_DIND_FEATURE_URL]
        if "docker" in active_features:
            cls._add_one_feature(features, "docker")
        return True

    @classmethod
    def apply_delta(
        cls,
        devcontainer: dict,
        add: List[str],
        remove: List[str],
        java_build_tools: Optional[List[str]] = None,
    ) -> dict:
        """Surgically apply feature changes to a devcontainer dict.

        Mutates the features dict in place, preserving any features and
        parameters that are not part of the requested change.

        Args:
            devcontainer: Parsed devcontainer.json content (mutated)
            add: Feature keys to add
            remove: Feature keys to remove
            java_build_tools: List of enabled Java build tools (for reconciliation)

        Returns:
            The same devcontainer dict, mutated.
        """
        raw_features = devcontainer.setdefault("features", {})
        features = raw_features if isinstance(raw_features, dict) else {}
        if raw_features is not features:
            devcontainer["features"] = features
        for key in remove:
            cls._remove_one_feature(features, key)
        for key in add:
            cls._add_one_feature(features, key)

        # Reconcile Java build tools if Java is in the final feature set
        if java_build_tools is not None:
            cls._reconcile_java_build_tools(features, java_build_tools)

        return devcontainer
