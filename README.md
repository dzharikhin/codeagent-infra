# OpenCode Framework

Framework for attaching AI coding agents to existing projects safely.

## TL:DR
1. `git clone <framework-repo-url> /path/to/opencode-framework`
2. `uv tool install --editable .` or `pipx install -e /path/to/opencode-framework`
3. switch to the target project
4. `ocframework init`
5. `ocframework launch`
6. profit. now you can start tweak the framework to the target project

See [vision.md](vision.md) for project goals, scope, and architecture.

> **Tools:** the framework supports **profiles** (`opencode`, `qwen` —
> vanilla tool + sandbox contract, template content shipped by the
> framework) and **flavors** (`dsh-freehand` — a standalone tool
> repository whose project layer is materialized into the config
> worktree from a local clone; see AGENTS.md → Project Template
> Layering).

## Requirements

- Python 3.12+
- Git
- Docker
- devcontainer CLI (`@devcontainers/cli`)
- pipx

## Rootless Docker Configuration

When using rootless Docker (the default `DOCKER_CONTEXT=rootless`), the daemon and its containers sit behind a user-mode network stack — rootlesskit with `slirp4netns` or `pasta`. For the network to work well (especially for containers reaching the host), that stack may need tuning; the steps below are the usual ones. The typical use case is accessing MCPs (Model Context Protocol servers) running on your host machine from IDEs or other tools.

### Configure Host Access

1. **Enable host loopback via systemd**, optionally selecting pasta as the network driver:
   ```sh
   systemctl --user edit docker.service
   ```

   Add to the override:
   ```ini
   [Service]
   Environment="DOCKERD_ROOTLESS_ROOTLESSKIT_NET=pasta"
   Environment="DOCKERD_ROOTLESS_ROOTLESSKIT_DISABLE_HOST_LOOPBACK=false"
   ```

   By default containers cannot reach services bound to the host's `127.0.0.1`; the second line opens that via the `10.0.2.2` gateway. The first line switches the stack to pasta, the actively maintained driver (omit it to stay on the default slirp4netns). The equivalent flag form also works and can carry other rootlesskit flags: `Environment="DOCKERD_ROOTLESS_ROOTLESSKIT_FLAGS=--disable-host-loopback=false"`.

2. **Add to daemon.json**:
   ```json
   {
     "host-gateway-ips": ["10.0.2.2"]
   }
   ```

3. **Reload**:
   ```sh
   systemctl --user daemon-reload
   systemctl --user restart docker
   ```

