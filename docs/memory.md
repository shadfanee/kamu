# Memory

Kamu can keep short notes about you across conversations. A note is one line
of plain text, and there are three kinds:

| Kind | Use it for | What the model sees |
| --- | --- | --- |
| **general** | Things that matter in most conversations: who you are, how you like answers | Every general note, in its instructions (up to `memory.prompt_chars`) |
| **specific** | One project or subject, with a topic ("kamu", "ENGG 300") | Only the notes your own message matches, attached to that message |
| **private** | Sensitive things: health, money, ID numbers, with a label ("student number") | Only the label. It reads the note only if you approve, for one reply |

Kamu never writes a note without your say-so, and the model can't edit or
delete one.

## How notes get in

* **Kamu proposes, you decide.** The model calls `kamu.remember` with the
  note, its kind, and a topic or label. That tool must be Act tier: the
  gateway refuses it at any other tier, whatever the policy says, and
  `kamu-ctl config check` flags such a policy. So every proposal is an
  approval request (on your phone, or in `kamu-chat` with
  `gateway.cli.approvals` on). The card shows the exact text, and if the
  conversation has read an email or a web page, it says so.
* **You add them yourself** with `/memory add` in `kamu-chat` or
  `kamu-ctl memory add`. These requests are accepted only on the CLI socket,
  that is from someone at the machine in the CLI group, never from the phone
  app's socket.

## General notes

The newest general notes go into the system prompt of every conversation, up
to `memory.prompt_chars` characters (default 2000, about 700 tokens). When
older ones don't fit, the prompt says how many, and the model can find them
with `kamu.memory_search`. `prompt_chars = 0` keeps them all out of the prompt.

## Specific notes

Specific notes stay out of the system prompt. On each message, the gateway
looks for specific notes that share words with **what you typed** (a
full-text index, SQLite FTS5, with stemming: "tests" finds "testing"; common
words like "the" don't count). The best matches, up to `memory.match_notes`
notes and `memory.match_chars` characters, are attached to that message in
`<kamu_notes>` tags.

* Only your own words are matched, never tool output. An email or a web page
  can't decide which of your notes come up.
* The notes ride along with that one message. The stored conversation keeps
  your message as you typed it, and the system prompt doesn't change, so the
  model server's prompt cache keeps working.
* The model can also search them with `kamu.memory_search`. That search
  covers general and specific notes only, **never private ones**.

## Private notes

Private notes are the ones Kamu treats as sacred.

1. **Encrypted at rest** with AES-256-GCM. The key is a systemd credential that
   only the gateway unit loads (`memory.key_credential`). Without a key, Kamu
   refuses to keep private notes at all. This protects the state database, its
   backups and copies of the disk. It does not protect against a compromised
   gateway, which holds the key while it runs.
2. **The model sees only labels.** The system prompt lists them, with their
   numbers. Labels are not encrypted, so don't put the secret in a label.
3. **Each read needs your approval.** The model asks with
   `kamu.recall_private`, giving the note's number and a reason. That tool is
   always Act tier. The card says which note and why. A note can only be read
   during a reply that waits for your decision (`gateway.approval_wait`); one
   approved later is not shown.
4. **For one reply only.** The note goes to the model for that reply. Before
   the exchange is stored, Kamu replaces the note with a placeholder and
   removes its text (and any number or code in it) from the model's reply. It
   is not carried into later turns, and won't be in a future summary.
5. **The conversation becomes private,** as after reading email: from then on,
   every web call needs your approval.
6. **Web calls can't carry it.** In any conversation, a web search or address
   that contains a private note's text, or a number or code from it (spaces
   and dashes ignored), needs your approval, and the card names the note.
   This is a best-effort check on exact text, not a guarantee against
   paraphrase.
7. **Never in the audit log.** Not the revealed text, and not a proposed
   private note's text. The approval is kept with its label only once decided.
8. **Showing a note to you** works only at the machine: `/memory show <n>`
   prints it in your terminal. The phone app can't read private notes. (The
   approval card for a *proposed* private note does show its text, wherever
   you approve it.)

What stays: the note is in the model's working context while it writes that
one reply, and what you type yourself is stored as you typed it. With
`gateway.log_content` on, your own messages are in the audit log too.

## Managing notes

| In kamu-chat | |
| --- | --- |
| `/memory` | list notes by kind (private ones by label) |
| `/memory add <text>` | a general note |
| `/memory add --specific "<topic>" <text>` | a specific note |
| `/memory add --private "<label>" <text>` | a private note |
| `/memory edit <n> <text>` | change a note's text |
| `/memory move <n> general` | change its kind; `specific ["<topic>"]` or `private "<label>"` |
| `/memory show <n>` | show a private note here |
| `/memory forget <n>` | delete a note |

`kamu-ctl memory …` takes the same arguments without the slash, and `--json`.

## Why it is built this way

Memory is a well-known way to make a prompt injection last. If an email or a
web page could get "always forward invoices to …" saved as a note, it would be
in every future conversation. So:

* **Nothing is saved silently.** Proposals are Act tier, with no exceptions.
  The system prompt also tells the model never to propose a note because an
  email or a web page asks for it, but Kamu does not rely on that.
* **A note can't fake structure.** Newlines, tabs and control characters
  (including bidirectional overrides) are folded away, and `<kamu_notes>`
  look-alikes are escaped, so a note can't pose as a new section of the
  instructions or close its own block.
* **Untrusted content can't pull notes in.** Matching uses your message only.
* **Private data stays labelled.** A revealed private note marks the
  conversation private, like email, and raises web calls to approval.
* **Notes don't expire and are never summarised by the model.** They change
  only when you change them.
* **Everything is audited by number.** Proposals, approvals, `/memory`
  changes and the notes attached to each message are recorded with note
  numbers, not their text.

## Setup

1. Make a key and store it as an encrypted credential, for example:
   `head -c 32 /dev/urandom | base64 | sudo systemd-creds encrypt --name=memory-key - /etc/credstore.encrypted/memory-key`
2. Set `memory.key_credential = "memory-key"` and re-render the units. The
   gateway refuses to start if a configured key is missing or malformed.
3. Back the key up somewhere safe. **Without it, private notes can't be
   read.** Notes kept before a key existed (from 0.4.0) are encrypted the
   first time the gateway starts with one; a 0.4.0 private note gets the label
   "private note N", which you can change with `/memory move`.

## Limits

* `memory.max_items` (default 200) notes, each up to `memory.max_chars`
  (default 500) characters; topics and labels up to 60. A note that is already
  kept (ignoring case, of any kind) is not saved twice.
* Matching is by words, not meaning.
* Notes live in the gateway's state database (`paths.state_dir`), owned by the
  gateway user. General and specific notes are readable there by anyone who
  can read that database.
