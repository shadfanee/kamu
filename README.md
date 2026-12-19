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

> **Status:** early (0.1 in development). The config schema, renderer,
> protocol and approval verification are done; the gateway, permission engine
> and control panel are in progress. See [CHANGELOG.md](CHANGELOG.md).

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

# A fake model and a fake MCP server:
uv run kamu-fake-model --lifecycle &   # OpenAI-compatible, mimics llama-swap
uv run kamu-fake-mcp &                 # demo mailbox tools
```

Dev mode for the gateway and `kamu-chat` arrive with the gateway milestone.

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
