# Project layer contract

- System layer (`$DSH_HOME`: provider route, default model, credentials,
  `.env` with API keys): never modify.
- Project layer (this `.dsh/` directory, `cordis.patch.yml`): you may
  edit it; changes apply to all future sessions, because every new
  session starts as a fresh process reading the current overlay.
- Session layer: install plugins freely through `plugin_manager`; they
  live only in this session's process. If something is needed
  long-term, declare it in `cordis.patch.yml` instead (a relative row
  `name` resolves beside it; pnpm-installed packages live under
  `./node_modules/`).
- Skills are files under `.dsh/skills/`: read them yourself when a
  task matches.
