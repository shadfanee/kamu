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
   A compromised app API can relay decisions but can't forge them. There is
   no terminal approval path.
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
6. **Firewall guards.** An nftables table limits which local users can open
   TCP connections to the model server and to configured services (for
   example a mail MCP server), matched by socket owner (`meta skuid`) before
   NAT, so container port forwards are covered too.
7. **An append-only audit log** with a hash chain. Every request, tool call,
   decision and outcome is recorded (event types, tool names, tiers,
   argument hashes, timings; no content unless `gateway.log_content` is on).

## Known limits

* **The audit log is owned by the gateway user.** The hash chain makes
  tampering detectable, not impossible: a compromised gateway could rewrite
  the whole file. The chain head is written to the system journal (which the
  gateway can't modify) at intervals, so a rewrite is detectable against it.
* **`admin_group` is close to root.** Its members can use the helper to
  restart Kamu's units and to apply a new `kamu.toml`. The helper renders
  that config itself with root-owned templates and validates every value, so
  members can't write arbitrary unit files, but they can, for example, change
  which binary the model service runs (as the unprivileged model user) or
  open a firewall guard. Only add people you'd give sudo to.
* **Read tools can leak.** A Read tool's output goes to the model, and the
  model's reply goes to you. Kamu has no outbound channel for the model in
  this design (no Act tools without approval, no network for the gateway
  other than loopback), so the leak path is the reply itself.
* **Draft text is model output.** Read it before you send it anywhere.
* **The firewall guards local users only.** Rules match connections from this
  machine. They don't replace binding services to loopback.
* **Prompt delimiters are not a defence.** They help a well-behaved model.
  Kamu assumes they fail.

## Reporting a problem

Open a GitHub issue for non-sensitive problems. For anything that could put
users at risk, use GitHub's private vulnerability reporting on this
repository instead of a public issue.
