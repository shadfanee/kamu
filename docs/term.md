# The terminal

Kamu can run commands (tests, builds, linters, scripts) for the projects in
the [shared folder](files.md), in a sandbox. It never runs anything as you,
in the gateway, or on your real files. You approve every command, and
anything a command changes comes back to you as a change set to approve,
like file edits. So the terminal doesn't open a side door around the
approval rules.

## Pieces

```mermaid
flowchart LR
  gw[Gateway - user agent] -- MCP, unix socket --> term[kamu-term - user term<br/>systemd sandbox, no network]
  term -- copies, read-only --> share[(Shared folder)]
  term -- runs commands in --> ws[(Workspace<br/>/var/lib/kamu-term)]
  gw -- approved change set --> files[kamu-files] --> share
```

* **kamu-term** is an MCP server with four tools:
  * `term.run`: run a command line with bash in a project's workspace.
    **Always Act tier**: the gateway asks you every time, whatever the policy
    says, and the card shows the exact command.
  * `term.status`: what changed in the workspace compared with the shared
    folder.
  * `term.reset`: throw the workspace away and copy the project again.
  * `term.propose_changes`: bring the workspace's changes back (see below).
* A **project** is a top-level folder of the shared folder (or `.` for all of
  it). The first command copies it into kamu-term's own state directory. The
  copy keeps the execute bits, so the project's own scripts run, and links
  are copied as links, never followed.

## The sandbox

kamu-term runs as **its own system user** (`term`), and systemd builds the
sandbox around it as root when the service starts. Every command inherits it:

| Lock | What it means |
| --- | --- |
| `PrivateNetwork=yes`, `IPAddressDeny=any`, Unix sockets only, a firewall rule for the user | No network at all: nothing can be downloaded or sent anywhere |
| `ProtectSystem=strict`, the shared folder `ReadOnlyPaths=` | The system and your real folder are read-only; only the workspace can change |
| `ProtectHome=yes`, kamu's config, state, credentials and sockets inaccessible | It sees system programs and the workspace, nothing of yours or kamu's |
| `PrivateDevices=yes` | No devices, the GPU included |
| `NoNewPrivileges=yes`, no capabilities, no set-uid, no new namespaces, a system-call filter | Commands can't become root or gain privileges |
| `MemoryMax=`, `CPUQuota=`, `TasksMax=` for the whole service (`[units.term]`, `term.cpu_quota`) | A runaway command can't freeze your PC |
| A time limit per command (`term.command_timeout`, at most `term.command_timeout_max`), no input, an output cap | Hung commands are killed; output can't flood the context |

When a command ends, times out or is stopped, its whole process group is
killed, and then every other process of the `term` user: nothing started in
the background keeps running. There is one command at a time. `/stop` in
kamu-chat (or `kamu-ctl stop`) cancels a running command and kills it.

Commands get a minimal environment: `PATH` with system programs only,
`HOME` in the workspace, `TERM=dumb`, `CI=1`. Their output has terminal
escapes removed, and it is **untrusted** (it includes the project's own text),
so the conversation is marked as having read untrusted content.

## Bringing changes back

`term.propose_changes` compares the workspace with the shared folder as it
was copied and turns the difference into **one change set** for
`files.apply_changes` ([files.md](files.md#change-sets)). The gateway sends it
straight to the approval card: the model never carries the files' contents.

* Changed files become `replace`, new files `create`, removed files
  `delete`. Each step requires the file in your real folder to be **exactly as
  it was when it was copied** (its SHA-256), and a `create` requires that
  nothing exists there. So nothing you edited meanwhile is overwritten: the
  set is refused, the model is told why, and you aren't asked.
* You get the same card as any change set: the full diff, with files that can
  run code flagged. Approve it and it's applied, all or nothing, with the old
  versions in `.kamu-trash/`.
* Left out, and listed on the card: changes inside `.git/`, `node_modules/`,
  `.venv/`, build output and the other big folders; places Kamu never writes
  (`.vscode/`, `.envrc`, ...); links; files that aren't text; files over
  `files.write_max_bytes`. At most `files.max_changes` per set; the rest waits
  for the next one.

This needs `[files]` with `write = true` and `files.apply_changes` at `act`.

## Setting it up

```sh
sudo useradd --system --no-create-home --shell /usr/sbin/nologin --user-group term
sudo usermod -aG kamu-share term
```

Then in `kamu.toml`:

```toml
[term]
enabled = true
command_timeout_max = 240   # keep this + 30 below gateway.request_timeout
```

and in the policy `term.run` at `act`, `term.status`, `term.reset` and
`term.propose_changes` at `read` (see `examples/policy.example.toml`). The
installer renders `kamu-term.socket` and `kamu-term.service`.

**Check the sandbox once it runs.** Ask Kamu to run `curl -sI
https://example.com`, `ls ~`, `cat /etc/kamu/kamu.toml` and `touch
/srv/kamu-share/x`: all four must fail.

## What it won't do

* **No network:** `pip install`, `npm install` and `git fetch` fail. Install
  dependencies yourself in the project (they're copied with it). Access
  limited to package registries is a possible later option.
* **No servers or interactive programs:** commands only. Nothing waits for
  typing, and nothing keeps running after the command.
* **Output arrives when the command ends**, not line by line.

## Limits that remain

* **The sandbox shares your Linux kernel.** A kernel exploit could escape it;
  a virtual machine could not. The systemd sandbox is strong for running your
  own projects' tests and builds. A small VM is the upgrade path for running
  truly untrusted code.
* **Write-and-execute memory is allowed** (no `MemoryDenyWriteExecute=`),
  since compilers and JIT runtimes such as Node need it.
* **Approving a command is approving code.** A test suite runs whatever the
  project's code does. The sandbox limits what that can reach; the card shows
  you what will run.
