# Security model

## What Kamu assumes

* **The model is hostile.** It may have no refusals, it may follow any
  instruction it reads, and it can be steered by anything in its context:
  emails, web pages, tool output. Everything it produces is untrusted.
* **Tool output is hostile** when it contains other people's content.
* **The companion app's API may be compromised.** It must not be able to
  approve actions, resume tools, or run privileged actions on its own.
* The operator (the person in `admin_group` at the keyboard) is trusted.
* Root is trusted.

## What protects you

Limits live in code and in the operating system, never in the prompt.

1. **Tiers and an allowlist** ([policy.md](policy.md)). The model only asks;
   the gateway decides. Unknown tools are Never.
2. **Signed approvals.** Act-tier calls run only with an ECDSA signature from
   a registered device's approval key over the hash of the exact stored
   action, checked by the gateway itself against a root-owned registry.
   A compromised app API can relay decisions but can't forge them. The one
   exception is opt-in: with `gateway.cli.approvals` on, a member of
   `users.cli_group` can approve from `kamu-chat` on the machine itself. The
   decision is bound to the hash of the exact stored action and recorded in
   the audit log with the user's uid. It is off by default; turn it on only
   if everyone in the CLI group may approve.
3. **Stop.** One message disables every tool; only the machine's CLI socket
   can resume.
4. **Separate system users.** The model server, the gateway, and the companion
   app's API each run as their own user with no login shell, no sudo and no
   access to home directories. Secrets are systemd credentials, visible only
   to the gateway process.
5. **Hardened units.** `NoNewPrivileges`, `ProtectSystem=strict`,
   `ProtectHome`, empty capability sets, syscall filters, and
   `IPAddressDeny=any` / `IPAddressAllow=localhost` so neither the gateway nor
   the model server can reach the internet.
   With web access on, the one part that can is **kamu-web**, as its own user
   with no access to kamu's data, reachable only through a socket the gateway
   owns, and limited to HTTP(S) on public addresses ([web.md](web.md)).
6. **Firewall guards.** An nftables table limits which local users can open
   TCP connections to the model server and to configured services (for
   example a mail MCP server), matched by socket owner (`meta skuid`) before
   NAT, so container port forwards are covered too.
7. **Memory you approve.** The model can only propose a note
   (`kamu.remember`, forced to Act tier); notes are folded to one line.
   Topic notes are matched against your own words only. Private notes are
   encrypted at rest, shown to the model as labels, read only with your
   approval for one reply, kept out of stored history and the audit log, and
   web calls that contain one ask first ([memory.md](memory.md)).
8. **An append-only audit log** with a hash chain. Every request, tool call,
   decision and outcome is recorded (event types, tool names, tiers,
   argument hashes, timings; no content unless `gateway.log_content` is on).

## Known limits

* **The audit log is owned by the gateway user.** The hash chain makes
  tampering detectable, not impossible: a compromised gateway could rewrite
  the whole file. The chain head is written to the system journal (which the
  gateway can't modify) at intervals, so a rewrite is detectable against it.
* **`admin_group` is powerful.** Its members can use the helper to restart
  Kamu's units, read their logs and apply a new `kamu.toml` or policy. The
  helper renders the config itself with root-owned templates, validates every
  value, and refuses changes to `[paths]`, `[users]`, `[services]`, `[helper]`,
  `firewall.table` and the model unit's device list: those decide where root
  writes and which user runs what, so they change only through the installer
  with sudo. Members can still change the model's flags, the MCP servers the
  gateway talks to, the tool policy and the firewall guards. Only add people
  you trust with your assistant's configuration.
* **Read tools can leak.** A Read tool's output goes to the model, and the
  model's reply goes to you. Without web access, Kamu gives the model no
  outbound channel (no Act tools without approval, no network for the gateway
  other than loopback), so the leak path is the reply itself. Web tools are an
  outbound channel. That is why egress calls need approval once private data
  is in the conversation, and why a fetch of a URL the model made up needs
  approval ([web.md](web.md)). Clients must not load images or links in
  replies automatically.
* **Draft text is model output.** Read it before you send it anywhere.
* **Approved notes are trusted.** A note you approve goes into every future
  prompt. Read a proposed note before approving it, especially when the card
  says the conversation read an email or a web page.
* **The shared folder is untrusted and readable.** Files there may come from
  cloned repositories or downloads, so kamu-files' output is untrusted data.
  Anything you put in the folder, the model can read and quote: keep keys,
  `.env` files and passwords out of it. kamu-files runs with no network and
  never follows links; the gateway has no access to the folder at all
  ([files.md](files.md)). With `files.write`, every change set is an Act
  approval showing its diff; read it, since code Kamu writes is code you
  will run.
* **The terminal sandbox shares the kernel.** kamu-term's commands run with
  no network, no homes, a read-only system and your folder read-only, as
  their own user with no privileges, and you approve each one. A kernel
  exploit could still escape a systemd sandbox; a VM is the upgrade for
  truly untrusted code ([term.md](term.md)).
* **Summaries are model-written.** Auto-compact replaces old turns with a
  summary the model writes, with no tools. It can lose or garble details, and
  an injected instruction can survive in it in the model's own words. So a
  summary of a conversation that read untrusted content is wrapped as
  untrusted data, the conversation keeps its taint and private marks, and a
  summary never becomes a memory note. The summarised turns stay stored until
  they expire, and the audit log records each compaction.
* **The firewall guards local users only.** Rules match connections from this
  machine. They don't replace binding services to loopback.
* **The model server has tools of its own.** Recent llama-server builds can run
  built-in tools (including shell commands and file writes), MCP servers and
  an MCP proxy themselves. Any of them would let the model act outside Kamu's
  permission engine. kamu refuses those flags and every `LLAMA_ARG_*`
  variable in `kamu.toml`, passes explicit off switches
  (`model.server.hardening_args`), and the model unit has no network beyond
  loopback, no home directories and a read-only system. Check new llama.cpp
  releases for new switches of this kind before upgrading.
* **Prompt delimiters are not a defence.** They help a well-behaved model.
  Kamu assumes they fail.

## The helper

`kamu-helper` is the only part that runs as root. It is socket activated and
does a fixed list of things with fixed arguments (see
`src/kamu/helper/core.py`):

| Socket | Who (SO_PEERCRED) | Verbs |
| --- | --- | --- |
| admin | root or members of `users.admin_group` | status, restart, journal, user-check, firewall-reload, config-check, config-apply, policy-check, policy-apply |
| app (off by default) | members of `users.app_group` | status; restart of `services.app_restartable`, signed by a paired device's approval key, single-use nonce, timestamp window |

It never runs a shell and never takes a path, a command or a unit file from a
request. `restart` and `journal` only accept Kamu's own units (and
`services.watch` for journal). `config-apply` checks the rules with `nft -c`,
compares against the diff the operator reviewed, writes atomically, restarts
what changed, and restores the old files if a unit doesn't come back. Its
unit has only `CAP_NET_ADMIN` and `CAP_DAC_READ_SEARCH`, no network, and can
write only to the config and unit folders. The helper can't approve actions:
it has no approval verb. (Terminal approvals, when enabled, go through the
gateway's CLI socket, not the helper.)

## Reporting a problem

Open a GitHub issue for non-sensitive problems. For anything that could put
users at risk, use GitHub's private vulnerability reporting on this
repository instead of a public issue.
