# Changelog

All notable changes are listed here. Versions follow [Semantic Versioning](https://semver.org/).
Deployments pin a tag; read this before bumping.

## [Unreleased]

## [0.2.1] - 2026-12-21

### Fixed
- `kamu-chat`: resizing the terminal left broken copies of the input box on screen (the
  terminal re-wraps lines already drawn, so the old drawing could not be erased exactly).
  After a resize, once the size settles, the screen is cleared and the conversation is
  printed again at the new width, so replies re-wrap too. Ctrl+L does the same on demand.
- `kamu-chat`: the status line shortens to fit narrow terminals, and the input placeholder
  no longer wraps.

## [0.2.0] - 2026-12-21

### Added
- New `kamu-chat`: an inline terminal app in the style of Claude Code. A KAMU banner, replies
  rendered as Markdown, tool calls as they happen, an input box with multi-line editing,
  history and `/` command suggestions, a spinner, and a status line with model state and
  context left. `--plain` (or a non-terminal stdin/stdout) keeps the line-by-line chat.
- Optional terminal approvals: with `gateway.cli.approvals = true`, Act requests open an
  Approve/Deny menu in `kamu-chat`. New CLI-only message `local_approval`, bound to the
  stored action's hash and audited with the caller's uid. Off by default. In a tainted
  conversation the menu starts on "No".
- Protocol: `session` (CLI socket, on connect), `tool` events during a reply, and
  `context: {used, limit}` on `message_done`.
- Dependencies: `prompt-toolkit`; `rich` is now a direct dependency (it already came with
  `textual`).

### Changed
- The model is told an Act call needs "the user's approval", no longer "on their phone".

## [0.1.1] - 2026-12-19

### Security
- Refuse llama-server flags that make it run tools, MCP servers, an MCP proxy or RPC by itself
  (`--tools`, `--agent`, `--mcp-servers-*`, `--ui-mcp-proxy`, `--allow-unauthenticated-tools`,
  `--rpc`, `--props`, `--slot-save-path`), and every `LLAMA_ARG_*` and `LD_*` variable in
  `model.server.env`.
- New `model.server.hardening_args` (default `--no-agent --no-ui-mcp-proxy`), appended to the
  llama-server command line.

### Added
- `kamu-ctl config check --host` also runs `llama-swap -validate` on the generated config.

## [0.1.0] - 2026-12-19

### Added
- `kamu.toml` schema with strict validation (ports, users, paths, unit names, model flags).
- Policy file: tiers (read, draft, act, never), allowlist, toolsets.
- Renderer for llama-swap config, systemd units (gateway, sockets, model server,
  helper, firewall) and nftables rules, with overridable templates and golden-file tests.
- Socket protocol documentation, canonical JSON, approval and control signature
  verification, shared test vectors.
- Fake OpenAI-compatible model server (with llama-swap lifecycle emulation) and fake MCP server.
- CI: lint, type check, tests, nftables syntax check, secret and personal-data scans.
- Gateway: Unix-socket server (systemd socket activation or self-bound), streaming replies,
  "waking" status for llama-swap, per-conversation context in SQLite (whole exchanges, dropped
  not summarised), reasoning stripped from stream and context, request and tool timeouts,
  cancel, reconnect handling.
- Model backends: any OpenAI-compatible endpoint; llama-swap lifecycle adapter (`/running`,
  load via `/upstream`, unload).
- Tools: MCP adapter (Streamable HTTP with bearer token, stdio), built-in `draft_reply`,
  policy-filtered registry with Never warnings.
- Permission engine: tiers, allowlist, JSON-schema validation, taint, per-request cap,
  untrusted-output wrapping, Stop (persistent, cancels in-flight calls) and CLI-only resume,
  Draft cards, signed Act approvals that run exactly the stored action.
- Append-only, hash-chained audit log with no content by default.
- `kamu-chat`, `kamu-ctl` (status, stop, resume, model load/unload, audit, config check/diff/render),
  `kamu-dev`, and a shared contract script (`docs/contract-script.json`).
- `kamu-helper`: root helper with a fixed list of verbs, SO_PEERCRED group checks, signed app
  requests with persistent nonces, config and policy apply with diff check, nft check and rollback,
  and locked sections that only the installer can change.
- `kamu-ctl services|restart|journal|users|firewall reload|config apply|policy apply`.
- System probe (units, listening ports and their owners, users and groups, VRAM) for the
  `system` message and the panel.
