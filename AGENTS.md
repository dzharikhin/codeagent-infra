# Agent Instructions

Technical details and code conventions for the OpenCode Framework.

## Setup & Commands

```sh
poetry install                          # Create .venv and install dependencies
source .venv/bin/activate               # Activate virtual environment
poetry run ocframework                  # Run CLI

poetry run ruff check .                 # Lint
poetry run ruff format .                # Format code
poetry run mypy opencode_framework/     # Type checking
poetry run pytest                       # Run all tests
poetry run pytest --cov=opencode_framework     # Run with coverage
poetry run pytest tests/test_preflight.py -v   # Run single test file
poetry run pytest tests/ -k "git" -v           # Run tests matching pattern
poetry build                            # Build package
```

All four gates must pass before a task is complete: `ruff check .`,
`ruff format .`, `mypy opencode_framework/`, `pytest`. Import order is
enforced by ruff's isort rule (I) — `ruff check --fix` auto-fixes; the
88-char limit makes `ruff format` produce moderate wrapping diffs.

## Project Structure

```
opencode_framework/
├── __init__.py          # Package init, version
├── __main__.py          # Entry point for python -m
├── agent/               # PART 2: agent tool integration
│   ├── registry.py      # ToolSpec registry (opencode | qwen | dsh-freehand)
│   ├── discovery.py     # Config directory discovery + OCF_AGENT_TOOL cross-check
│   ├── layers.py        # .env tool sections, global-layer stub fallbacks
│   ├── template.py      # Source-agnostic project-template sync: materialize/drift/three-way merge
│   └── tool_source.py   # External tool-repo source resolution (override/managed clone/autoclone) + fetch
├── sandbox/             # PART 1: tool-agnostic sandbox
│   ├── devcontainer.py  # devcontainer.json + Dockerfile image build
│   ├── compose.py       # docker-compose generation + reconciliation
│   ├── runtime.py       # Launch environment handling
│   ├── net.py           # Port management
│   ├── features.py      # Feature set reconciliation on rebuild
│   └── watchdog.py      # Terminates hung docker client when container stops externally
├── cli/
│   ├── __init__.py
│   └── app.py           # Typer CLI commands (init, launch, reconfigure)
├── exceptions/          # Custom exception hierarchy (FrameworkError family)
├── generators/          # Shared generators/assemblers for the active tool's config dir (ctx, templates, env, docs)
├── config.py            # Global settings, framework validation
├── preflight.py         # Preflight checks (git queries come from git_ops)
├── git_ops.py           # Git repository queries + worktree management (single git implementation)
├── wizard.py            # Interactive setup wizard
└── templates/           # Plain-text templates rendered via {{PLACEHOLDER}} replacement
```

## Code Style

- **Imports**: order enforced by ruff isort (I); `ruff check --fix` auto-fixes.
- **Type annotations**: use `typing` (`List`, `Optional`, `Dict`, `Tuple`);
  always annotate parameters and returns; `Path` for file paths, never
  strings; validation results return `Tuple[bool, List[str]]`.
- **Dataclasses** for structured data; `field(default_factory=...)` for
  mutable defaults.
- **Naming**: functions/variables `snake_case`; classes `PascalCase`;
  constants `UPPER_SNAKE_CASE`; private prefix `_`; test classes
  `Test<Feature>`, methods `test_<behavior>`.
- **Docstrings**: Google style for modules, classes, public functions.
- **Errors**: raise custom exceptions from `opencode_framework.exceptions`
  (every framework exception carries `message`, `remediation`, `context`):

```python
raise ValidationError(
    message="Invalid configuration",
    remediation="Run 'ocframework init' to regenerate config",
    context={"path": str(config_path)},
)
```

  Hierarchy: `FrameworkError` (base) → `ValidationError`,
  `PortAllocationError`; `sandbox/runtime.py` defines a separate `EnvError`.
- **CLI**: Typer commands; failures print via `typer.secho(..., fg=..., err=True)`
  plus a YELLOW remediation line, then `raise typer.Exit(1)`.
- **Subprocess**: `subprocess.run(..., capture_output=True, text=True, timeout=...)`;
  timeouts return a synthetic non-zero `CompletedProcess`, never raise.
- **Generators**: extend `FileGenerator`, implement
  `generate(self, ctx: GenerationContext)`; access `ctx.repo_root`,
  `ctx.config_dir`, `ctx.agent_tool`, `ctx.branch_name`, etc.
- **Tests**: classes per feature; descriptive names
  (`test_fails_outside_git_repo`); `tmp_path` for filesystem operations;
  `monkeypatch` for env vars; `pytest.skip()` when prerequisites are missing.

## Architecture Essentials

### CLI Contract

All commands require a valid framework repository (installed via
`pipx install -e <path>`).

- `ocframework init [--tool opencode|qwen|dsh-freehand] [--force]` —
  initialize a harness in a Git repo. Fails unless: framework installed
  editable from a valid clone, cwd is the Git repo root, repo not bare,
  no staged changes. External tools (dsh-freehand) resolve their
  source first: `OCF_<TOOL>_SOURCE` override → `$OCF_TOOLS_DIR/<tool>`
  managed clone → auto-clone from the spec's git spec (see
  Project Template Layering); an unresolvable source is a hard error.
