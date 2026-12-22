# Kamu

Kamu is a small, strict agent harness for running your own AI assistant on
your own machine. It connects any OpenAI-compatible model endpoint
(llama-swap, llama-server, Ollama, vLLM, LM Studio) to tools served over
[MCP](https://modelcontextprotocol.io), and it decides every tool call itself:
the model can only ask.

Kamu is built for models you shouldn't trust: local models with no refusals
that will follow any instruction they read, including instructions hidden in
an email. Every limit is enforced in code and by the operating system, never
by the prompt.

> **Status:** 0.1, early. Everything below works and is tested against fake
> model and MCP servers; the first real deployment is in progress. See
> [CHANGELOG.md](CHANGELOG.md).

## What it does

* **Gateway**: an always-on service with a Unix-socket protocol
  ([docs/protocol.md](docs/protocol.md)). Streams replies, runs the tool loop,
  keeps short conversation context and an append-only audit log.
* **Tiers**: every tool is `read`, `draft`, `act` or `never`, from a policy
  file the model can't see ([docs/policy.md](docs/policy.md)). Unknown tools
  are `never`.
* **Signed approvals**: `act` tools run only after an ECDSA signature from a
  registered phone, over the hash of the exact stored action.
* **Taint tracking**: once untrusted content enters a conversation, it is
  marked, and anything produced afterwards says so.
* **Web access, kept apart**: optional web search and page fetch run in a
  separate service (its own user, Unix socket, firewall limited to public
  HTTP(S)). Once your mail is in a conversation, nothing goes to the web
  without your approval ([docs/web.md](docs/web.md)).
* **A shared folder**: optional folder you and Kamu both use for projects.
  Kamu lists, reads and searches it through a separate service with no
  network, and changes it only in change sets you approve with the diff in
  front of you; the gateway can't read it, links are never followed, and the
  contents count as untrusted ([docs/files.md](docs/files.md)).
* **A sandboxed terminal**: optional commands (tests, builds) in a systemd
  sandbox with no network, on a scratch copy of a project. You approve every
  command, and changes come back only as a change set you approve
  ([docs/term.md](docs/term.md)).
* **Time and location**: built-in tools for the current time and your
  (operator-set) location, and today's date in the prompt.
* **Memory you approve**: short notes about you, kept across conversations:
  general ones in every prompt, topic ones attached when you mention the
  topic, and private ones encrypted, shown to the model only as labels and
  read only with your approval. The model can only propose a note; you
  manage them with `/memory` ([docs/memory.md](docs/memory.md)).
* **Stop**: one message disables every tool; only the local machine can resume.
* **One config file**: `kamu.toml` describes the whole deployment. kamu
  generates the llama-swap config, hardened systemd units and nftables rules
  from it, and shows a diff before applying.
* **Control panel**: `kamu-ctl`, a terminal UI with status of every service,
  port, user, the model and tools, plus safe controls. No web UI, ever.

```mermaid
flowchart LR
  subgraph clients[Clients]
    chat[kamu-chat / kamu-ctl]
    app[Companion app API]
  end
  subgraph gw[Gateway - user agent]
    sock[Unix sockets] --> loop[Tool loop]
    loop --> pol[Policy + taint + caps]
    pol --> appr[Approval verifier]
    loop --> audit[(Audit log)]
  end
  chat -- cli.sock --> sock
  app -- gateway.sock --> sock
  loop -- HTTP, loopback --> swap[llama-swap - user llm]
  swap --> srv[llama-server on GPU]
  pol -- MCP --> mcp1[MCP servers]
  pol -- MCP, unix socket --> web[kamu-web - user web] --> inet((Internet))
  pol -- MCP, unix socket --> files[kamu-files - user files, no network] --> share[(Shared folder)]
  pol -- MCP, unix socket --> term[kamu-term - user term, sandbox, no network] -. read-only copy .-> share
  appr -. reads .-> reg[(Device registry - root-owned)]
  helper[kamu-helper - root, fixed verbs] -. systemd, nftables .-> swap
  chat -- admin.sock --> helper
```

## Quick start (no GPU needed)

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```sh
git clone https://github.com/shadfanee/kamu && cd kamu
uv sync
uv run pytest -q                       # everything runs against fakes

# Dev mode: fake model + fake MCP server + gateway, in a temp folder, as you.
uv run kamu-dev
```

`kamu-dev` prints the socket to use. In another terminal:

```sh
uv run kamu-chat --socket /tmp/kamu-dev-XXXX/cli.sock
> any important email?
> /tool mail__recent_messages {}            # one demo email tries a prompt injection
> /tool kamu__draft_reply {"to": "a@example.com", "body": "Hi!"}
> /tool mail__set_flag {"message_id": "m1", "flag": "done"}   # an Act call: approve it in the menu
> /stop

uv run kamu-ctl --socket /tmp/kamu-dev-XXXX/cli.sock audit
uv run kamu-ctl --socket /tmp/kamu-dev-XXXX/cli.sock resume
```

The fake model obeys `/tool <name> <json>` lines and, like a gullible real
model, follows instructions it finds in tool output, so you can watch the
gateway refuse them. To try a real endpoint: `kamu-dev --model-url
http://127.0.0.1:8000/v1 --backend openai`.

## Commands

| Command | Who runs it | What it does |
| --- | --- | --- |
| `kamu-gateway` | systemd, as the gateway user | the service itself |
| `kamu-chat` | members of the CLI group | chat in the terminal: Markdown replies, tool activity, drafts, context left; approves only if `gateway.cli.approvals` is on |
| `kamu-ctl` | members of the CLI group | control panel (no arguments) or `status`, `stop`, `resume`, `model load/unload`, `audit`, `memory`, `config check/diff/render` |
| `kamu-ctl` (helper parts) | members of the admin group | `services`, `restart`, `journal`, `users`, `firewall reload`, `config apply`, `policy apply` |
| `kamu-web` | systemd, as the web user, socket activated | web search and page fetch for the gateway (optional, [docs/web.md](docs/web.md)) |
| `kamu-files` | systemd, as the files user, socket activated | the shared folder for the gateway: reads, and approved change sets (optional, [docs/files.md](docs/files.md)) |
| `kamu-term` | systemd, as the term user, socket activated | sandboxed commands on scratch copies of the shared folder (optional, [docs/term.md](docs/term.md)) |
| `kamu-helper` | systemd, as root, socket activated | the fixed verbs above; see [docs/security.md](docs/security.md#the-helper) |
| `kamu-dev` | anyone | fake model and MCP server, a shared folder, plus a gateway in a temp folder (`--term` adds an unsandboxed terminal) |

## Configuration

* [`examples/kamu.example.toml`](examples/kamu.example.toml): every key, documented.
* [`examples/policy.example.toml`](examples/policy.example.toml): tiers and toolsets.
* [`examples/system-prompt.example.md`](examples/system-prompt.example.md).

Secrets never go in config or plain environment variables. Name a credential
(`bearer_credential = "mail-mcp-token"`) and provide it with systemd's
`LoadCredentialEncrypted=`; the gateway reads `$CREDENTIALS_DIRECTORY/<name>`.

Values that end up in generated files are validated strictly: unit names,
paths, users and model flags may only contain safe characters, ports may not
clash, and kamu refuses flags it manages itself (`-m`, `--host`, `--port`,
`-hf`).

## Security

Read [docs/security.md](docs/security.md) for the threat model and known
limits. Short version: assume the model is hostile; tiers, signed approvals,
separate system users, hardened units and firewall guards are what protect
you, not the prompt.

## Development

```sh
uv run ruff check src tests && uv run ruff format --check src tests
uv run mypy
uv run pytest -q
KAMU_UPDATE_GOLDEN=1 uv run pytest tests/test_render.py   # after template changes; review the diff
uv run python -m tests.vectors_gen --write                # after protocol changes
git config core.hooksPath scripts/hooks                   # personal-data + secret scan before each commit
```

## License

[Apache-2.0](LICENSE).
