# Policy: tiers, allowlists and taint

The model can only **ask** for a tool call. The gateway decides, every time,
using a policy file the model can't see and the gateway can't write. Nothing
here relies on the model behaving: Kamu is meant to be safe with a model that
has no refusals and falls for every prompt injection.

## The policy file

`paths.policy` in `kamu.toml` (example: [`examples/policy.example.toml`](../examples/policy.example.toml)).
Install it root-owned, readable by the gateway user (for example
`root:agent 0640`).

```toml
version = 1

[tools."mail.list_accounts"]
tier = "read"

[tools."mail.recent_messages"]
tier = "read"
max_result_chars = 8000

[tools."kamu.draft_reply"]
tier = "draft"

[tools."mail.send_message"]
tier = "never"

[toolsets]
default = ["mail.list_accounts", "mail.recent_messages", "kamu.draft_reply"]
```

Tool names are qualified: `<server>.<tool>`, where `<server>` is the `name`
of an `[[mcp]]` entry in `kamu.toml`, or `kamu.<tool>` for built-in tools. The
model sees them as `<server>__<tool>` (for example `mail__list_accounts`)
because function names can't contain dots.

## Tiers

| Tier | What happens |
| --- | --- |
| `read` | Runs on its own. Logged. |
| `draft` | Built-in tools that only return text. The text goes to the user as a read-only card (`approval_request` with `tier: "draft"`). Nothing leaves the machine. |
| `act` | Never runs from the model's request alone. The gateway stores the exact call and sends an `approval_request`; it runs only after a signed approval from a registered device's approval key (or, if `gateway.cli.approvals` is on, a decision in `kamu-chat` on the machine), within `gateway.approval_ttl` (default 5 minutes). |
| `never` | Not offered to the model and refused if called. Can't be unlocked at runtime. |

## Allowlist, not denylist

* **A tool with no policy entry is Never.** If an MCP server adds a new tool
  tomorrow, the model doesn't get it until you add a line.
* Tools a server lists that aren't in the policy are dropped and logged once.
  Calls to them are refused even if the model invents the name.
* List dangerous tools explicitly as `never`. Kamu then **warns** at start-up
  (in the log and in `status.tools.warnings`) whenever a server offers a tool
  the policy marks Never, so you notice a second lock is open.

## Toolsets

A toolset decides which tools are offered for a request. `kamu.toml` names
one for the main socket (`gateway.toolset`) and one for the CLI socket
(`gateway.cli_toolset`). Without a `[toolsets]` table, `default` is every
non-Never tool in the policy.

Toolsets are deliberately static. Choosing tools by keywords in the message
would let the message (which may quote an email) decide what the model gets.
Keep toolsets small: fewer tools means fewer ways for a confused model to do
the wrong thing, and a shorter prompt.

## Taint

Output from an MCP server is **untrusted** unless its `[[mcp]]` entry sets
`untrusted = false`. Once untrusted output enters a conversation, the
conversation is **tainted**, and stays tainted even after those turns drop out
of context.

In a tainted conversation:

* every Act call needs approval, with no exceptions (there are no
  auto-approved Act calls in v0.1 anyway, but future rules can't bypass this);
* Draft cards carry `tainted: true` so the app can say "this may have been
  influenced by an email".

Untrusted content is wrapped before the model sees it:

```
<untrusted_mail.recent_messages>
…content, with any closing tag look-alikes escaped, truncated to max_result_chars…
</untrusted_mail.recent_messages>
```

This wrapping is defence in depth. It helps a well-behaved model; it does
nothing against a determined injection. The tiers are what protect you.

## Private data and egress

Two more labels decide when a Read tool needs approval after all:

* `private = true` on a tool that returns your personal data (mail, files).
  Its output marks the conversation **private**, and like taint that is sticky.
* `egress = true` on a tool whose arguments leave the machine (web search,
  page fetch). `url_argument` names the argument that holds a URL.

A Read-tier egress call runs on its own only if the conversation is not
private and, with `url_argument`, the URL came from the user's own message or
from an earlier egress result (exact match). Otherwise it becomes an approval
request, and the approval shows the exact arguments. Act-tier tools are not
affected: they always ask. Details and the reasoning are in [web.md](web.md).

Memory follows the same rules ([memory.md](memory.md)). `kamu.remember` and
`kamu.recall_private` must be Act tier; the gateway refuses them at any other
tier. A revealed private note marks the conversation private, and an egress
call whose arguments contain a private note's text (or a number or code from
it) needs approval in any conversation.

With `gateway.approval_wait` set, a reply waits that many seconds for the
decision and then goes on with the result. Otherwise the reply ends, and an
approved action's result is added to the conversation.

## Caps

* At most `gateway.max_tool_calls` (default 8) tool calls per request,
  including malformed and refused ones.
* `gateway.tool_timeout` per call and `gateway.request_timeout` per request.

When a cap is hit, Kamu stops and the reply says so.

## Stop

`stop` (from the app or `kamu-ctl stop`) disables every tool immediately and
cancels calls in flight. It persists across restarts. Only `kamu-ctl resume`,
run on the machine by someone in `users.cli_group`, turns tools back on.

## Adding a tool

1. Add or find the `[[mcp]]` entry in `kamu.toml`.
2. Add a `[tools."<server>.<tool>"]` line with a tier to the policy, and add
   it to a toolset if you use `[toolsets]`.
   Mark it `private = true` if it returns personal data, or `egress = true` if
   its arguments leave the machine.
3. `kamu-ctl config check`, then restart the gateway.