- `ocframework launch [--tool <t>] [--acp <postfix>] [--allow-dirty]
  [--docker-context <c>]` — launch the container with the configured agent.
  `--acp` is stdio JSON-RPC mode for editors (postfix appended to the
  container name; existing container of that name removed first); wizard
  `ports:` are published via `--service-ports` after a pre-flight host-port
  probe (taken port → hard error with remediation). Rebuilds
  the image when the cached reference is missing; `--force` also deletes
  the cache, container and `devcontainer-lock.json` — the lock pins the
  resolved feature digests (while it exists, the devcontainer CLI ignores
  the version tags), so removing it is what makes the rebuild actually
  re-resolve features; the rebuild rewrites the lock, and the fresh pins
  are reviewed via the actualize commit (a corrupt lock heals the same
  way). A dirty config worktree (`runtime_data/`
  excluded, fail-open on git errors) is a hard error unless `--allow-dirty`
  (the error adds an explanatory note when the dirt is the lock file,
  which the CLI itself writes during builds).
  A bare interactive opencode launch appends `--standalone` (v2: a private
  server that dies with the client; `ToolSpec.tui_args`, skipped when the
  user passes args after `--`). dsh-freehand's ACP mode runs the root
  router: `dsh acp --patch .dsh/root.patch.yml` — the project-layer
  root.patch.yml disables the stock bridge row and mounts the acp-sandbox
  router from the materialized tool content (one child dsh per editor
  session, each with its own `DSH_HOME` under `.dsh/state/` on the
  project mount, so concurrent roots never collide on session profiles).
