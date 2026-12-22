# The shared folder

A folder you and Kamu both use, so you can work on projects together. You
edit files there as usual; Kamu can list, read and search them, and, with
`files.write`, change them in change sets that you approve one by one.

## Pieces

```mermaid
flowchart LR
  you[You] -- your editor, ~/kamu-share link --> share[(/srv/kamu-share<br/>group kamu-share)]
  gw[Gateway - user agent<br/>no access to the folder] -- MCP over a Unix socket --> files[kamu-files - user files<br/>no network]
  files -- reads, and approved change sets, through the group --> share
```

* **kamu-files** is a small MCP server with four tools:
  * `files.list`: a folder's contents, optionally with subfolders and a name
    pattern (`*.py`). Big folders like `.git` and `node_modules` are named in
    a recursive listing but not entered.
  * `files.read`: one text file. Long files come in parts of about
    `files.read_max_chars`; the answer says where to go on.
  * `files.search`: plain-text search across files, answering
    `path:line: text`.
  * `files.info`: kind, size, date and line count of one file or folder.
  * `files.apply_changes` (with `files.write`): a change set, see below.
* It runs as **its own system user** (`files`), whose only access to the
  folder is the **share group** (`kamu-share`). You are in that group too.
* The gateway talks to it over a **Unix socket** (`/run/kamu-files/files.sock`,
  mode 0660, group = the gateway user). **The gateway itself can't read the
  folder**: its unit makes the folder inaccessible.

## Locks

1. **systemd:** kamu-files has no network at all (`PrivateNetwork=yes`,
   `IPAddressDeny=any`, Unix sockets only). It can't see home folders or
   kamu's config, state, credentials and sockets. The whole system is
   read-only to it; the shared folder is too, unless `files.write` is on. The
   firewall also rejects any connection by the `files` user.
2. **Unix permissions:** the `files` user reaches the folder only through the
   group, and owns only the files it wrote in change sets.
3. **In the code:** every path is relative to the folder and is opened one
   component at a time from a folder handle, never following a link
   (`O_NOFOLLOW` at every step). So `..`, absolute paths and symbolic links
   can't lead outside, including a link in a cloned repository or one swapped
   in while a call runs. Links are listed as links and never followed. Only
   regular files are read: pipes and devices are refused without blocking.
   Only UTF-8 text is passed on, up to `files.read_max_bytes` per file.

## Rules in the gateway

* **The folder's contents are untrusted.** They may come from cloned
  repositories, downloads or web pages. Output is wrapped in
  `<untrusted_files.*>` tags and marks the conversation as having read
  untrusted content, so drafts and approvals after that carry the warning.
* **Private, if you choose.** If you keep personal documents in the folder,
  mark the tools `private = true` in the policy. Web calls in a conversation
  that read the folder then ask first, as after reading email.
* **Reading is free, changing is approved.** The policy check wants the
  reading tools at `read` (or `never`) and `files.apply_changes` at `act`;
  the gateway refuses `files.apply_changes` at any other tier, whatever the
  policy says.

## Change sets

With `files.write = true`, the model changes files with
`files.apply_changes`: a list of up to `files.max_changes` changes, applied
together or not at all.

| Op | Arguments | What happens |
| --- | --- | --- |
| `create` | `path`, `content` | a new file; missing folders on the way are made |
| `edit` | `path`, `old_text`, `new_text` | `old_text` must appear exactly once in the file and is replaced |
| `move` | `path`, `to` | rename or move a file or folder; `to` must not exist |
| `mkdir` | `path` | a new folder |
| `delete` | `path` | the file or folder goes to the trash |

**How a set is approved:**

1. The model asks for a set. Before you see anything, the gateway has
   kamu-files **check** it against the folder as it is now. If it can't apply
   (an `old_text` that isn't in the file, a path that exists already), the
   model gets the reason and you aren't asked.
2. Otherwise you get **one approval card with the diff** of the whole set:
   new files in full, edits as a unified diff, moves and deletes by name. Files
   that can run code when you build, test or commit (Makefiles, scripts, CI
   workflows, `package.json`, `pyproject.toml`, ...) are flagged.
3. When you approve, kamu-files **checks again** and applies every change, or
   none: if one step fails, the steps before it are undone. If you edited a
   file meanwhile so that an `old_text` no longer matches, nothing changes.

**Never:**

* Running anything. There is no shell; files Kamu writes are never
  executable, and an edited script loses its execute bit.
* Writing where code runs on your side without being asked: inside `.git/`,
  `.hg/`, `.svn/`, `.vscode/`, `.idea/`, `.direnv/`, to `.envrc`, or
  `.desktop` launchers. Those are refused for every op.
* Following links, or writing outside the folder. New files are written with
  `O_EXCL` and put in place with `link()`, so nothing that appeared meanwhile
  is overwritten.

**Undo:** every set that edits or deletes keeps the earlier versions in
`.kamu-trash/<date>-<id>/files/` with a `manifest.txt` (operations and
SHA-256 fingerprints before and after), for `files.trash_days`. Kamu can't
see or change the trash; you restore from it by hand. kamu-files also logs
each applied change (path and fingerprints, never contents) to the journal,
and the gateway's audit log has the approved arguments.

**Ownership:** files Kamu writes belong to the `files` user and the share
group, mode 0660, so you (in the group) can read and change them. An edited
file is replaced by a new one with the same permissions minus execute.

**Limits:** `files.write_max_bytes` per file, `files.max_changes` per set, and
`files.max_total_bytes` for the whole folder. One set's arguments are at most
64 KB, so larger files are written over several sets.

## Setting it up

kamu never creates users or folders; a deployment's install scripts do. On a
typical machine:

```sh
sudo groupadd --system kamu-share
sudo useradd --system --no-create-home --shell /usr/sbin/nologin --user-group files
sudo usermod -aG kamu-share files
sudo usermod -aG kamu-share "$USER"          # log in again to pick it up
sudo install -d -o "$USER" -g kamu-share -m 2770 /srv/kamu-share
sudo setfacl -d -m g:kamu-share:rwX /srv/kamu-share   # new files stay group-readable
ln -s /srv/kamu-share ~/kamu-share
```

Then in `kamu.toml`:

```toml
[files]
enabled = true
root = "/srv/kamu-share"
```

and in the policy, `files.list`, `files.read`, `files.search` and
`files.info` at tier `read`, plus `files.apply_changes` at `act` if you set
`write = true` (see `examples/policy.example.toml`).

## Limits that remain

* **Anything in the folder, Kamu can read.** Keep secrets (keys, `.env`
  files, passwords) out of it.
* **Code Kamu writes is code you'll run.** The diff on the card and your own
  review are the real protection, especially in a conversation that read a
  web page or an email (the card says so).
* **Big projects use a lot of context.** Reads come in parts, and
  auto-compact summarises older turns, but a small model still loses detail
  in long sessions.
