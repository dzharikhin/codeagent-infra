# Vision

## Goal

Enable a developer to attach an AI coding agent to an existing project safely and efficiently without polluting the main project history with framework-specific artifacts.

## Scope

The development process with an AI agent differs minimally from normal development. The agent handles routine tasks, but all critical decisions remain with the developer, who stays engaged throughout the process.

The framework does not:
- support parallel task execution (significantly different from normal development)
- support "vibe coding" where the agent works autonomously and returns finished results

## Core Principles

1. **Open source** - no dependency on proprietary solutions
2. **Non-invasive** - the codebase remains clean; attaching an AI agent is like choosing an IDE - different developers can work on the same project using different tools with no traces in the codebase
3. **Secure** - the agent runs in an isolated environment; access to files outside the current project is strictly controlled; no secrets are exposed unless explicitly configured
4. **Transparent** - all configuration layers are visible to the developer
5. **Reproducible** - all configuration levels are version-controlled

## Architecture

The framework consists of three parts with explicit borders. Borders are expressed as module names in code, variable prefixes in `.env`, and directory structure for content.

### Part 1: Sandbox

Tool-agnostic isolation around the project: devcontainer image build, Docker Compose runtime, mounts, networks, ports, and the environment variables belonging to this layer. Barely linked to the agent tool — valuable on its own, it creates a restricted, easily reusable sandbox around a project, better than plain devcontainers.

- Code: `opencode_framework/sandbox/`
- Border rule: sandbox code never imports tool-specific knowledge. Tool installation details arrive only as slot values (`{{AGENT_FEATURE}}`, `{{AGENT_INSTALL}}`, build args, service/entrypoint names, `{{AGENT_ENV}}`, `{{AGENT_MOUNTS}}`) provided by Part 2. Not every tool has a devcontainer feature — installation may fall back to Dockerfile-based install; this remains a sandbox concern fed with tool-specific knowledge.

### Part 2: Agent Tool Integration

Integration of agent tools (opencode, qwen, dsh-freehand) and their layered
configuration. Two integration models: **profiles** (opencode, qwen — vanilla
tool + sandbox contract, template shipped by the framework) and **flavors**
(dsh-freehand — a standalone tool repository; its project layer is
materialized into the config worktree from a local clone of the tool repo,
never a copy of the whole repository). A project may host several harnesses side by side — one per tool — each isolated and independent: its own config worktree, `.env`, container, volumes, and image tag. This part absorbs the tools' configuration complexity:

effective config = global < project (mandatory) < env < CLI args

- Code: `opencode_framework/agent/` — `registry.py` (one ToolSpec per tool: binary, install, env/mount fragments, serve, version pin), `layers.py` (env sections, global-layer stub fallbacks), `template.py` (project-template sync: materialize/drift/three-way merge, user wins conflicts)
- Payloads: `framework-config/<tool>/project-template/` — the default project-layer content, materialized into the worktree at init and merged forward by `reconfigure` (`ocframework diff` previews); plus global-layer stubs (auth). The framework config layer itself is gone from runtime: curated config ships as the template and becomes owned, editable project files

#### Layer 1: Global User Level