- `ocframework reconfigure [--tool <t>] [--same]` — reconcile features/env
  (host mirror paths, `GRADLE_OPTS`, the v2 auth-stub pin, the `models`
  feature's model-stack values), sync the project template into the
  config worktree (three-way merge against the locked template commit;
  user wins conflicts; the lock advances only on a complete merge),
  re-render the
  Dockerfile-generating `initializeCommand` from current framework code
  (migrating legacy keys such as `docker-in-docker:2`, swapping legacy
  agent install feature keys and stripping legacy agent env/mount lines
  like the pre-v2 `OPENCODE_TUI_CONFIG` or the pre-template qwen
  framework-settings mount), rebuild the image only when necessary
  (devcontainer.json changed during the reconcile, or the cached image is
  missing; runtime-only changes — ports, `.env`, compose — keep the image,
  decision in `_image_rebuild_reason`), update the cache on rebuild,
  best-effort remove the existing container; never starts containers.
  External tools fetch their framework-managed source clone first
  (`git pull --ff-only`; an override source is read-only, never
  fetched). Prompts are interactive-TTY only; `--same` forces
  non-interactive.
  Upstream drift (newer base image, agent `latest` release) is not
  detected — `launch --force` forces a fresh build (features re-resolve
  via the lock removal; the base image tag stays Docker-cache-governed).
- `ocframework diff [--tool <t>]` — preview drift read-only in two
  sections: the project-template merge (per-file outcomes, against the
  template's source repo — framework repo for profiles, tool-repo clone
  for flavors; resolved locally, never cloned) and the sandbox harness
  drift (a shadow run of the non-interactive reconcile over
  docker-compose.yaml/devcontainer.json/.env in a temp copy — reports
  which files reconfigure would change; user edits survive
  reconciliation, so they never light up). Nothing is written: worktree
  files, the lock and the harness files stay untouched. `launch` warns
  (YELLOW) when the source's template for the tool differs from the
  locked template commit — a commit-level `git diff <lock> <head> --
  <template paths>`, so source commits outside the template paths stay
  silent; the missing-lock hard error comes earlier, from the
  mandatory-layer validation. An external tool whose source is not
  resolvable locally draws a YELLOW note (launch never clones).
- `ocframework --version` — version and configuration status.

Multiple harnesses coexist — one per tool (`.opencode/`, `.qwen/`, `.dsh/`),
each with its own `.env`, container, volumes, image tag. Launch target
precedence: `--tool` > an `OCF_AGENT_TOOL` override from `-e`/`--env-file` >
the machine-default tool from the framework env file
(`$XDG_CONFIG_HOME/ocframework/.env`, selected only when a valid harness
for it exists; an unsupported name warns and is ignored) > auto-detect
(exactly one valid config) > interactive prompt; multiple valid configs
without a TTY or `--tool` is a hard error.
Args after `--` pass through to the agent binary; generated documentation
commands always include `--tool <name>`.

`launch` adds as little as possible to the standard `docker compose run`:
static configuration lives in the tracked harness files (compose,
`.env`, devcontainer.json). Launch injects only what is inherently
per-session — `OCF_IMAGE_ID`, `PWD`, `OCF_SESSION_SUFFIX`, port
publication (`--service-ports`/`--publish`), the `--env` pass-through,
`--name`, ACP's `-T`. No per-run `--volume`; session-scoped concerns
go through env interpolation of managed compose lines.

### Build vs Runtime

1. **DevContainer (build)** — `devcontainer.json` defines the image via
   features (Python, Node.js, Java, Docker, …); build output is a cached
   Docker image.
2. **Docker Compose (runtime)** — `docker-compose.yaml`: env injection, bind
   mounts, named volumes, user/command.

The split enables host env propagation (DevContainer CLI lacks it), fast
starts without rebuilds, persistent dependency caches via named volumes.

### Three-Part Architecture

1. **Sandbox** (`opencode_framework/sandbox/`) — tool-agnostic isolation.
   Never imports tool knowledge; renders agent slots only
   (`{{AGENT_FEATURE}}`, `{{AGENT_INSTALL}}`, `{{AGENT_ENV}}`,
   `{{AGENT_MOUNTS}}`, `{{SERVICE_NAME}}`/`{{ENTRYPOINT}}`, build args).
2. **Agent integration** (`opencode_framework/agent/`) — `registry.py`
   holds one ToolSpec per tool (opencode, qwen, dsh-freehand); `layers.py`
   wires the config layers global < project (+ env, CLI args);
   `template.py` is the source-agnostic project-template sync engine
   (three-way merge, user wins conflicts); `tool_source.py` resolves and
   updates external tool-repo clones.
3. **Nuts-and-bolts** (repo content
   `framework-nuts-and-bolts/{common,opencode,qwen}/`) — snippet
   library; `common/` + the active profile's folder are mounted
   read-only into the config dir (external flavors mount nothing —
   their content is self-contained).

See [vision.md](vision.md).

### Project Template Layering

There is no framework config layer at runtime. The project layer is
mandatory (launch refuses a harness without `.ocf-template.lock`) and
comes in two models, selected per tool by `ToolSpec.content_source`:

- **Profiles** (opencode, qwen) — vanilla tool + sandbox contract:
  `content_source=None`, the framework repo's
  `framework-config/<tool>/project-template/` is the source. Template
  content moves with framework releases.
- **Flavors** (dsh-freehand) — standalone products in their own tool
  repositories: `content_source=ExternalContent(git_spec, paths,
  gitignore_extra)`. The project layer is materialized from a local
  clone of the tool repo by the declared path list (the repo's README
  and runtime state stay out); integrating a new external tool is
  development (a new ToolSpec with hardcoded knowledge), not
  configuration. The tool repo is usable standalone outside ocframework.

Source resolution (`agent/tool_source.py`; the env mapping merges the
framework env file — `$XDG_CONFIG_HOME/ocframework/.env` — under the
process environment, so both places define the same keys and the
process env wins; the container never sees the source, the content
lives in the worktree):
`OCF_<TOOL>_SOURCE` (e.g. `OCF_DSH_FREEHAND_SOURCE`) — a per-tool
override pointing at an existing repository, read-only for the framework
(the dev case: the developer's working clone; never fetched, never
reset) → `$OCF_TOOLS_DIR/<tool>` (default `~/.ocframework/tools/<tool>`)
— the framework-managed clone, auto-cloned from the spec's git spec at
`init`/`reconfigure` and fast-forwarded (`git pull --ff-only`) on
`reconfigure`; a diverged managed clone is a YELLOW note with manual
remediation, never a reset. A source must be a git repository (the
engine reconstructs merge bases via `git show`); a remote that differs
from the spec's git spec is a YELLOW note only (a fork is a legitimate
intent).