This allows containers to reach the host using `host.docker.internal` or the configured gateway IP. More knobs of the same family (notably `DOCKERD_ROOTLESS_ROOTLESSKIT_MTU`, default 65520 — set it to the host's MTU if connections hang on VPNs) are documented in the `dockerd-rootless.sh` script.

## Installation

The framework must be installed as an editable package from a git clone:

```sh
git clone <framework-repo-url> /path/to/opencode-framework
pipx install -e /path/to/opencode-framework
```

This is the only supported installation method. The framework repository is a required runtime asset containing templates, stub auth, and shared configuration.

## Usage

### Initialize a Project

Navigate to your project repository root and run:

```sh
ocframework init
```

This command:
- validates the environment and repository
- creates a `.opencode/` directory as a Git worktree on a separate branch
- generates devcontainer configuration
- prints launch instructions

If `.opencode/` already exists, use `--force` to back it up and regenerate:

```sh
ocframework init --force
```

The backup is created at `.opencode.backup-<timestamp>` in the project root.

### Multiple Agents in One Project

Every tool initializes independently, so a project can host several harnesses
side by side — each with its own config directory, `.env`, container, volumes,
and image tag. To add a second agent next to an existing one:

```sh
ocframework init --tool qwen
```

Existing harnesses are never touched. `ocframework launch` then starts the
single configured agent automatically, or asks which one to launch when
several are configured (pass `--tool <name>` to choose explicitly, e.g. in
scripts).

### Environment Configuration

The `init` command generates `.opencode/.env` with placeholder values. Edit this file to configure environment variables for your project.

You can also use a **framework env file** at `~/.config/ocframework/.env` (or `$XDG_CONFIG_HOME/ocframework/.env`): machine-wide values shared by every harness, loaded with the lowest priority. It has two host-side roles beyond shared variables:

- `OCF_AGENT_TOOL=dsh-freehand` there is the **machine-default tool** — the default of `init`'s tool prompt and the launch target when a project carries several harnesses and neither `--tool` nor `-e OCF_AGENT_TOOL=...` names one (an unsupported name is a warning, never an error).
- `OCF_TOOLS_DIR` and `OCF_<TOOL>_SOURCE` (e.g. `OCF_DSH_FREEHAND_SOURCE`) there configure **tool-repo clone resolution** for every host command (`init`/`reconfigure`/`launch`/`diff`); the process environment wins over the file, and these keys never reach the container. Interpolation works (`${HOME}/tools`, `${VAR:-default}`).

A per-tool global environment file is also auto-loaded: `~/.config/opencode/.env` for opencode projects (on Unix-like systems) or `%APPDATA%\opencode\.env` on Windows; qwen projects use `~/.qwen/.env`, dsh-freehand projects use `~/.dsh/.env`. This file is automatically loaded if present, with the next-lowest priority.

At launch time, you can override environment variables:

```sh
# Use a different environment file
ocframework launch --env-file prod.env

# Override individual variables (can be used multiple times)
ocframework launch -e API_KEY=secret123 -e DEBUG=true
```

Environment precedence (lowest to highest):
1. Framework env file (`~/.config/ocframework/.env` — machine-wide; tool-source
keys are host-side only and never reach the container)
2. Global env file (`~/.config/opencode/.env` for opencode, `~/.qwen/.env` for qwen,
`~/.dsh/.env` for dsh-freehand; auto-loaded)
3. Base `.opencode/.env` file
4. Override file (`--env-file`)
5. Command-line variables (`-e KEY=VALUE`)

The framework supports variable interpolation in `.env` files: `$VAR`, `${VAR}`, and `${VAR:-default}` syntax.

### Launch the Container

```sh
ocframework launch
```

This validates the runtime context, builds the devcontainer image (if needed), and runs OpenCode using docker compose.

To override the Docker context:

```sh
ocframework launch --docker-context my-context
```

By default, `DOCKER_CONTEXT=rootless` is used.

To reconfigure the sandbox (e.g., change devcontainer features or port mappings):

```sh
ocframework reconfigure
```

When run interactively (stdin is a TTY), `reconfigure` offers to **add or remove devcontainer features** before rebuilding. The current feature set and editor preference are shown, pre-filled as the defaults, so you can toggle docker/python/nodejs/java/ssh and the editor (vi/nano) on or off. Only the feature-dependent parts of `.opencode/devcontainer.json` and `.opencode/docker-compose.yaml` are updated; any manual customizations elsewhere are preserved.

On every run — interactive or not — `reconfigure` also re-renders the Dockerfile-generating `initializeCommand` in `devcontainer.json` from the current framework code (migrating legacy feature keys such as `docker-in-docker:2`, and the retired podman engine package set, to the Docker engine along the way), so image-level fixes propagate to the rebuilt image without a re-init.

After the prompts it rebuilds the image only when necessary — when `devcontainer.json` changed during the reconcile or the cached image is gone. Runtime-only changes (port mappings, `.env`, compose) keep the existing image. It updates the cached image ID on rebuild and removes the tool's existing container (it never starts containers) — the next `ocframework launch` picks up the new configuration. Upstream drift (a newer base image or agent `latest` release) is not detected: `launch --force` forces a fresh build.

In a non-interactive context (e.g. CI, piped stdin) the prompts are skipped and the detected configuration is kept, but the reconciliation still runs (Dockerfile content, compose, `.env`) before the rebuild.

`launch` self-heals: when the cached image is missing (e.g. pruned by a Docker cleanup), it rebuilds automatically on the next launch. `launch --force` removes any existing container and the cached image ID for a fully fresh session.

### Docker Support (Docker engine, two modes)

If you selected the `docker` optional feature during `ocframework init`, the container runs a **real Docker daemon** (docker.io from the distro repos) — never `privileged: true`. The daemon starts automatically with the sandbox (before the agent, fail-soft) and everything works through the plain `docker` CLI: `docker run/build/compose`, docker-py, testcontainers.

The framework picks the mode automatically from your Docker daemon at `init`/`reconfigure` time and prints it, e.g.:

```
Docker daemon: rootless → caps mode (SYS_ADMIN, NET_ADMIN, SYS_PTRACE; docker engine inside the userns), REMOTE_USER=root
Docker daemon: rootful → standard mode (no caps, rootless docker as vscode), REMOTE_USER=vscode
```

- **Rootless daemon → caps mode.** The agent runs as `root` inside the sandbox (which is how container root maps to your host user — files you create are owned by you). The sandbox itself already sits in your rootless daemon's user namespace with a full uid map, so the inner `dockerd` running as that root is confined by the same namespace — never host root — with exactly three extra capabilities: `SYS_ADMIN` (mounts and the cgroup setup), `NET_ADMIN` (bridge networking and published ports) and `SYS_PTRACE` (lets the daemon pin the network namespaces of **non-root-user** containers — database images like postgres/redis/mysql run as a non-root uid) — far narrower than `privileged` (no host devices, no module loading).
- **Rootful daemon → standard mode.** The agent runs as the unprivileged `vscode` account and the engine is **Rootless Docker** (`dockerd-rootless.sh`: rootlesskit + pasta/slirp4netns) — no capabilities at all. (Assumes your host user id is 1000, which maps to `vscode`; on hosts with a different uid prefer a rootless daemon, where container root maps to any host uid.)

Both modes are "rootless from the host's perspective": the daemon never has host root. A daemon-mode flip needs no image rebuild — `ocframework reconfigure` rewrites compose and `REMOTE_USER`, and the image is mode-independent.

If `launch` detects a mismatch — e.g. you switched your Docker daemon between rootless and rootful after generating the harness — it fails with a clear error and two remedies: point launch at a matching daemon (`docker context use <context>` or `ocframework launch --docker-context <context>`) or regenerate the harness with `ocframework reconfigure`. Migrating an older podman-era harness with `reconfigure` swaps the engine packages and best-effort removes the stale podman storage volume.

Inner containers get **real cgroup resource limits** in caps mode (`--memory`, `--cpus`, `--pids-limit` all work): the framework relocates the sandbox's own processes off the cgroup root and enables the controllers before the daemon starts. One kernel limitation remains: privileged *inner* containers cannot start (a fresh sysfs mount is impossible inside a user namespace). testcontainers-java's Ryuk reaper defaults to privileged (an upstream SELinux workaround), so the sandbox pins `TESTCONTAINERS_RYUK_CONTAINER_PRIVILEGED=false` in the compose environment automatically — no configuration needed on your side.

testcontainers notes (validated against the sandbox daemon):

- **testcontainers-python** works out of the box (4.x tested).
- **testcontainers-java** needs **2.0.x or newer**: Docker 29 dropped API versions below 1.44, and the docker-java client bundled with testcontainers 1.x speaks 1.32, which the daemon rejects on first contact. The socket is reachable at the canonical `/var/run/docker.sock` path, so no `DOCKER_HOST` fiddling is needed.

Verify it works:

```sh
docker info --format '{{.ServerVersion}} {{.CgroupDriver}} {{.Driver}}'
# 29.1.3 cgroupfs overlay2 — run from inside the sandbox
```

A named volume `docker-<repo>-<tool>` is mounted at the daemon data root (`/var/lib/docker` in caps mode, `/home/vscode/.local/share/docker` in standard mode) to persist images across container restarts. The daemon binds its socket at `/tmp/ocf-docker.sock` with `/var/run/docker.sock` symlinked to it, so default-path Docker clients (docker-py, testcontainers, Ryuk) work with zero configuration.

### Host Identity (git config, SSH keys)

Your host `~/.gitconfig` is mirrored read-only into the container at `/home/$REMOTE_USER/.gitconfig` — always on, refreshed by `reconfigure`. This propagates your commit identity (`user.name`/`user.email`), aliases, `insteadOf` URL rewrites and `safe.directory` entries. Host-only settings that cannot work inside the sandbox (GPG signing without keys, credential helpers referencing host binaries, absolute `[include]` paths) fail loudly rather than being sanitized.

The `ssh` feature (selectable at `init`, toggleable at `reconfigure`) mounts an **explicit allowlist of files** from your host `~/.ssh` directory read-only into the sandbox — one bind mount per file, never the whole directory. The wizard lists the mountable files it found (configuration, `known_hosts`, `*.pub` keys); private key material, sockets and non-regular files are never offered and can only be mounted by typing their path explicitly. Entries are re-validated at every launch, so removed files fail loudly instead of being silently created as directories by Docker. Mount caveats: `known_hosts` cannot grow from inside the sandbox, `ControlMaster` sockets cannot be created, and absolute `Include` directives in `~/.ssh/config` break (relative ones work).

On top of that, the sandbox always gets your host **ssh-agent socket** — no feature, no configuration. `docker-compose.yaml` mounts the framework-owned socket directory (`~/.ocframework/ssh-agent`, recorded as `OCF_SSH_AGENT_DIR` in `.env`) read-only into the container and pins `SSH_AUTH_SOCK` to the stable socket inside it; `launch` adds nothing to the container for it. Start an agent at that path — at any time, even while the sandbox is already running — and it becomes available inside immediately, no restart needed:

```sh
export SSH_AUTH_SOCK=~/.ocframework/ssh-agent/ssh-auth.sock
ssh-add -l >/dev/null 2>&1; [ $? -eq 2 ] && eval "$(rm -f "$SSH_AUTH_SOCK"; ssh-agent -a "$SSH_AUTH_SOCK")"
ssh-add
```

The script is **idempotent**: `ssh-add -l` exits 0/1 when an agent is listening (even an empty one) and 2 when it cannot connect, so a live agent is reused, a stale socket file is replaced, and a fresh agent is started only when nothing is listening (a bare `ssh-agent -a` would otherwise fail with `Address already in use` on the second run). Line 3 (`ssh-add`) is the only interactive step — it prompts for the passphrase once per agent; put just lines 1–2 in your shell profile so every new shell reuses the agent without prompting. (The exact script with your resolved path, plus a stop command, is printed by `init`, `reconfigure` and `launch`.) Passphrase-protected keys work as long as they are loaded into that agent; a missing agent is harmless — ssh simply has no identities until you start one. Agent caveats: the host session's own `SSH_AUTH_SOCK` is not forwarded (no relay) — keys must live in an agent bound to the stable path; agents with their own fixed sockets (gnome-keyring, 1Password) need `ssh-agent -a` + `ssh-add`, or a `socat` relay into the stable path; to relocate the directory (e.g. exotic daemons or macOS), edit `OCF_SSH_AGENT_DIR` in `.env`.

**Stopping the agent:**

```sh
# stop only the stable-path agent
SSH_AUTH_SOCK=~/.ocframework/ssh-agent/ssh-auth.sock ssh-agent -k
# stop every ssh-agent of yours — also your desktop session's
# (gnome-keyring, systemd user agent, IDE agent forwarding)
pkill -u "$USER" ssh-agent
# verify: "Error connecting to agent" means it is stopped
ssh-add -l
```

A stale socket file (agent killed without `-k`) is cleaned automatically by the next `ocframework launch`.

### Credentials (opencode)

The sandbox never stores credentials. OpenCode 2 reads provider API keys straight from the environment at call time, so they travel through the framework's env layers: your host `~/.config/opencode/.env` (merged first at launch), the project's `.opencode/.env`, or `launch -e`. Nothing is written to disk inside the sandbox.

The read-only `~/.local/share/opencode/auth.json` in the container is the framework's **empty stub**. OpenCode 2 would copy a real `auth.json` once into its sandbox credential store (which then also outranks env-provided keys), so the framework deliberately never mirrors your host file. As a consequence, connecting a provider from inside the sandbox fails by design (an `integration.connect` deny in the framework config): authenticate on the host and pass keys via the env layer. OAuth/subscription logins are therefore not available inside the sandbox; API-key providers are.

### OpenCode 2 Migration

The framework targets OpenCode 2. The agent is installed by the `ghcr.io/dzharikhin/devcontainer-features/opencode` feature, whose `latest` resolves to the newest v2 release via the official update endpoint — GitHub's own `latest` release still marks the v1 line, so pinning `OCF_AGENT_VERSION` to a `1.x` value in `.env` is rejected with a warning at `reconfigure`.

Existing v1-era harnesses migrate in place:

```sh
ocframework reconfigure --tool opencode
```

This swaps the old devcontainer feature key (jsburckhardt), rebuilds the image, pins `OCF_GLOBAL_AUTH_PATH` to the empty stub (before OpenCode 2's first start, so the credential import is a no-op) and removes the dead `OPENCODE_TUI_CONFIG` line. The v1-era per-agent step limits (`*_MAX_BEFORE_RESPONSE_STEPS`) are gone — v2 runs agents without a step limit. Terminal UI settings moved to `OPENCODE_CLI_CONFIG_CONTENT` in `.env` (see the commented example there), and a bare `ocframework launch` runs the TUI with `--standalone` — a private server that dies with the container, instead of attaching to a shared background service.
### Debug Configuration

```sh
ocframework launch -- debug config
```

### Shell Access

```sh
docker exec -it <container_name> /bin/bash
```

Find container name with: `docker ps | grep ocf-`

### List Available Models

With model autodiscovery enabled (via the `opencode-models-discovery` plugin),
list every available model — including autodiscovered ones — with:

```sh
opencode models
```

Optionally filter by provider or show metadata:

```sh
opencode models <provider>
opencode models <provider> --verbose
```

### Version Information

```sh
ocframework --version
ocframework
```

Both print version info, framework repo path, and the global config/auth
status for every supported tool: opencode config dir + `auth.json` (host-side
detection only — the sandbox always uses the framework stub), qwen
`~/.qwen/settings.json`, dsh-freehand `~/.dsh/cordis.patch.yml` +
`~/.dsh/.credentials.yaml`
(found/path, or expected path when missing).

### Remove the Container

There is no `devcontainer down` command. To stop and remove the container
(named `ocf_<repo>_<tool>`, e.g. `ocf_myrepo_qwen`):

```sh
docker rm -f ocf_$(basename "$(pwd)")_<tool>
```

### Run a Headless Server (Serve)

You can run the OpenCode server inside the container so that external clients
(the TUI, the SDK, IDE plugins, or the web UI) can connect to it. This
combines the `serve` subcommand with port mappings.

1. **Configure a port mapping.** During `ocframework init`, or interactively via
   `ocframework reconfigure`, add a mapping such as `4096:4096`. Existing
   mappings can be checked in `.opencode/docker-compose.yaml`.

2. **Launch the server**, passing `serve` (and any of its flags) through `launch`:

   ```sh
   ocframework launch -- serve --hostname 0.0.0.0 --port 4096
   ```

   The framework automatically adds `--service-ports` to `docker compose run`
   when ports are configured, exposing them to the host. When `--server` is
   used, each configured port is published individually (equivalent to
   `--service-ports`) alongside the server port, because `--service-ports` and
   `--publish` are mutually exclusive in `docker compose run`.

3. **Connect a client** to the mapped port, e.g.:

   ```sh
   opencode --server http://localhost:4096
   ```

Set `OPENCODE_SERVER_PASSWORD` in `.opencode/.env` to enable HTTP basic auth
on the server (on OpenCode 2 the username is fixed to `opencode`).

The `--server` shorthand wraps the per-tool serve command and publishes the
tool's container port (opencode 4096, qwen Web Shell 4170, dsh-freehand Web UI 3080).
For qwen the framework auto-generates a `QWEN_SERVER_TOKEN` when none is set.
For dsh-freehand there is no TUI and no framework-managed token: it prints
a one-time `?token=…` URL at startup that you copy into the browser, and
plain `ocframework launch --tool dsh-freehand` (without `--server`) exits
with a usage error by design. See the generated `<config-dir>/README.md`
for the exact commands.

### Connect an Editor (ACP)

`ocframework launch --acp <postfix>` runs the sandboxed agent in ACP (Agent
Client Protocol) mode: the editor speaks JSON-RPC to the agent over stdio, while the
container, mounts, env layers and ports stay exactly as in a normal launch.
All supported tools speak ACP. dsh-freehand's ACP mode runs the acp-sandbox
session router (one child dsh per editor session, each with its own
`DSH_HOME` under `.dsh/state/`).

```sh
ocframework launch --tool opencode --acp zed
```

The postfix is required and becomes part of the container name
(`ocf_<repo>_<tool>_<postfix>`), so concurrent ACP sessions on one repository
never collide on names or managed volumes. Configured port mappings are
published exactly as in a plain launch — but their host ports are fixed, so a
second concurrent session of the same tool would collide on them; launch fails
fast with a clear error when a configured host port is already in use (stop the
other session, or `ocframework reconfigure` a different host port). Managed
volumes (including the Docker-in-Docker data volume)
get the same postfix, so every session owns its state — a reused postfix
replaces the session and keeps its warm caches, a new postfix starts fully
isolated. An existing container with the same name is removed first.
Launch chatter (image reuse, port
notes, warnings) is redirected to stderr so stdout carries only the protocol
stream. In Zed, register the launch command as a custom agent:

```json
{
  "agent": {
    "custom": {
      "command": "ocframework",
      "args": ["launch", "--tool", "opencode", "--acp", "zed"],
      "type": "custom"
    }
  }
}
```

## Architecture

### DevContainer + Docker Compose

The framework uses a hybrid approach:

1. **DevContainer** builds the container image with features, tooling, and base configuration
2. **Docker Compose** runs the container with runtime configuration (environment, mounts, commands)

**Why not pure DevContainer?**

The DevContainer CLI (`devcontainer up`) lacks the ability to propagate arbitrary environment variables from the host to the container at runtime. It only supports a fixed set of predefined variables and doesn't allow dynamic injection of environment configuration.

By using devcontainer for image building and docker compose for runtime, we get:

- Rich devcontainer features for image construction (features, lifecycle scripts)
- Flexible environment injection via `docker compose run --env`
- Full control over mounts and runtime configuration

## Development Setup

### Install Poetry

### Install Dependencies

```sh
git clone <repository-url>
cd opencode-framework
poetry install
```

### Run CLI

```sh
poetry run ocframework --version
```
