# The shared folder

A folder you and Kamu both use, so you can work on projects together. You
edit files there as usual; Kamu can list, read and search them. For now Kamu
only reads. Writing, with your approval of every change, comes next.

## Pieces

```mermaid
flowchart LR
  you[You] -- your editor, ~/kamu-share link --> share[(/srv/kamu-share<br/>group kamu-share)]
  gw[Gateway - user agent<br/>no access to the folder] -- MCP over a Unix socket --> files[kamu-files - user files<br/>no network]
  files -- reads, through the group --> share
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
* It runs as **its own system user** (`files`), whose only access to the
  folder is the **share group** (`kamu-share`). You are in that group too.
* The gateway talks to it over a **Unix socket** (`/run/kamu-files/files.sock`,
  mode 0660, group = the gateway user). **The gateway itself can't read the
  folder**: its unit makes the folder inaccessible.

## Locks

1. **systemd:** kamu-files has no network at all (`PrivateNetwork=yes`,
   `IPAddressDeny=any`, Unix sockets only). It can't see home folders or
   kamu's config, state, credentials and sockets. The whole system is
   read-only to it, the shared folder included. The firewall also rejects any
   connection by the `files` user.
2. **Unix permissions:** the `files` user owns nothing in the folder and
   reaches it only through the group.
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
* **Read only.** The policy check refuses `files.*` tools at any tier but
  `read` or `never` for now.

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
`files.info` at tier `read` (see `examples/policy.example.toml`).

## Limits that remain

* **Anything in the folder, Kamu can read.** Keep secrets (keys, `.env`
  files, passwords) out of it.
* **Big projects use a lot of context.** Reads come in parts, and
  auto-compact summarises older turns, but a small model still loses detail
  in long sessions.
