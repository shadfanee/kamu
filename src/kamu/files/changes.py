"""Change sets: several file changes in the shared folder, approved and applied together.

A change set is a list of operations: ``create`` a file, ``edit`` one (exact
text replacement), ``move`` a file or folder, make a folder (``mkdir``), or
``delete`` (to the trash). ``check`` validates a set against the folder as it
is now and describes it as a diff, without changing anything; the gateway
puts that diff on the approval card. ``apply`` checks again, then applies
every change or none: if one step fails, the steps before it are undone.

Every edited or deleted file is kept in ``.kamu-trash/<set>/`` (with a
manifest of the set) for ``trash_days``. Files Kamu writes are never
executable, and nothing is written where it could run code on the user's
side without being asked (see ``rules.py``).
"""

from __future__ import annotations

import contextlib
import difflib
import hashlib
import logging
import os
import secrets
import shutil
import stat
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

from kamu.files.rules import runs_code, write_refusal
from kamu.files.share import _DIR_FLAGS, Share, ShareError, _size, decode_text, show, split_path

log = logging.getLogger("kamu.files")

TRASH = ".kamu-trash"
OPS = ("create", "edit", "replace", "move", "mkdir", "delete")
_HEX64 = frozenset("0123456789abcdef")
_WRITE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
PREVIEW_LINES = 400


@dataclass(frozen=True)
class WriteLimits:
    write_max_bytes: int = 512_000
    max_changes: int = 20
    max_total_bytes: int = 1_000_000_000
    trash_days: int = 30
    # A delete with base_sha256 reads the file to compare; larger files can't be checked.
    read_max_bytes_for_delete: int = 50_000_000


@dataclass
class Step:
    op: str
    parts: tuple[str, ...]
    to: tuple[str, ...] = ()
    content: bytes = b""
    before_sha: str | None = None
    lines: list[str] = field(default_factory=list)  # preview lines

    @property
    def shown(self) -> str:
        return show(self.parts)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _text(item: dict[str, Any], key: str) -> str:
    v = item.get(key)
    if v is None:
        raise ShareError(f"{item.get('op')}: '{key}' is missing")
    if not isinstance(v, str):
        raise ShareError(f"{item.get('op')}: '{key}' must be text")
    if "\x00" in v:
        raise ShareError(f"{item.get('op')}: '{key}' contains a NUL character")
    return v


def _base(item: dict[str, Any], *, required: bool) -> str | None:
    v = item.get("base_sha256")
    if v is None and not required:
        return None
    if not isinstance(v, str) or len(v) != 64 or not set(v) <= _HEX64:
        raise ShareError(f"{item.get('op')}: base_sha256 must be the file's SHA-256 as 64 lowercase hex digits")
    return v


def _target(path: Any) -> tuple[str, ...]:
    if not isinstance(path, str):
        raise ShareError("each change needs a 'path'")
    parts = split_path(path)
    if not parts:
        raise ShareError("the shared folder itself can't be changed; give a path inside it")
    why = write_refusal(parts)
    if why:
        raise ShareError(why)
    return parts


def _diff(path: str, old: str, new: str) -> list[str]:
    out = list(difflib.unified_diff(old.splitlines(), new.splitlines(), f"a/{path}", f"b/{path}", n=2, lineterm=""))
    return out[2:] if len(out) > 2 else out  # the ---/+++ header is in the step's title


