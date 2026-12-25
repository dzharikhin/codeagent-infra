# dsh nuts and bolts

Read-only snippet library for the **dsh** (DeepSeek Harness) agent,
mounted together with `common/` into the container at
`.dsh/framework-nuts-and-bolts/`.

## Layout

- `plugins/acp-sandbox/` — the ACP session router. The root dsh
  process (started by `ocframework launch --tool dsh --acp <postfix>`,
  wired by `.dsh/root.patch.yml`) replaces its stock in-process ACP
  bridge with this plugin: every `session/new` spawns a dedicated
  child dsh process with its own profile under `$DSH_HOME` and the
  project's `cordis.patch.yml`, so plugin installs stay session-scoped
  and project-layer edits reach only future sessions. `session/load`
  (chat reopen) translates to spawning a child and issuing
  `session/resume`; permission requests relay child → root → editor.

Nothing here is rewritten by the framework; edit the files (on the
framework side) and the next launch picks them up.
