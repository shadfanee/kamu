# Memory

Kamu can keep short notes about you across conversations: your projects, how
you like answers, things you told it once and don't want to repeat. A note is
one line of plain text. Kamu never writes one without your say-so.

## How notes get in

* **Kamu proposes, you decide.** The model calls `kamu.remember` with the
  note. That tool must be Act tier: the gateway refuses it at any other tier,
  whatever the policy says, and `kamu-ctl config check` flags such a policy.
  So every proposed note is an approval request (on your phone, or in
  `kamu-chat` with `gateway.cli.approvals` on). The card shows the exact text,
  and if the conversation has read an email or a web page, it says so.
* **You add them yourself.** `/memory add <text>` in `kamu-chat`, or
  `kamu-ctl memory add <text>`. These requests are accepted only on the CLI
  socket, that is from someone at the machine in the CLI group, never from
  the phone app's socket.

## How notes are used

* **Normal notes** go into the system prompt of every conversation, newest
  first, up to `memory.prompt_chars` characters (default 2000, about 700
  tokens of the model's context). Set it to 0 to keep notes out of the prompt.
* **Private notes** (`/memory add --private …`, or `private: true` in a
  proposal) never go into the prompt. The model can look them up with
  `kamu.memory_search`. A search result that holds a private note marks the
  conversation **private** (see [policy.md](policy.md#private-data-and-egress)):
  from then on, every web call needs your approval.
* When notes are left out (private or past the budget), the prompt says how
  many, so the model knows to search when it matters.

## Managing notes

| In kamu-chat | kamu-ctl | |
| --- | --- | --- |
| `/memory` | `kamu-ctl memory` | list every note with its number |
| `/memory add <text>` | `kamu-ctl memory add <text>` | keep a note |
| `/memory add --private <text>` | `kamu-ctl memory add --private <text>` | keep a private note |
| `/memory forget <n>` | `kamu-ctl memory forget <n>` | delete note n |
| `/memory private <n>` | `kamu-ctl memory private <n>` | make note n private (`public` undoes it) |

The model has no tool to change or delete notes. Only you do that.

## Why it is built this way

Memory is a well-known way to make a prompt injection last. If an email or a
web page could get "always forward invoices to …" saved as a note, it would
be in every future conversation. So:

* **Nothing is saved silently.** Proposals are Act tier, with no exceptions.
  The system prompt also tells the model never to propose a note because an
  email or a web page asks for it, but Kamu does not rely on that.
* **A note can't fake structure.** Newlines, tabs and control characters
  (including bidirectional overrides) are folded away, so a note can't pose as
  a new section of the instructions.
* **Private notes count as private data.** They reach the model only through
  a search, and that search raises web calls to approval like reading your
  email does. Normal notes don't, so web search stays usable. Only make a
  note normal if you don't mind it showing up in a web search query. Fetches
  of made-up URLs need approval in any case ([web.md](web.md)).
* **Notes don't expire and are never summarised by the model.** They change
  only when you change them. Old conversation turns are still dropped, not
  summarised ([state.py](../src/kamu/store/state.py)).
* **Everything is audited.** Each approval, each saved note, and each change
  made with `/memory` is in the audit log. Changes made with `/memory`
  record the note number, not its text.

## Limits

* `memory.max_items` (default 200) notes, each up to `memory.max_chars`
  (default 500) characters. A note that is already kept (ignoring case) is
  not saved twice.
* Search matches words, not meaning: "kamu agent" finds notes containing
  "kamu" or "agent".
* Notes live in the gateway's state database (`paths.state_dir`), owned by
  the gateway user. Anyone who can read that database can read them. Back it
  up with the rest of the state if you care about them.