`framework-config/<tool>/` still holds the global-layer stubs (auth,
dsh-freehand's cordis/credentials stubs and the web bind-all overlay).

Layers: **global** (host, read-only mounts) < **project** (the config
worktree) < dsh-freehand's native **session** layer (each ACP session
is a child dsh with its own `DSH_HOME` under the gitignored
`<config>/state/` on the project mount — profiles, sessions, logs and
the router's control socket). The lock file `.ocf-template.lock` stores
one `source_commit` SHA — the commit of whatever repository the content
was materialized from (framework repo for profiles, tool repo for
flavors; locks written by older framework versions carrying
`framework_commit` are dual-read, degrading honestly when the SHA does
not exist in the actual source). Base content is reconstructed via
`git show` from the source repo; a lost SHA degrades to additive-only
merging. Conflicts resolve to the user's version and are reported —
the framework never commits (it prints a suggested commit command after
a sync). `ocframework diff` previews the merge read-only and adds a
sandbox-harness drift section (shadow-reconcile, SHA-free — the
rendered files compose/devcontainer/.env converge by state, not by
version); `launch` warns (YELLOW) when the template content differs
between the locked and current source commits.

Old experimental dsh harnesses (the in-tree flavor from the arch-change)
migrate by regeneration: `OCF_AGENT_TOOL=dsh` no longer matches a
supported tool → the standard invalid-config error with `init --force
--tool dsh-freehand`; their framework-repo lock SHAs do not exist in
the tool repo, so a first sync degrades to additive (accepted for
experimental harnesses).

### Environment Variable Taxonomy

Rule: variables shared across parts/tools may be unprefixed; part- or
tool-specific ones must be prefixed.

| Family | Variables |
|---|---|
| shared (no prefix) | `REMOTE_USER`, `XDG_*` |
| sandbox | `OCF_IMAGE_ID`, `OCF_LOCAL_FRAMEWORK_PATH`, `OCF_LOCAL_PROJECTS_DIR`, `OCF_LOCAL_REPO_ROOT`, `OCF_REMOTE_FRAMEWORK_CONFIG_PATH`, `OCF_SESSION_SUFFIX`, `OCF_NPMRC_PATH`, `OCF_M2_SETTINGS_PATH`, `OCF_GITCONFIG_PATH`, `OCF_SSH_DIR_PATH`, `OCF_SSH_AGENT_DIR` |
| framework env file (`$XDG_CONFIG_HOME/ocframework/.env`, machine-wide, lowest env layer) | `OCF_AGENT_TOOL` (machine-default tool — init prompt default and the launch target between several harnesses; an unsupported name warns and is ignored), any shared values (e.g. `OCF_LOCAL_PROJECTS_DIR`) |
| tool sources (host process env or the framework env file — the process env wins; never in harness `.env`/compose, the container never sees a source) | `OCF_TOOLS_DIR` (base dir of framework-managed tool-repo clones, default `~/.ocframework/tools`), `OCF_<TOOL>_SOURCE` (per-tool read-only override, e.g. `OCF_DSH_FREEHAND_SOURCE`) |
| agent tool | `OCF_AGENT_TOOL`, `OCF_AGENT_VERSION` |
| agent layers | `OCF_GLOBAL_CONFIG_PATH` (dir for opencode, file for qwen/dsh-freehand), `OCF_GLOBAL_AUTH_PATH` (opencode, dsh-freehand) |
| agent defaults via env | `OCF_MAIN_MODEL`, `OCF_BUILD_MODEL`, `OCF_SMALL_MODEL` (opt-in `models` feature, default off; keys always present in `.env` — empty value = off, never deleted, because qwen's framework settings reference the vars; custom values survive toggles, missing keys healed by `reconfigure`) |
| tool-native (agent's own contract, never OCF-prefixed) | `OPENCODE_*`, `QWEN_*`, `DSH_*`, `DEEPSEEK_API_KEY`, `DEEPSEEK_SEARCH_BASE_URL` |
| feature defaults (feature's own client contract, framework-managed) | `GRADLE_OPTS` (pinned to `-Dorg.gradle.daemon=false` in `.env` when the gradle feature is selected), `DOCKER_HOST` (pinned to `unix:///var/run/docker.sock` as a managed compose `environment:` entry when the docker feature is selected — never in `.env`, where it would leak into the build phase) |

- `REMOTE_USER` is derived, not configured: rootless outer daemon → `root`,
  rootful → `vscode` (docker-feature caps-mode contract). The mode is fully
  encoded in `REMOTE_USER` + the compose security block, which `launch`
  validates against the live daemon — no second knob exists.
- `OCF_LOCAL_REPO_ROOT` is the project's absolute host path; the project
  mounts read-write at that identical path inside the container
  (`working_dir` matches). A directly set value wins over the
  `OCF_LOCAL_PROJECTS_DIR / <repo-name>` derivation; a resolved value that
  is not the actual repo root is a hard launch error. Compose references
  use `${OCF_LOCAL_REPO_ROOT:-${PWD}}`.
- Host mirror paths (`OCF_NPMRC_PATH`, `OCF_M2_SETTINGS_PATH`,
  `OCF_GITCONFIG_PATH`, `OCF_SSH_DIR_PATH`) resolve at generation time
  (`init`) and are surgically refreshed by `reconfigure`
  (`features.reconcile_env_for_features` never regenerates `.env`); compose
  uses `${VAR:-/dev/null}` fallbacks (ssh excepted). The fixed
  ssh-agent socket directory `OCF_SSH_AGENT_DIR`
  (`~/.ocframework/ssh-agent` default) is written at `init` and only
  INSERTED when missing — user-edited values survive every
  `reconfigure` (a framework decision, not host state).
- Renamed keys are not migrated: a `.env` contradicting its config
  directory (e.g. mismatched `OCF_AGENT_TOOL`) is a hard launch error —
  regenerate via `ocframework init --force --tool <tool>`.

### Git Worktree Model

- The config worktree lives in the per-tool native dir (`.opencode/`,
  `.qwen/`, `.dsh/`) — a nested linked Git worktree on a separate branch.
- Branch: `codeagent-{username}-{tool}` (per-tool mark because git refuses
  one branch in two worktrees); reuse if it exists, else create an orphan.
- The framework never auto-commits; `launch` refuses a dirty config
  worktree (registered per `git worktree list`; fail-open on git errors) —
  commit/stash/discard, or pass `--allow-dirty`. `devcontainer-lock.json`
  is no exemption: the CLI writes it during builds, but its digests are
  supply-chain input, so unreviewed changes block launch (the error
  explains the file; `launch --force` is the sanctioned refresh).

### Per-Tool Naming

- Containers: `ocf_<repo>_<tool>`; ACP launches append `_<postfix>` and
  replace an existing container of that name.
- Managed named volumes: `{kind}-{repo}-{tool}` via `managed_volume_name()`
  in `agent/registry.py`; keys append `${OCF_SESSION_SUFFIX:-}` — ACP
  launches set `OCF_SESSION_SUFFIX=_<postfix>` so every session owns its
  volumes; plain/server launches keep the bare shared names.
- Images: `ocf-<repo>-<tool>:latest` via `devcontainer build --image-name`,
  persisted in `<config_dir>/runtime_data/.image_id`, surfaced as
  `OCF_IMAGE_ID`.

### Security Model

Read-only mounts:
- Framework repository, `framework-config/`,
  `framework-nuts-and-bolts/{common,<tool>}/`.
- Global layer: opencode — global config dir (`~/.config/opencode`); the
  `auth.json` mount is always the framework's empty stub, never the host
  file (v2 imports a real one once into its sandbox credential store,
  which would both persist credentials and outrank env-provided keys;
  credentials are env-only and `integration.connect` is denied in the
  framework config, so provider logins from inside the sandbox fail);
  qwen — `~/.qwen/settings.json` (injected as qwen's
  `QWEN_CODE_SYSTEM_DEFAULTS_PATH`); dsh-freehand —
  `~/.dsh/cordis.patch.yml` (system layer: provider route + default
  model) and `~/.dsh/.credentials.yaml`, bind-mounted read-only into
  the container root's `~/.dsh/` (host file if present, else framework
  stubs / `/dev/null`); the acp-sandbox router passes the system-layer
  patch to every child session explicitly, so it applies regardless of
  the child's own `DSH_HOME`.
- External framework plugins: the opencode `ocf-cost-guard` plugin lives
  in its own repo (github:dzharikhin/ocf-cost-guard-plugin) and is
  tag-pinned by the framework `config.json` (a git spec OpenCode 2
  installs into its package cache; bump the pin to upgrade).
- Host `~/.npmrc` (every tool), `~/.m2/settings.xml` (maven feature),
  `~/.gitconfig` (every tool), `~/.ssh` file allowlist (ssh feature;
  one read-only line per allowlisted file, never the whole directory —
  see Host Identity Mirrors), the fixed ssh-agent socket directory
  (`~/.ocframework/ssh-agent`, always on — see Host Identity Mirrors).

Read-write mounts:
- `<config_dir>/runtime_data/`.
- Project source repository (including `.qwen/` for qwen).

All tools authenticate via the env layer (opencode: provider env keys,
e.g. `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`/`OPENAI_BASE_URL`, `ZAI_TOKEN`;
qwen: `DASHSCOPE_API_KEY` or `OPENAI_API_KEY` + `OPENAI_BASE_URL`;
dsh-freehand: the system layer's `apiKeyEnv` references — the shipped
stub composes the zai route, so `ZAI_TOKEN`); dsh-freehand's
credentials store must be owner-only (mode 0600). `DSH_HOME` stays
pinned to `/home/${REMOTE_USER}/.dsh` in compose (the system-layer
binds land there and the router reads the home patch from it), but
there is no dsh-home named volume: session state lives in the
gitignored `<config>/state/` on the project mount (each ACP session
child owns its `DSH_HOME` there — profiles, sessions, logs and the
router's control socket). The root process writes its own profile
state under `$DSH_HOME`, i.e. inside the runtime_data bind at
`/home/${REMOTE_USER}`: `init` pre-creates `runtime_data/.dsh/`
(`ToolSpec.runtime_data_subdirs`) because Docker creates missing
bind-target parents as root — a directory the agent user (vscode in
standard mode) could never write into.

### Docker Feature (Docker engine, two modes)

The `docker` optional feature provides a real Docker daemon (docker.io)
inside the sandbox, mode-selected by the outer Docker daemon at
`init`/`reconfigure` (`detect_daemon_rootless` in `sandbox/runtime.py`
probes `docker info`, honoring `--docker-context`):

| Outer daemon | Mode | Agent (`REMOTE_USER`) | Inner engine | `cap_add` | Data-root volume target |
|---|---|---|---|---|---|
| rootless | caps mode | `root` | `dockerd` as the container root, confined by the outer rootlesskit userns | `SYS_ADMIN`, `NET_ADMIN`, `SYS_PTRACE` | `/var/lib/docker` |
| rootful | standard mode | `vscode` | Rootless Docker (`dockerd-rootless.sh`: rootlesskit + pasta/slirp4netns) | — | `/home/vscode/.local/share/docker` |

Both modes are "rootless from the host's perspective": in caps mode the
agent already sits in the outer rootlesskit user namespace with a full
multi-uid map (`uid_map: 0→developer, 1..65536→subuid range`), so dockerd
running as that root is confined by the same namespace — never host root —
without another rootlesskit layer (a nested rootlesskit needs setuid
`newuidmap` for multi-line uid_map, which is EPERM at userns depth 1;
probed). In standard mode the daemon builds its own userns via
`dockerd-rootless.sh`, the upstream-documented pattern for unprivileged
in-container Docker. No mode uses `privileged: true` (3 caps vs ~41, no
host device tree; the caps stay scoped by the rootlesskit userns — never
host root).

Invariant: the container agent uid must map to the host developer uid. On
rootless outer daemons only container root maps to the developer, so the
agent runs as root; on rootful outer daemons container `vscode` (uid 1000)
maps to the developer.

Contracts:

- Detection failure with the docker feature selected is a hard error at
  `init`/`reconfigure` (`docker context ls`, `--docker-context`
  remediation); without the feature it only warns. At `launch` it is
  fail-open (YELLOW warning) so transient daemon blips never block work.
- `launch` validates docker-feature harnesses (marker: the managed
  `docker-<repo>-<tool>` volume mount line) against the live daemon: both
  `REMOTE_USER` and the compose security block must match; a mismatch is a
  hard error — switch the daemon (`docker context use <context>` /
  `--docker-context`) or run `ocframework reconfigure`.
- Standard-mode compose adds
  `security_opt: [apparmor=unconfined, seccomp=unconfined]` and
  `devices: [/dev/fuse:/dev/fuse]`; caps-mode compose adds
  `cap_add: [SYS_ADMIN, NET_ADMIN, SYS_PTRACE]`. The reconciler strips
  both modes'
  managed lines — and the retired podman-era mount targets — always, so
  mode flips and engine migrations reconcile cleanly from any state.
- The Dockerfile block is ONE block for both modes: the baked
  `/usr/local/bin/ocf-dockerd-start` script branches on the agent uid at
  runtime, so the image is mode-independent and a daemon-mode flip never
  needs an image rebuild — compose and `REMOTE_USER` carry the whole mode
  delta (`_image_rebuild_reason` sees an unchanged devcontainer.json).
  The block bakes both data roots (the vscode one ownership-correct for
  fresh-volume copy-up), the
  `/var/run/docker.sock → /tmp/ocf-docker.sock` symlink and the starter
  script (`sh -n` is a build-time assertion). The script is a plain
  line tuple (`_DOCKER_STARTER_SCRIPT`) rendered by
  `_printf_script_stage` — hand-rolled printf-quoted literals proved
  brittle across ~60 wrapped lines.
- The starter script (both modes): clears a stale socket (hard stops
  can't unlink it), starts the daemon in the background with
  `--exec-opt native.cgroupdriver=cgroupfs` (no systemd in the sandbox;
  the storage driver stays auto-detected — overlay2 on the volume-backed
  data root), then runs a bounded (30 s) fail-soft readiness wait — the
  agent starts even when the daemon cannot; errors land in
  `/tmp/ocf-docker.log`.
- Caps mode cgroups (the one thing podman could not do — it had to run
  with `cgroups = "disabled"`): the sandbox's `/sys/fs/cgroup` mount is
  read-only and cannot be remounted rw (EACCES), but a tmpfs shadow
  followed by a fresh cgroup2 mount is permitted and writable. runc then
  enables controllers in the cgroup-namespace root's `subtree_control`,
  which the kernel's no-internal-process rule blocks while any process
  lives there (memory is a domain controller) — and once runc hit that
  wall it left `/docker` in threaded mode and every resource-flagged
  `docker run` failed. The script therefore relocates the sandbox's own
  processes into a child cgroup FIRST, then enables
  `+cpu +memory +pids` at the root: inner containers get real limits
  (verified: `--memory`/`--pids-limit`/`--cpus` land in
  `/sys/fs/cgroup/docker/<id>`). Order is critical — after a runc write
  poisons the state, the process moves themselves fail (EOPNOTSUPP). Every
  step is tolerant: without them plain runs still work, limits are just
  ignored. The script also remounts `/proc/sys` rw (rootful bridge
  networking writes `ip_forward` et al).
- Caps mode cgroups came with a third cap: `SYS_PTRACE`. libnetwork pins
  the network namespace of NON-ROOT-USER containers (uid-26 Postgres
  images, official redis/mysql/mongo, …) by bind-mounting
  `/proc/<helper-pid>/ns/net` into `<exec-root>/netns/`, and access to
  `/proc/<pid>/ns/*` is governed by a ptrace access check (proc(5)):
  allowed on uid match or with `CAP_SYS_PTRACE`. Without the cap every
  `--user <uid>` container fails with `bind-mount /proc/<pid>/ns/net ->
  …: permission denied` while root-user containers work (probed in a
  caps-mode sandbox; found on a real project's Postgres-via-testcontainers
  run). A native rootless dockerd never hits this — rootlesskit's fresh
  userns grants it the full cap set — so the gap was caps-mode-only, and
  the spike missed it because every image it ran was root-user. The cap
  stays scoped by the rootlesskit userns and the sandbox's own PID
  namespace (the outer daemon is not in `/proc`).
- Privileged inner containers cannot mount a fresh sysfs from inside a
  user namespace (kernel rule; probed with both runc and crun). This hits
  testcontainers-java, whose Ryuk reaper is privileged by default — an
  upstream SELinux workaround (Java default since mid-2023; Go and .NET
  share the variable, Python's Ryuk is unprivileged by default and Node
  uses a different variable name). The docker feature therefore pins
  `TESTCONTAINERS_RYUK_CONTAINER_PRIVILEGED=false` as a managed compose
  `environment:` entry (`TESTCONTAINERS_RYUK_ENV_LINE`, interpolated
  `${...:-false}`, riding directly after `DOCKER_HOST_ENV_LINE`).
  Environment variables are testcontainers' top-priority configuration
  source (env > `~/.testcontainers.properties` > classpath), so the pin
  wins regardless of any pre-existing user dotfile — no file mutation;
  the interpolated form keeps the `-e`/`.env` override convention.
- testcontainers client compatibility (all probed against the inner
  daemon): testcontainers-python works as-is (docker-py negotiates the
  API version). testcontainers-java **must be ≥ 2.0.x**: Docker 29
  dropped API versions < 1.44, and 1.x's docker-java speaks 1.32, which
  the daemon rejects at the very first `docker version` probe
  ("client version 1.32 is too old"). Also, testcontainers-java prefers
  `/var/run/docker.sock` over `DOCKER_HOST` when the socket path exists —
  the baked symlink makes that land on the sandbox engine
  deterministically, so the quirk is harmless here (probed: silently
  diverted a spike run to an unrelated podman socket before the symlink
  pointed at the engine).
- Docker API socket (default-path compatibility): the daemon binds
  `-H unix:///tmp/ocf-docker.sock` (log: `/tmp/ocf-docker.log`), and the
  image bakes `/var/run/docker.sock → /tmp/ocf-docker.sock`, so
  default-path Docker clients (docker-py, testcontainers) work with zero
  configuration. The socket lives in `/tmp` because the standard-mode
  agent (`vscode`) cannot bind under root-owned `/run`. The docker
  feature additionally pins `DOCKER_HOST=unix:///var/run/docker.sock`
  as a managed compose `environment:` entry (`DOCKER_HOST_ENV_LINE`,
  interpolated `${DOCKER_HOST:-pinned}`; the reconciler strips/re-injects
  it with the feature, custom `.env`/`-e` values beat the pinned
  default). The value is sandbox-interior only: `build_docker_env`
  (`sandbox/runtime.py`) removes `DOCKER_HOST` from every host-side
  docker/devcontainer subprocess env so the pinned line can never leak
  into the build phase (docker CLI precedence: `DOCKER_HOST` overrides
  `DOCKER_CONTEXT`; the host also has its own `/var/run/docker.sock`, so
  a leak would silently hit the wrong daemon), making
  `--docker-context` the authoritative daemon selector; legacy
  `.env`-managed lines are migrated away by `reconfigure`. The daemon is
  not supervised: a mid-life crash stays down until the container
  restarts.
- `docker compose` is the real compose v2 CLI plugin
  (`docker-compose-v2` package); `docker build` uses buildx
  (`docker-buildx` package) — both validated in-sandbox (build via the
  classic `/build` API too, which is what docker-java's
  `ImageFromDockerfile` uses).
- Packages merged into the base apt-packages feature: `docker.io`,
  `docker-compose-v2`, `docker-buildx`, `rootlesskit`, `slirp4netns`,
  `passt`, `uidmap`, `fuse-overlayfs`, `fuse3`, `iptables` — a
  distro-paired apt set (resolute ships docker.io 29.1.3 / containerd
  2.2.2 / runc 1.4.0; no third-party repo or GPG key in the image build),
  with the rootless extras for standard mode. `reconfigure` refreshes
  the managed package list whenever the docker feature stays active, so
  package-level fixes propagate without a re-init.
- Networking: user-defined networks and the default address pool are
  auto-managed — moby's allocator skips subnets already routed in the
  sandbox netns (probed: sandbox eth0 on 172.18/16, networks took
  172.17/16, 172.19/16, 172.20/16 — no `--default-address-pool` needed);
  embedded DNS resolves container names and aliases (probed);
  published ports work via iptables DNAT inside the userns (probed:
  HTTP 200 from the agent through a `-p` published nginx).
- Legacy migrations via `reconfigure`: `docker-in-docker:2` harnesses
  (detect() reports them as the `docker` feature) get the key stripped
  and the Docker packages merged; podman-era harnesses get the podman
  packages filtered out and the Docker packages merged (the shared names
  fuse-overlayfs/fuse3/uidmap/slirp4netns/passt survive the
  filter-and-re-add); the stale `docker-<repo>-<tool>` volume holding
  the podman graph root is removed best-effort after the stale container
  (`_remove_stale_engine_volume`; failure degrades to a YELLOW warning
  with the manual command). `reconfigure` always re-renders the
  `initializeCommand` from current framework code, so image-level fixes
  propagate without a re-init.
- Standard mode assumes host uid 1000 (container `vscode`); on other uids
  prefer a rootless outer daemon, where container root maps to any host
  uid. Standard mode is code-reviewed against the upstream Rootless
  Docker-in-container recipe but validated only on caps-mode hardware;
  run `ocframework reconfigure` + a smoke test after switching to a
  rootful daemon.

### JVM Build Tools

With the `java` feature, `init`/`reconfigure` prompt for Maven/Gradle:

- Maven → `m2-<repo>-<tool>` volume at `/home/$REMOTE_USER/.m2` + the
  `~/.m2/settings.xml` host mirror (only when that host file exists).
- Gradle → `gradle-<repo>-<tool>` volume at `/home/$REMOTE_USER/.gradle` +
  `GRADLE_OPTS="-Dorg.gradle.daemon=false"` pinned in `.env` (a daemon must
  not outlive the ephemeral container); deselection removes only the managed
  line, custom values survive.
- The `.npmrc` mirror mount is feature- and tool-agnostic: always present,
  `/dev/null` fallback.

### Host Identity Mirrors

- `~/.gitconfig` → `/home/$REMOTE_USER/.gitconfig` for every tool, always
  on (`OCF_GITCONFIG_PATH`, `/dev/null` fallback, refreshed by
  `reconfigure`): propagates commit identity, aliases, `insteadOf`
  rewrites, `safe.directory` entries (valid because the repo mounts at its
  identical host path). Host-only settings are tolerated, not sanitized —
  GPG signing without keys, host credential helpers, absolute `[include]`
  paths fail loudly. Only `~/.gitconfig`, not `~/.config/git/config`.
- The `ssh` feature mounts an explicit allowlist of files from host
  `~/.ssh` read-only at `/home/$REMOTE_USER/.ssh/<rel>` — one managed
  compose line per file (`${OCF_SSH_DIR_PATH}/<rel>:...:ro`). There is
  no devcontainer footprint: the ssh binary ships with the base image's
  common-utils feature (no rebuild, ever). The allowlist is prompted at
  `init`/`reconfigure` like the ports block — default: the mountable
  files currently under `~/.ssh`; private key material (content markers
  + key-like names, fail-closed on read errors via
  `config.ssh_dir_candidates`/`looks_like_private_key`), non-regular
  files and `:`-containing names are never offered, only mountable by
  typing them explicitly (warning printed). The feature flag lives in
  the compose file (`detect_ssh_files`; devcontainer `detect()` never
  reports ssh), reconciled like ports (`None` = untouched, legacy
  `SSH_MOUNT_LINE` whole-directory line stripped always). Entries whose
  host file disappeared are dropped at `reconfigure` (warning) and are
  a hard `launch` error (docker's short bind syntax would create a
  directory at the missing host path — `launch` never creates host
  paths). Legacy harnesses with the whole-directory mount (private keys
  included) hard-error at `launch` with a reconfigure remediation;
  `reconfigure` migrates them non-interactively to the current
  mountable set. No `/dev/null` fallback (the lines are only emitted
  when the feature is on, the host directory exists and the allowlist
  is non-empty). Caveats: `known_hosts` cannot grow from inside, no
  ControlMaster sockets, absolute `Include` directives break (relative
  ones work), a mounted key absent from the agent fails fast
  (`Permission denied (publickey)`, no passphrase hang).
- Host ssh-agent forwarding is always on (not feature-gated) and is
  static compose configuration: the fixed host socket directory
  (`OCF_SSH_AGENT_DIR`, default `~/.ocframework/ssh-agent`, prepared
  by `init`/`reconfigure`/`launch` via `prepare_ssh_agent_dir` — mkdir
  0700, dead socket files unlinked so `ssh-agent -a` can bind) is
  bind-mounted read-only at `SSH_AGENT_DIR_TARGET`
  (`/run/host-services`) with the managed `SSH_AUTH_SOCK` entry
  (`SSH_AGENT_SOCK_TARGET` = `/run/host-services/ssh-auth.sock`)
  anchored after `DOCKER_HOST_ENV_LINE`. Because the host path is
  fixed, launch adds nothing to `docker compose run` for forwarding —
  it only validates (`_validate_ssh_mounts`: footprint absent on
  pre-change harnesses → YELLOW reconfigure note; mount line present
  but `OCF_SSH_AGENT_DIR` empty → hard error) and reports. The
  directory mount (shared inode) makes an agent started at any time —
  even while the sandbox runs — visible without a restart; agent
  restarts at the stable path need no relaunch either (a single-file
  bind would pin one inode and go stale). The host `SSH_AUTH_SOCK` is
  deliberately not consulted (no relay): agents bind the stable path
  via `ssh-agent -a <socket>` — an idempotent start script
  (`ssh_agent_start_commands`: `ssh-add -l` exit codes 0/1 = live
  agent, reuse; 2 = no/stale socket, replace and start; line 3 loads
  keys) is printed in the init/reconfigure command summary
  (`_echo_usage_commands`, with a `Stop agent:` line) and in a YELLOW
  launch warning when no agent is listening (fail-open: mounted
  unencrypted keys keep working; dir preparation failure → warning);
  stopping instructions (`SSH_AUTH_SOCK=<path> ssh-agent -k`,
  `pkill -u $USER ssh-agent`) are documented in README.
  `build_docker_env` strips `SSH_AUTH_SOCK` and the
  `--env` pass-through skips it, so the raw host path never overrides
  the managed entry.