class ChangeSets:
    def __init__(self, share: Share, limits: WriteLimits | None = None, clock: Callable[[], float] = time.time) -> None:
        self.share = share
        self.limits = limits or WriteLimits()
        self.clock = clock

    # ---- checking -----------------------------------------------------------

    def plan(self, changes: Any) -> list[Step]:
        lim = self.limits
        if not isinstance(changes, list) or not changes:
            raise ShareError("give a list of changes")
        if len(changes) > lim.max_changes:
            raise ShareError(f"at most {lim.max_changes} changes in one set; split it into several")
        steps: list[Step] = []
        for item in changes:
            if not isinstance(item, dict):
                raise ShareError("each change must be an object with 'op' and 'path'")
            op = item.get("op")
            if op not in OPS:
                raise ShareError(f"unknown op {op!r}; use one of {', '.join(OPS)}")
            steps.append(self._check(op, item))
        self._check_overlap(steps)
        added = sum(len(s.content) for s in steps if s.op in ("create", "edit", "replace"))
        if added and self._usage(lim.max_total_bytes) + added > lim.max_total_bytes:
            raise ShareError(f"the shared folder would grow past its {_size(lim.max_total_bytes)} limit")
        return steps

    def _check(self, op: str, item: dict[str, Any]) -> Step:
        parts = _target(item.get("path"))
        shown = show(parts)
        lim = self.limits
        if op == "create":
            text = _text(item, "content")
            data = text.encode("utf-8")
            if len(data) > lim.write_max_bytes:
                raise ShareError(f"create {shown}: more than the {_size(lim.write_max_bytes)} limit")
            self._must_not_exist(parts, f"create {shown}")
            n = len(text.splitlines())
            lines = [f"create {shown} ({n} line{'s' if n != 1 else ''})"]
            lines += [f"+{ln}" for ln in text.splitlines()]
            return Step(op, parts, content=data, lines=lines)
        if op == "edit":
            old = _text(item, "old_text")
            new = _text(item, "new_text")
            if not old:
                raise ShareError(f"edit {shown}: old_text is empty; give the exact text to replace")
            if old == new:
                raise ShareError(f"edit {shown}: old_text and new_text are the same")
            raw, current = self._current_text(parts, f"edit {shown}")
            count = current.count(old)
            if count == 0:
                raise ShareError(f"edit {shown}: old_text was not found; read the file again and copy the text exactly")
            if count > 1:
                raise ShareError(
                    f"edit {shown}: old_text appears {count} times; include more surrounding lines so it is unique"
                )
            updated = current.replace(old, new, 1)
            data = updated.encode("utf-8")
            if len(data) > lim.write_max_bytes:
                raise ShareError(f"edit {shown}: the file would be more than the {_size(lim.write_max_bytes)} limit")
            return Step(
                op, parts, content=data, before_sha=_sha(raw), lines=[f"edit {shown}", *_diff(shown, current, updated)]
            )
        if op == "replace":
            # A whole new content for a file that must still be exactly as it was
            # (base_sha256): how a terminal workspace's changes come back.
            text = _text(item, "content")
            base = _base(item, required=True)
            data = text.encode("utf-8")
            if len(data) > lim.write_max_bytes:
                raise ShareError(f"replace {shown}: more than the {_size(lim.write_max_bytes)} limit")
            with self.share._dir(parts[:-1]) as d:
                raw = self.share._read_bytes(d, parts[-1], shown, lim.write_max_bytes)
            if _sha(raw) != base:
                raise ShareError(f"replace {shown}: the file changed in the shared folder since it was copied")
            was = decode_text(raw)
            body = _diff(shown, was, text) if was is not None else ["(was not text; replaced in full)"]
            return Step(op, parts, content=data, before_sha=base, lines=[f"edit {shown}", *body])
        if op == "move":
            to = _target(item.get("to"))
            st = self._lstat(parts, f"move {shown}")
            if stat.S_ISLNK(st.st_mode) or not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
                raise ShareError(f"move {shown}: only files and folders can be moved")
            self._must_not_exist(to, f"move {shown} to {show(to)}")
            return Step(op, parts, to=to, lines=[f"move {shown} → {show(to)}"])
        if op == "mkdir":
            self._must_not_exist(parts, f"mkdir {shown}")
            return Step(op, parts, lines=[f"make folder {shown}/"])
        # delete
        st = self._lstat(parts, f"delete {shown}")
        guard = _base(item, required=False)
        if guard is not None:
            if not stat.S_ISREG(st.st_mode):
                raise ShareError(f"delete {shown}: base_sha256 is only for files")
            with self.share._dir(parts[:-1]) as d:
                raw = self.share._read_bytes(d, parts[-1], shown, lim.read_max_bytes_for_delete)
            if _sha(raw) != guard:
                raise ShareError(f"delete {shown}: the file changed in the shared folder since it was copied")
        if stat.S_ISDIR(st.st_mode):
            what = f"folder {shown}/ and everything in it"
        elif stat.S_ISREG(st.st_mode):
            what = f"{shown} ({_size(st.st_size)})"
        else:
            what = f"{shown} (link)" if stat.S_ISLNK(st.st_mode) else shown
        return Step(op, parts, lines=[f"delete {what}, to the trash"])

    @staticmethod
    def _check_overlap(steps: list[Step]) -> None:
        """Each path appears once, and nothing is changed inside a folder being moved or deleted.
        A folder made in the same set may hold files created there."""
        touched: list[tuple[tuple[str, ...], Step]] = []
        for s in steps:
            touched.append((s.parts, s))
            if s.to:
                touched.append((s.to, s))
        for i, (a, sa) in enumerate(touched):
            for b, sb in touched[i + 1 :]:
                if sa is sb:
                    if a[: len(b)] == b or b[: len(a)] == a:
                        raise ShareError(f"move {show(sa.parts)}: a folder can't move into itself")
                    continue
                if a == b:
                    raise ShareError(f"{show(a)} appears twice in the change set; put one change per path")
                outer, inner, so = (a, b, sa) if len(a) < len(b) else (b, a, sb)
                if inner[: len(outer)] == outer and not (so.op == "mkdir" and outer == so.parts):
                    raise ShareError(
                        f"{show(inner)} is inside {show(outer)}, which this set also changes; use separate sets"
                    )

    def _current_text(self, parts: tuple[str, ...], what: str) -> tuple[bytes, str]:
        with self.share._dir(parts[:-1]) as d:
            raw = self.share._read_bytes(d, parts[-1], show(parts), self.limits.write_max_bytes)
        text = decode_text(raw)
        if text is None:
            raise ShareError(f"{what}: not a text file; Kamu only edits UTF-8 text")
        return raw, text

    def _lstat(self, parts: tuple[str, ...], what: str) -> os.stat_result:
        try:
            return self.share._lstat(parts)
        except ShareError as e:
            raise ShareError(f"{what}: {e}") from None

    def _must_not_exist(self, parts: tuple[str, ...], what: str) -> None:
        """The path is free, and every existing folder on the way is a real folder."""
        fd = self.share._root_fd()
        try:
            for i, p in enumerate(parts):
                try:
                    st = os.lstat(p, dir_fd=fd)
                except FileNotFoundError:
                    return
                if i == len(parts) - 1:
                    raise ShareError(f"{what}: {show(parts)} already exists")
                if stat.S_ISLNK(st.st_mode):
                    raise ShareError(f"{what}: {show(parts[: i + 1])} is a link; links are not followed")
                if not stat.S_ISDIR(st.st_mode):
                    raise ShareError(f"{what}: {show(parts[: i + 1])} is not a folder")
                nfd = os.open(p, _DIR_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = nfd
        finally:
            os.close(fd)

    def _usage(self, stop_at: int) -> int:
        """The folder's size in bytes, counting until ``stop_at``."""
        total = 0
        stack = [self.share._root_fd()]
        try:
            while stack:
                d = stack.pop()
                try:
                    with os.scandir(d) as it:
                        for e in it:
                            try:
                                st = e.stat(follow_symlinks=False)
                            except OSError:
                                continue
                            total += st.st_size
                            if total > stop_at:
                                return total
                            if stat.S_ISDIR(st.st_mode):
                                with contextlib.suppress(OSError):
                                    stack.append(os.open(e.name, _DIR_FLAGS, dir_fd=d))
                finally:
                    os.close(d)
        finally:
            for d in stack:
                os.close(d)
        return total

    def check(self, changes: Any) -> str:
        steps = self.plan(changes)
        return self.describe(steps)

    @staticmethod
    def describe(steps: list[Step]) -> str:
        n = len(steps)
        out = [f"{n} change{'s' if n != 1 else ''} in the shared folder:"]
        warn = []
        for s in steps:
            out.append("")
            out += s.lines
            target = s.to or s.parts
            if s.op in ("create", "edit", "replace", "move") and runs_code(target):
                warn.append(show(target))
        if len(out) > PREVIEW_LINES:
            more = len(out) - PREVIEW_LINES
            out = [*out[:PREVIEW_LINES], f"[... {more} more lines]"]
        if warn:
            out.append("")
            out.append("⚠ These can run code when you build, test or commit: " + ", ".join(warn))
        return "\n".join(out)

    # ---- applying -----------------------------------------------------------

    def apply(self, changes: Any) -> str:
        steps = self.plan(changes)
        set_id = time.strftime("%Y%m%d-%H%M%S", time.localtime(self.clock())) + "-" + secrets.token_hex(3)
        undo: list[Callable[[], None]] = []
        manifest: list[str] = []
        trash_used = False
        # New folders first, outermost first, so files created in them find them.
        order = sorted(steps, key=lambda s: (s.op != "mkdir", len(s.parts) if s.op == "mkdir" else 0))
        try:
            for s in order:
                trash_used |= self._apply(s, set_id, undo, manifest)
        except BaseException as e:
            for fn in reversed(undo):
                with contextlib.suppress(Exception):
                    fn()
            if isinstance(e, ShareError):
                raise ShareError(f"{e}. Nothing was changed.") from None
            if isinstance(e, OSError):
                log.warning("change set failed: %s", type(e).__name__)
                raise ShareError(
                    f"the change set could not be applied ({type(e).__name__}). Nothing was changed."
                ) from None
            raise
        if trash_used:
            with contextlib.suppress(OSError):
                self._write_trash_file((TRASH, set_id), "manifest.txt", ("\n".join(manifest) + "\n").encode())
        for line in manifest:
            log.info("set %s: %s", set_id, line)
        self._prune_trash()
        out = [f"Applied {len(steps)} change{'s' if len(steps) != 1 else ''}:"]
        out += [f"  {ln}" for ln in manifest]
        if trash_used:
            out.append(
                f"Earlier versions of changed and deleted files are in {TRASH}/{set_id}/ "
                f"for {self.limits.trash_days} days."
            )
        return "\n".join(out)

    def _apply(self, s: Step, set_id: str, undo: list[Callable[[], None]], manifest: list[str]) -> bool:
        """One step; returns True if it put something in the trash."""
        root = self.share
        if s.op == "create":
            with self._parents(s.parts[:-1], undo) as d:
                self._new_file(d, s.parts[-1], s.content, 0o660, replace=False)
            undo.append(lambda: self._unlink(s.parts))
            manifest.append(f"created {s.shown} (sha256 {_sha(s.content)[:16]})")
            return False
        if s.op in ("edit", "replace"):
            with root._dir(s.parts[:-1]) as d:
                raw = root._read_bytes(d, s.parts[-1], s.shown, self.limits.write_max_bytes)
                if _sha(raw) != s.before_sha:
                    raise ShareError(f"edit {s.shown}: the file changed since the change set was checked")
                st = os.lstat(s.parts[-1], dir_fd=d)
                mode = (stat.S_IMODE(st.st_mode) & 0o666) | 0o660
                self._write_trash_file((TRASH, set_id, "files", *s.parts[:-1]), s.parts[-1], raw)
                self._new_file(d, s.parts[-1], s.content, mode, replace=True)
            undo.append(lambda: self._restore(s.parts, raw, mode))
            note = ", no longer executable" if st.st_mode & 0o111 else ""
            verb = "edited" if s.op == "edit" else "replaced"
            manifest.append(f"{verb} {s.shown} (sha256 {_sha(raw)[:16]} → {_sha(s.content)[:16]}{note})")
            return True
        if s.op == "move":
            with root._dir(s.parts[:-1]) as src, self._parents(s.to[:-1], undo) as dst:
                with contextlib.suppress(FileNotFoundError):
                    os.lstat(s.to[-1], dir_fd=dst)
                    raise ShareError(f"move {s.shown}: {show(s.to)} appeared meanwhile")
                os.rename(s.parts[-1], s.to[-1], src_dir_fd=src, dst_dir_fd=dst)
            undo.append(lambda: self._rename(s.to, s.parts))
            manifest.append(f"moved {s.shown} → {show(s.to)}")
            return False
        if s.op == "mkdir":
            with self._parents(s.parts[:-1], undo) as d:
                os.mkdir(s.parts[-1], 0o770, dir_fd=d)
            undo.append(lambda: self._rmdir(s.parts))
            manifest.append(f"made folder {s.shown}/")
            return False
        # delete: into the trash, same file system, so a rename.
        dest = (TRASH, set_id, "files", *s.parts)
        with root._dir(s.parts[:-1]) as src, self._parents(dest[:-1], None, internal=True) as dst:
            os.rename(s.parts[-1], dest[-1], src_dir_fd=src, dst_dir_fd=dst)
        undo.append(lambda: self._rename(dest, s.parts))
        manifest.append(f"deleted {s.shown} (kept in the trash)")
        return True

    # ---- file system helpers ------------------------------------------------

    @contextlib.contextmanager
    def _parents(
        self, parts: tuple[str, ...], undo: list[Callable[[], None]] | None, internal: bool = False
    ) -> Iterator[int]:
        """The folder at ``parts``, making missing folders on the way (never following links)."""
        fd = self.share._root_fd()
        try:
            for i, p in enumerate(parts):
                try:
                    nfd = os.open(p, _DIR_FLAGS, dir_fd=fd)
                except FileNotFoundError:
                    os.mkdir(p, 0o770, dir_fd=fd)
                    if undo is not None and not internal:
                        made = parts[: i + 1]
                        undo.append(lambda made=made: self._rmdir(made))  # type: ignore[misc]
                    nfd = os.open(p, _DIR_FLAGS, dir_fd=fd)
                except OSError:
                    raise ShareError(f"{show(parts[: i + 1])} is not a folder (or is a link)") from None
                os.close(fd)
                fd = nfd
            yield fd
        finally:
            os.close(fd)

    @staticmethod
    def _new_file(dir_fd: int, name: str, data: bytes, mode: int, *, replace: bool) -> None:
        tmp = f".{name}.kamu-{secrets.token_hex(4)}" if len(name) < 200 else f".kamu-tmp-{secrets.token_hex(8)}"
        fd = os.open(tmp, _WRITE_FLAGS, 0o600, dir_fd=dir_fd)
        try:
            try:
                os.fchmod(fd, mode & 0o666)  # never executable, whatever the umask
                view = memoryview(data)
                while view:
                    view = view[os.write(fd, view) :]
                os.fsync(fd)
            finally:
                os.close(fd)
            if replace:
                os.rename(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            else:
                try:
                    # link() refuses an existing name, so nothing that appeared meanwhile is overwritten.
                    os.link(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd, follow_symlinks=False)
                except FileExistsError:
                    raise ShareError(f"{name} appeared meanwhile") from None
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp, dir_fd=dir_fd)

    def _write_trash_file(self, folder: tuple[str, ...], name: str, data: bytes) -> None:
        with self._parents(folder, None, internal=True) as d:
            self._new_file(d, name, data, 0o640, replace=True)

    def _unlink(self, parts: tuple[str, ...]) -> None:
        with self.share._dir(parts[:-1]) as d:
            os.unlink(parts[-1], dir_fd=d)

    def _rmdir(self, parts: tuple[str, ...]) -> None:
        with self.share._dir(parts[:-1]) as d:
            os.rmdir(parts[-1], dir_fd=d)

    def _rename(self, a: tuple[str, ...], b: tuple[str, ...]) -> None:
        with self.share._dir(a[:-1]) as src, self.share._dir(b[:-1]) as dst:
            os.rename(a[-1], b[-1], src_dir_fd=src, dst_dir_fd=dst)

    def _restore(self, parts: tuple[str, ...], data: bytes, mode: int) -> None:
        with self.share._dir(parts[:-1]) as d:
            self._new_file(d, parts[-1], data, mode, replace=True)

    def _prune_trash(self) -> None:
        """Remove change sets older than trash_days from the trash."""
        cutoff = self.clock() - self.limits.trash_days * 86400
        try:
            fd = self.share._root_fd()
        except ShareError:
            return
        try:
            try:
                tfd = os.open(TRASH, _DIR_FLAGS, dir_fd=fd)
            except OSError:
                return
            try:
                with os.scandir(tfd) as it:
                    old = [e for e in it if e.stat(follow_symlinks=False).st_mtime < cutoff]
                for e in old:
                    with contextlib.suppress(OSError):
                        if e.is_dir(follow_symlinks=False):
                            shutil.rmtree(e.name, dir_fd=tfd)
                        else:
                            os.unlink(e.name, dir_fd=tfd)
            finally:
                os.close(tfd)
        finally:
            os.close(fd)
