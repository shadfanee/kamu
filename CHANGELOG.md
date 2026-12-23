# Changelog

All notable changes are listed here. Versions follow [Semantic Versioning](https://semver.org/).
Deployments pin a tag; read this before bumping.

## [Unreleased]

## [0.11.0] - 2026-12-22

### Added
- `web.search_provider = "searxng"`: search through your own SearXNG on this machine, with no
  account or API key. It needs a loopback address of its own (`web.searxng_address`), the only
  local address and port kamu-web may then reach, for searches only.

### Changed
- kamu-chat clears the terminal, scrollback included, when it opens.

## [0.10.0] - 2026-12-22

### Added
- `/context` in kamu-chat: what the model is sent and how much room each part takes;
  `/context full` also shows the text (`context_request` on the CLI socket).

## [0.9.1] - 2026-12-22

### Changed
- kamu-chat has a new look: a slate background, a header bar across the window with "KAMU"
  in a field of dots, a white input box, violet accents, and a highlighted choice in the approval menu. The terminal's own
  colors come back when it closes; terminals that can't report theirs keep them, and
  `--no-color` or `NO_COLOR` turns all of it off. The header shows the version, the
  model and the main keys only.

### Fixed
- kamu-chat: the approval menu no longer has a gray background that made its text hard to read,
  and the command or arguments to approve are shown in the terminal's normal text color.
- `model.id` accepts `:` and `/`, and up to 128 characters, so names such as Ollama's `llama3:8b`
  and `org/model` work.

## [0.9.0] - 2026-12-22

### Added
- The terminal (`[term]`, `docs/term.md`): `kamu-term`, an MCP server that runs commands in a
  systemd sandbox on scratch copies of projects from the shared folder.
  - `term.run` is always Act tier: the user approves every command (the card shows it). One
    command at a time, a time limit (`term.command_timeout`, at most `command_timeout_max`), no
    input, a minimal environment, output capped and stripped of terminal escapes. When it ends,
    times out or is stopped (`/stop`), its process group and every other process of the user
    are killed.
  - The unit: its own user, no network (`PrivateNetwork=`, `IPAddressDeny=any`, Unix sockets
    only, and a firewall rule), `ProtectSystem=strict` with the shared folder read-only, no
    homes, nothing of kamu's, no devices, no privileges or namespaces, a system-call filter,
    `CPUQuota=`, `MemoryMax=` and `TasksMax=`.
  - `term.status` and `term.reset` show and renew the workspace. `term.propose_changes` turns
    the workspace's changes into one `files.apply_changes` approval, which the gateway builds
    directly (the model never carries the contents); each step requires the shared folder's
    file to be unchanged since it was copied.
- Change sets: `replace` (a file's whole content, given its current `base_sha256`) and
  `delete` with an optional `base_sha256`.
- `[[mcp]] call_timeout`: a per-server limit for one call, instead of `gateway.tool_timeout`.
- `kamu-dev --term`: the terminal tools, not sandboxed (it says so).
- `config-check` warns when `term.command_timeout_max` doesn't fit in `gateway.request_timeout`.

### Changed
- The helper refuses changes to `term.enabled`, `user`, `socket`, `shell`, `cpu_quota`,
  `max_copy_bytes` and `[units.term]`.
- The example config uses a 64k context window and a 24k history budget, so one turn always
  fits.

## [0.8.0] - 2026-12-22

### Added
- Change sets in the shared folder (`files.write`, off by default; `docs/files.md`):
  `files.apply_changes` creates, edits (exact text replacement), moves, makes folders and
  deletes (to the trash), up to `files.max_changes` per set, all or nothing.
  - Always Act tier (the gateway refuses it at any other). Before asking, the gateway has
    kamu-files check the set against the folder (`files.check_changes`, not offered to the
    model): a set that can't apply goes back to the model, and the approval card's summary is
    the set's diff. kamu-chat shows it coloured, with files that can run code flagged.
  - Applied after a second check; a failed step undoes the ones before it. New files never
    overwrite anything that appeared meanwhile.
  - Never inside `.git/`, `.hg/`, `.svn/`, `.vscode/`, `.idea/`, `.direnv/`, to `.envrc` or
    `.desktop` files. Files Kamu writes are mode 0660, never executable.
  - Earlier versions of edited and deleted files, with a manifest of fingerprints, go to
    `.kamu-trash/` for `files.trash_days`; the model can't see it.
  - With writes on, the unit gets `ReadWritePaths=` for the folder and `UMask=0007`.
- `kamu-dev`'s shared folder accepts change sets.

### Changed
- The helper also refuses changes to `files.write`.

## [0.7.0] - 2026-12-22

### Added
- The shared folder (`[files]`, `docs/files.md`): `kamu-files`, an MCP server for a folder you
  and Kamu share, with `files.list`, `files.read` (long files in parts), `files.search` and
  `files.info`. Read-only for now.
  - It runs as its own user (`files.user`), reaching the folder only through the share group
    (`files.group`), behind a Unix socket only the gateway can open. Its unit has no network,
    no homes and a read-only system; the firewall rejects the user's connections; the gateway's
    unit makes the folder inaccessible.
  - Paths are opened component by component with `O_NOFOLLOW`: no `..`, absolute paths or
    links, including links swapped in during a call. Only regular UTF-8 text files are read.
  - Output is untrusted. `files.root` can't be in system folders, homes or kamu's own paths.
- `kamu-dev` serves a shared folder (`<dir>/share`); `--no-files` turns it off.

### Changed
- `config-apply` through the helper refuses changes to `files.enabled`, `user`, `group`, `root`
  and `socket`.
- `kamu-dev` uses smaller tool limits so one turn fits its 32k window.

## [0.6.0] - 2026-12-22

### Added
- Auto-compact (`context.compact`, on by default): when a reply leaves stored context at
  `context.compact_at` of the budget (80%), the model summarises the oldest exchanges after the
  reply, with no tools, keeping the newest `context.compact_keep` (40%) as they were. The
  summary goes in the system prompt, so the prompt's start stays the same (and llama-server's
  cache keeps working) until the next compaction. Summarised turns stay stored until they
  expire. In a conversation that read untrusted content the summary is wrapped as untrusted
  data, and later summaries that fold it in stay untrusted. If the summary fails, old turns are
  dropped as before. Audit: `compacted`, `compact_failed`.
- `/compact` in kamu-chat, and the CLI-only `compact` request: summarise everything but the
  newest exchange now.
- A prompt larger than the model's context now ends with `error {code: "context_full"}` and a
  clear message in kamu-chat, and starts a summary so that sending again works.
- A reply cut off for lack of room (`finish_reason` `length`) says so.
- `kamu-ctl config-check` and the gateway warn when history, tool results and the reply can
  together exceed `model.context_window`.

### Changed
- The state database gains `summary` columns on conversations and `compacted` on turns
  (migrated automatically).

## [0.5.0] - 2026-12-22

### Added
- Three kinds of memory note (`docs/memory.md`):
  - `general`: in every system prompt, as before.
  - `specific`, with a topic: kept out of the prompt; notes that match the user's own message
    (SQLite FTS5 with stemming, never tool output) are attached to that message in
    `<kamu_notes>` tags, up to `memory.match_notes` / `memory.match_chars`. The stored
    conversation and the system prompt don't change.
  - `private`, with a label: encrypted at rest (AES-256-GCM, key from the new
    `memory.key_credential`); the model sees only labels. The new built-in
    `kamu.recall_private` reads one note, always at Act tier, only during a reply that waits
    for approval. The note is used for that reply only: the stored exchange gets a
    placeholder and the reply is redacted. The conversation becomes private.
- Egress calls whose arguments contain a private note's text, or a number or code from it,
  need approval in any conversation.
- `/memory` and `kamu-ctl memory`: `add --specific "<topic>"` / `add --private "<label>"`,
  `edit`, `move`, `show` (private notes, CLI socket only), `forget`.
- Audit: `memory_matched` (note numbers attached to a message). Private note text is never
  recorded, and a decided approval of a private note proposal keeps only its label.
- Dev mode creates a memory key, enables the memory tools and waits for approvals.

### Changed
- `kamu.memory_search` no longer returns private notes.
- The `memory` request's `private`/`public` ops are replaced by `move`; `memories` notes carry
  `kind`, `topic` and `label` (private notes have no `text`).
- The state database migrates 0.4.0 notes: private ones get the label "private note N" and are
  encrypted when the gateway first starts with a key.

## [0.4.0] - 2026-12-22

### Added
- Memory: short notes about the user, kept across conversations (`docs/memory.md`). The
  model proposes a note with the built-in `kamu.remember`, which the gateway runs only at
  Act tier, so the user approves every note. Notes are folded to one line. Normal notes go
  into every system prompt (up to `memory.prompt_chars`, newest first). Private notes stay
  out of the prompt and are reached with `kamu.memory_search`; a result holding one marks
  the conversation private, so web calls ask first.
- `/memory` in kamu-chat and `kamu-ctl memory`: list, add (`--private`), forget, and make
  notes private or public. A new CLI-socket-only `memory` request and `memories` reply.
- `[memory]`: `max_items`, `max_chars`, `prompt_chars`.
- `kamu-ctl config check` flags a policy that puts `kamu.remember` below Act tier.

### Changed
- The state database gains a `memories` table (created on start; nothing to migrate).

## [0.3.0] - 2026-12-21

### Added
- Web access (optional, `[web]`): `kamu-web`, an MCP server with `web.search` and `web.fetch` (a page as readable text: no scripts, hidden text removed, links
  listed). It runs as its own user (`web`), is reached only through a Unix socket owned by the
  gateway's group, and is the only part of kamu that can reach the internet. kamu renders
  `kamu-web.socket`, a hardened `kamu-web.service` (`IPAddressDeny=` for local and private
  ranges, `SocketBindDeny=any`) and nftables rules for that user: DNS to the resolver, TCP
  80/443 to public addresses, nothing else. kamu-web also checks every address it connects
  to, including after redirects. See `docs/web.md`.
- `web.search_provider`: `tavily` (default; works without an account in Tavily's keyless mode,
  or with a free key), `brave` (needs a key) or `none`. Raw results only (no AI-written
  answer); results are cached in memory for 20 minutes; a daily cap (`web.searches_per_day`).
- Policy labels `private`, `egress` and `url_argument`. Once a `private` tool's output is in a
  conversation, every Read-tier `egress` call needs approval (sticky, like taint). A fetch of
  a URL that neither the user nor an earlier egress result supplied needs approval. The
  approval shows the exact query or URL, and the audit log records the arguments and host of
  every egress call. `kamu-ctl config check` warns about unlabelled web tools.
- `gateway.approval_wait`: a reply can wait for the approval decision and then continue with
  the result. Default 0 (the previous behaviour).
- Built-in tools `kamu.current_time` and `kamu.location`, and `[locale]` (`timezone`,
  `location`, `date_in_prompt`). By default the system prompt gets a line with today's date
  (day precision, so the prompt cache stays valid).
- MCP servers can be reached over a Unix socket (`[[mcp]] uds = "…"`).
- `kamu-chat` says why a normally free web call needs approval.

### Changed
- The gateway's generation lock is no longer held while tools run or while a reply waits for an
  approval.
- The helper's `config apply` refuses changes to `web.enabled`, `web.user`, `web.socket`,
  `web.dns_servers`, `web.search_provider` and `web.search_credential` (installer only).
- State database: new `private` column and `urls` table, added automatically on start.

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