Global settings are discovered automatically at fixed per-tool paths:
- opencode: `~/.config/opencode` (configuration directory, incl. `.env` with provider API keys and `cli.json` terminal settings). Authentication is env-only: the sandbox never stores credentials (the read-only `auth.json` is the framework's empty stub, and connecting providers from inside is denied), so there is no host auth mirror on v2
- qwen: `~/.qwen/settings.json`
- dsh: `~/.dsh/cordis.patch.yml` (system layer: provider route + default model), `~/.dsh/.credentials.yaml` (credential store), `~/.dsh/.env` (global env)

This level contains elements reused across projects:
- provider blacklists/whitelists
- base provider configuration (URLs, models)

Configuration at this level:
- is optional if the user wants to fully configure each of his projects
- cannot be modified by the agent (mounted read-only)
- is controlled by the developer outside of project work
- may or may not be version-controlled
- changes affect all configured projects

#### Layer 2: Framework Level

This level defines the standard usage pattern for AI coding agents:
- isolation settings (containerization, OS versions, tools)
- environment setup (user, paths, utilities)
- agent selection and version
- agent defaults (plugins, interface, models, permissions, limits)
- customization points for project-specific configuration

Configuration at this level:
- cannot be modified by the agent (mounted read-only)
- is version-controlled independently of development projects
- changes affect all configured projects

#### Layer 3: Project Level (optional)

Individual settings for each project:
- environment customization for the specific project
- agent configuration (settings, MCP servers, skills, tools)

Configuration at this level:
- is part of the project thus can be modified by the agent
- is controlled by the developer outside agent sessions
- is version-controlled within the project: on the per-developer agent branch (opencode) or, for tool-native project paths (`.qwen/`, `.dsh/`), deliberately committed as team config (gitignored by default otherwise)
- the framework generates the initial project layer only if missing; existing content is never overwritten

### Part 3: Nuts-and-bolts

A snippet library showing how to configure a tool properly. Split into:
- common - tool-agnostic concepts: agents, commands, skills, MCP examples
- tool-specific - how to make something work in the specific tool

Content lives at `framework-nuts-and-bolts/{common,opencode,qwen}/`. Delivery is tool-conditional: `common/` plus the active profile's folder are mounted read-only into `.opencode/framework-nuts-and-bolts/`; external flavors mount nothing (self-contained content). The library is a reference, not a native discovery path — contents are copied or adapted into the project layer.

## Usage Concept

### Initial Framework Setup

1. Clone the framework repository locally
2. Install the project setup script via `pipx` so it runs in a proper environment

### Initial Project Setup

1. Navigate to the project where you want to attach an AI agent
2. Run the setup script to prepare the project: agent tool selection, version control setup, configuration layers, containers, environments
3. Launch the configured AI agent

### Framework Updates

1. Update the framework repository
2. All configured projects automatically pick up configuration template changes

## Non-Goals for V1

- automatic install of missing required dependencies
- automatic repair of broken environments

## Main Decisions

- Each `init --tool <name>` creates one independent harness with fully isolated configuration: per-tool config worktree (`.opencode/`, `.qwen/`, `.dsh/`), `.env`, container, named volumes, and image tag. Adding another tool is a second `init --tool`; existing harnesses are never touched
- Config branches are per-tool and marked: `codeagent-<user>-<tool>` (e.g. `codeagent-alice-opencode`, `codeagent-alice-qwen`, `codeagent-alice-dsh`) — git refuses to check out one branch in two worktrees
- `launch` auto-detects configured harnesses: a single valid config launches directly; several valid configs prompt for a choice (interactive TTY) or fail with a `--tool` remediation (non-interactive)
- The agent tool is configurable via a ToolSpec registry (opencode, qwen,
dsh-freehand), persisted per harness as `OCF_AGENT_TOOL`
- The sandbox (Part 1) is tool-agnostic and usable without an agent
- Config precedence: global < project < env < CLI args; the framework materializes the project layer from its template and merges template updates on `reconfigure`, the agent tool computes the effective configuration
- Project-local root is `.opencode/`
- `.opencode/` is both the per-developer configuration worktree and the standard framework entry point; project-level agent config lands in the worktree (opencode) or the tool-native project path (`.qwen/`, `.dsh/`, gitignored by default or committed as team config)
- Main project branch stays free of framework-specific committed artifacts
- Per-developer project config is versioned on a separate branch, local by default
- Framework never auto-commits; developer controls commits

## Success Criteria

- `init` works in a supported Git repo for every tool
(`--tool opencode|qwen|dsh-freehand`) and produces `.opencode/` (plus
`.qwen/` for qwen, `.dsh/` for dsh-freehand)
- Generated config is sufficient to launch the container with the selected agent on board
- The agent starts automatically from the generated setup
- Project config can be versioned independently from the main project branch, or deliberately committed as team-shared config
- Missing prerequisites and incompatible states fail with concrete remediation guidance
- Existing opencode projects keep working unchanged after the framework update
