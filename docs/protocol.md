# Kamu socket protocol

Version 1. This document is normative for the gateway and for any client (the
companion app's API, `kamu-chat`, `kamu-ctl`). Signing test vectors are in
[`test-vectors.json`](test-vectors.json).

## Transport

* Unix stream sockets. Two of them:
  * the **main socket** (`gateway.socket`), group `users.app_group`, mode 0660,
    used by the companion app's API;
  * the optional **CLI socket** (`gateway.cli.path`), group `users.cli_group`,
    mode 0660, used by `kamu-chat` and `kamu-ctl`.
  Both speak the same protocol. Socket permissions decide who may connect; the
  gateway decides what each socket may do (see [Message permissions](#message-permissions)).
* Newline-delimited JSON: one UTF-8 JSON object per line, ending with `\n`.
  A line may be at most 1 MiB. A longer line gets `error {code: "too_large"}`
  and the connection is closed.
* Every message has a `type` field. **Receivers ignore fields they don't
  know.** Senders always include required fields.
* Clients may connect, disconnect and reconnect at any time, and several
  clients may be connected at once. The gateway never blocks on a slow
  client: if a client can't keep up, the gateway drops that connection.
* On connect, the gateway sends a `status` message.

## Identifiers

`conversation_id`, `message_id`, `device_id` and `approval_id` match
`^[A-Za-z0-9_.:-]{1,128}$`. Clients choose `conversation_id` and `message_id`
(a UUID is fine). The gateway chooses `approval_id`. `device_id` for the CLI
socket is any label, conventionally `cli`.

## Client → Kamu

### `user_message`

```json
{"type": "user_message", "conversation_id": "c-7f3a", "message_id": "m-0001", "device_id": "phone-1", "text": "Anything important in my email today?"}
```

Starts a reply. `text` is 1 to 100 000 characters. One reply per
conversation runs at a time; a second `user_message` for a conversation with a
reply in progress gets `error {code: "busy", message_id}`.

### `approval_decision`

```json
{"type": "approval_decision", "approval_id": "apr_01HZX3T5Q9", "device_id": "phone-1", "decision": "approve", "action_hash": "6b22757e04cae3807cf7a9a71f7d08bf1106f1f7f4fb8e47ec35dbde7155382a", "timestamp": 1767225600, "signature": "<base64 of the 64-byte r||s>"}
```

Answers an Act-tier `approval_request`. See [Signed approvals](#signed-approvals).
`decision` is `approve` or `deny`. `timestamp` is Unix seconds (integer).
Never sent for drafts.

### `stop`

```json
{"type": "stop", "device_id": "phone-1"}
```

Disables every tool at once and cancels tool calls in flight. Persists across
restarts. Chat keeps working without tools. Followed by `status` (with
`tools.stopped: true`) and `notify {kind: "stopped"}` to every client.

### `status_request`

```json
{"type": "status_request"}
```

Answered with `status`.

### `model_load` / `model_unload`

```json
{"type": "model_load", "device_id": "phone-1"}
{"type": "model_unload", "device_id": "phone-1"}
```

Warm up the model now, or unload it now (freeing GPU memory). Answered with
`status` as the model state changes. Backends that can't do this answer
`error {code: "unsupported"}`. Unloading while a reply is streaming cancels
that reply.

### `system_request`

```json
{"type": "system_request"}
```

Answered with `system`.

### `cancel`

```json
{"type": "cancel", "message_id": "m-0001"}
```

Cancels a reply in progress (for example Ctrl-C in `kamu-chat`). The reply
ends with `error {code: "cancelled", message_id}`.

### `resume` (CLI socket only)

```json
{"type": "resume"}
```

Turns tools back on after `stop`. Followed by `status` and
`notify {kind: "resumed"}`. On the main socket it gets
`error {code: "forbidden"}`: **the app can stop but never resume.**

### `audit_request` (CLI socket only)

```json
{"type": "audit_request", "since": 1767225600, "limit": 50}
```

Answered with `audit`. `since` (Unix seconds) is optional; `limit` is 1-1000,
default 50.

### `local_approval` (CLI socket only, off by default)

```json
{"type": "local_approval", "approval_id": "apr_01HZX3T5Q9", "decision": "approve", "action_hash": "6b22757e…"}
```

An Act decision made at the machine, by a member of `users.cli_group`. It is
accepted only when `gateway.cli.approvals` is on; otherwise, and always on the
main socket, it gets `error {code: "forbidden"}`. The gateway runs the same
checks as for a signed decision (the approval exists, is Act, pending and not
expired, and `action_hash` matches the stored action), except the device and
signature, and records `device_id` `cli-uid-<uid>` in the audit log. Results
are the same as for `approval_decision`.

### `memory` (CLI socket only)

```json
{"type": "memory", "op": "add", "kind": "specific", "topic": "kamu", "text": "Uses uv and pytest."}
```

Lists or changes the notes Kamu keeps ([memory.md](memory.md)). `op` is one of:

* `list`
* `add`: `text`, optional `kind` (`general`, the default, `specific` or
  `private`), `topic` (specific) or `label` (private, required)
* `edit`: `id`, `text`
* `move`: `id`, `kind`, optional `topic` or `label`
* `forget`: `id`
* `show`: `id` of a private note; its text comes back in `revealed`

Answered with `memories`, or `error {code: "bad_request"}` with a `detail`
for the user (no such note, too long, too many notes, no key for private
notes). On the main socket it gets `error {code: "forbidden"}`.

### `compact` (CLI socket only)

```json
{"type": "compact", "conversation_id": "c-7f3a"}
```

Summarises the older part of a conversation now (`/compact` in kamu-chat),
keeping only the newest exchange as it was; it runs even with
`context.compact` off. On success every client gets
`notify {kind: "compacted", ref_id: conversation_id}`. Otherwise the answer is
`error {code: "bad_request"}` with a `detail` (nothing older to summarise, or
the summary could not be written), or `error {code: "busy"}` while a reply
to that conversation is running. On the main socket it gets
`error {code: "forbidden"}`.

### `context_request` (CLI socket only)

```json
{"type": "context_request", "conversation_id": "c-7f3a", "full": false}
```

Asks what the next request to the model will carry before the new message
(`/context` in kamu-chat). Answered with `context`:

```json
{"type": "context", "conversation_id": "c-7f3a", "used": 4210, "limit": 32768, "left_out": 0,
 "parts": [{"name": "instructions", "tokens": 1050}, {"name": "tools", "tokens": 2400, "count": 21},
           {"name": "user", "tokens": 120, "count": 3}]}
```

Part names: `instructions`, `summary`, `notes`, `date`, `tools`, `user`,
`assistant`, `tool`. Sizes are estimates. `left_out` counts stored messages
that no longer fit. With `full`, the first five have their `text`, and
`messages` holds the conversation as `{role, text}`, oldest first; if the
answer would pass the line limit, the oldest texts are left out. Private notes
appear as their labels only. Topic notes are not included: they are attached
to a message when it mentions their topic. On the main socket it gets
`error {code: "forbidden"}`.

## Kamu → client

### `session` (CLI socket only)

```json
{"type": "session", "version": "0.2.0", "model_id": "local-model", "context_limit": 32768, "context_window": 131072, "local_approvals": true}
```

Sent once on connect, right after the first `status`. `context_limit` is the
stored-context budget (`context.max_tokens`); `local_approvals` says whether
`local_approval` is accepted.

### `status`

```json
{
  "type": "status",
  "model": "asleep",
  "tools": {
    "stopped": false,
    "health": {"mail.list_accounts": "ok", "mail.recent_messages": "ok", "kamu.draft_reply": "ok"},
    "servers": {"mail": "ok"},
    "warnings": ["mail offers send_message, which the policy marks Never"]
  },
  "mail": {"state": "ok", "checked_at": 1767225600, "summary": [{"email": "user@example.com", "status": "ok"}]}
}
```

* `model`: `asleep` (not loaded), `waking` (loading), `ready`, or `unknown`
  (backend can't tell).
* `tools.health`: per qualified tool name offered by policy. `tools.servers`:
  per MCP server. Values: `ok`, `degraded`, `error`, `unknown`.
* `tools.warnings`: human-readable start-up and policy warnings.
* Extra keys: each MCP server with a `status_key` in `kamu.toml` adds an
  object under that key: `state`, `checked_at` (Unix seconds) and `summary`
  (the server's `status_tool` result, parsed as JSON when possible, lists cut
  to 20 items and strings to 200 characters; cached for
  `status_cache_seconds`). A deployment can name the key whatever its client
  expects.

Sent on connect, on every change (model state, Stop, server health) and in
reply to `status_request`. During a reply: when the model is asleep, the
gateway sends `status` with `model: "waking"` at once, then `model: "ready"`
when the first token arrives.

### `token`

```json
{"type": "token", "message_id": "m-0001", "text": "You have "}
```

A piece of the reply text, in order.

### `reasoning` (optional)

```json
{"type": "reasoning", "message_id": "m-0001", "text": "The user wants…"}
```

The model's reasoning. Only sent when `gateway.show_reasoning` is on. Never
stored in context.

### `tool`

```json
{"type": "tool", "message_id": "m-0001", "tool": "mail.recent_messages", "phase": "run", "args": "{}"}
```

Tool activity during a reply, sent only to the client that sent the message.
`phase` is `run` (about to run), `done` (finished; `ok` says how), `refused`
(`detail` says why), `draft` or `approval`. `args` is a JSON preview of the
model's arguments, at most 300 characters; treat it as untrusted text.

### `message_done`

```json
{"type": "message_done", "message_id": "m-0001", "conversation_id": "c-7f3a", "context": {"used": 1840, "limit": 32768}}
```

The reply is complete. `context` estimates the tokens of stored context the
next message in this conversation will carry (system prompt, tool list and
history); past `limit` the oldest exchanges are left out. If a cap or timeout stopped it, the reply text says so
(for example "I stopped after 8 tool calls.") and `message_done` still
follows.

### `approval_request`

Act tier:

```json
{
  "type": "approval_request",
  "approval_id": "apr_01HZX3T5Q9",
  "summary": "Flag message m1 as done",
  "action": {"tool": "mail.set_flag", "arguments": {"message_id": "m1", "flag": "done"}},
  "tier": "act",
  "expires_at": 1767225900,
  "conversation_id": "c-7f3a",
  "message_id": "m-0001",
  "tainted": true
}
```

Draft tier (read-only card; never answered):

```json
{
  "type": "approval_request",
  "approval_id": "drf_01HZX3V2K1",
  "summary": "Draft reply to teacher@example.edu",
  "action": {"tool": "kamu.draft_reply", "arguments": {"to": "teacher@example.edu", "subject": "Re: Homework 3", "body": "Thanks, I'll submit by Friday."}},
  "tier": "draft",
  "expires_at": 1767225900,
  "conversation_id": "c-7f3a",
  "message_id": "m-0001",
  "tainted": true
}
```

* `action` is exactly what will run: `tool` (qualified name) and
  `arguments`. Its hash is what the device signs.
* `expires_at`: Unix seconds, `gateway.approval_ttl` (default 300) after it
  was raised.
* `tainted: true` means untrusted content (an email body, a web page) was in
  the conversation when this was produced, so it may have been influenced by
  it. Show that to the user.
* Act requests are sent to every connected client, on both sockets (so a
  request started from the terminal can be approved on the phone, and the
  control panel can show what's waiting). A client that connects later gets
  every Act request that is still pending and unexpired, right after its
  first `status`. Filter by `conversation_id` if you only want your own.
  **There is no way to approve from the terminal.**
* Draft cards go to the client that sent the `user_message` and to every
  client on the main socket. They are not resent on reconnect.

An Act-tier call never holds the reply open. The model is told the action is
waiting for approval and finishes its reply. After a verified approval, the
gateway runs the stored action and sends
`notify {kind: "action_done" | "action_failed", ref_id: approval_id}`. After a
deny or expiry it sends `notify {kind: "action_denied" | "action_expired",
ref_id: approval_id}`, to every client. The outcome is added to the
conversation context.

### `notify`

```json
{"type": "notify", "kind": "stopped", "ref_id": null}
```

Kinds: `stopped`, `resumed`, `action_done`, `action_failed`, `action_denied`,
`action_expired`, `approval_rejected` (a decision failed verification;
`ref_id` is the approval id), `reply_ready` (a reply finished after its client
disconnected; `ref_id` is the message id), `config_warning`, `compacted`
(older messages of conversation `ref_id` were summarised).

### Context and compaction

When a reply leaves a conversation's stored context at `context.compact_at`
of the budget or more (default 80%), the gateway has the model summarise the
oldest exchanges, with no tools, keeping the newest `context.compact_keep` of
the budget (default 40%) as they were. The summary goes in the system prompt
from then on; the summarised turns stay stored until they expire but are no
longer sent. A message sent while a summary is being written waits for it. If
the summary fails, nothing changes and old turns are left out as before. A
summary of a conversation that read untrusted content is itself wrapped as
untrusted data, and stays so when later summaries fold it in. Each compaction
is audited (`compacted` or `compact_failed`; never the summary text).

### `error`

```json
{"type": "error", "code": "busy", "message_id": "m-0002"}
```

Codes: `bad_request`, `forbidden`, `too_large`, `busy`, `model_unavailable`,
`timeout`, `cancelled`, `unsupported`, `approval_rejected`, `internal`,
`context_full` (the conversation no longer fits the model's context; a summary
is started so that sending again works). An
`error` with a `message_id` ends that reply; no `message_done` follows. An
optional `detail` string may explain; it never contains secrets or message
content.

### `system`

```json
{
  "type": "system",
  "services": [{"unit": "kamu.service", "active": "active", "sub": "running", "since": 1767225000}],
  "ports": [{"port": 5790, "purpose": "llama-swap", "listening": true, "address": "127.0.0.1"}],
  "users": [{"name": "agent", "exists": true, "shell": "/usr/sbin/nologin", "groups": ["agent"], "drift": []}],
  "model_detail": {"id": "local-model", "state": "asleep", "ttl": 600, "flags": ["-ngl", "99"], "last_tokens_per_second": 41.7},
  "config_ok": true,
  "versions": {"kamu": "0.1.0"}
}
```

A read-only summary for the control panel. Fields inside each list item may
grow; clients ignore what they don't know. Never contains secrets.

### `audit` (CLI socket only)

```json
{"type": "audit", "events": [{"ts": 1767225600.12, "event": "tool_call", "conversation_id": "c-7f3a", "tool": "mail.recent_messages", "tier": "read", "decision": "allow", "outcome": "ok", "duration_ms": 182, "args_sha256": "…"}], "head": "9f2c…"}
```

`head` is the hash-chain head of the audit log.

### `memories` (CLI socket only)

```json
{"type": "memories", "op": "add", "notes": [{"id": 1, "kind": "general", "text": "Prefers short answers.", "source": "user", "created": 1767225600}, {"id": 2, "kind": "private", "label": "student number", "source": "kamu", "created": 1767225700}], "changed": 1}
```

Every note, oldest first, after a `memory` request. A private note has a
`label` and no `text`; a specific note may have a `topic`. `source` is `user`
(added with `memory`) or `kamu` (proposed with `kamu.remember` and approved).
`changed` is the note the request added or changed; with `op` `add`,
`detail: "already kept"` means an identical note existed. After `show`,
`revealed` holds the private note's text.

## Message ordering

For one `message_id`: zero or more `token` / `reasoning` / `approval_request`
messages, then exactly one `message_done` or `error`. `status` and `notify`
may arrive at any time.

If the client that sent a `user_message` disconnects, the reply still
completes and is stored in context, and `notify {kind: "reply_ready"}` is sent
to the main socket.

## Message permissions

| Message | Main socket | CLI socket |
| --- | --- | --- |
| `user_message`, `approval_decision`, `stop`, `status_request`, `model_load`, `model_unload`, `system_request`, `cancel` | yes | yes (but see below) |
| `resume`, `audit_request`, `memory`, `compact`, `context_request` | `forbidden` | yes |
| `local_approval` | `forbidden` | if `gateway.cli.approvals` is on, else `forbidden` |

`approval_decision` is accepted on both sockets but only counts if its
signature verifies against a registered device's approval key; `kamu-chat`
has no way to produce one. `local_approval` is the CLI socket's own way to
decide, and only when `gateway.cli.approvals` is on.

## Signed approvals

### Canonical JSON

`action_hash` is the lowercase hex SHA-256 of the canonical JSON encoding of
`action`, as UTF-8 bytes. Canonical JSON:

1. Values are objects, arrays, strings, integers, `true`, `false`, `null`.
   **Non-integer numbers are not allowed** (send them as strings).
2. Integers are in [-(2^53-1), 2^53-1], written in base 10, with a leading
   `-` for negatives, no leading zeros, no `+`, no fraction, no exponent.
3. Object keys are unique and sorted by Unicode code point (compare the keys
   as sequences of code points, not UTF-16 code units).
4. No whitespace outside strings.
5. In strings, only these are escaped: `"` as `\"`, `\` as `\\`, U+0008 as
   `\b`, U+0009 `\t`, U+000A `\n`, U+000C `\f`, U+000D `\r`, and any other
   U+0000 to U+001F as `\u00xx` with lowercase hex. Everything else,
   including `/`, U+007F and all non-ASCII characters, is written as is in
   UTF-8. Unpaired surrogates are not allowed.

This matches RFC 8785 (JCS) for every value allowed here, except that keys
are ordered by code point rather than by UTF-16 code unit. The two only
differ for keys mixing characters above U+FFFF with characters in
U+E000..U+FFFF.

### Keys

Each paired device has two P-256 keys in the device registry:

* `device_key` identifies the device to the companion app's API. **It is
  never accepted for approvals.**
* `approval_key` (on the phone, kept in the Secure Enclave behind Face ID)
  signs approvals and control requests.

Public keys are standard base64 (RFC 4648 section 4, with padding) of the
65-byte uncompressed X9.63 point `04 || X || Y`.

### Signature

The device signs the UTF-8 bytes of

```
approve|<approval_id>|<action_hash>|<decision>|<timestamp>
```

with ECDSA P-256 over SHA-256. The signature is standard base64 of the 64-byte
raw `r || s` (32 bytes each, big-endian). DER encoding is not accepted.

### What the gateway checks

In this order, rejecting on the first failure (`notify {kind:
"approval_rejected"}` plus `error {code: "approval_rejected"}` to the sender,
with the reason in `detail`):

1. The `approval_id` names a pending approval (`unknown_approval`).
2. It is Act tier; drafts can't be decided (`not_decidable`).
3. It isn't already decided (`already_decided`).
4. It hasn't expired (`expired`).
5. `decision` is `approve` or `deny` (`bad_decision`).
6. The device is in the registry (`unknown_device`) and not revoked
   (`revoked_device`).
7. `action_hash` equals the hash of the **stored** action (`hash_mismatch`).
8. `timestamp` is within `gateway.approval_clock_skew` seconds (default 120)
   of the gateway's clock and not after `expires_at`
   (`timestamp_out_of_window`).
9. The signature verifies with the device's `approval_key`
   (`bad_signature`).

Then the gateway marks the approval decided (so it can't be replayed) and, on
`approve`, runs exactly the stored action. It never runs anything the model
generates after the request was raised.

### Control requests (helper)

The privileged helper accepts a few signed requests from the companion app
(restart of the gateway or model unit). The device signs

```
control|<verb>|<target>|<timestamp>|<nonce>
```

with the same approval key and encoding. `nonce` matches
`^[A-Za-z0-9_-]{16,64}$` and is single-use; `timestamp` must be within
`helper.request_window` seconds.

## Contract test

`tests/test_contract.py` runs a scripted conversation against the gateway
with the fake model and fake MCP server. The companion app runs the same
script against its mock gateway. The script lives in
[`contract-script.json`](contract-script.json).
