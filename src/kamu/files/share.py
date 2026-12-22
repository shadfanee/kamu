"""Safe access to the shared folder.

Every path is relative to the folder's root and is opened one component at a
time from a directory file descriptor, with ``O_NOFOLLOW`` at every step. So
``..``, absolute paths and symbolic links (anywhere in the path, including
ones swapped in while a call runs) can never lead outside the folder. Links
are listed but never followed. Only regular files are read; FIFOs, devices
and sockets are refused without blocking.
"""

from __future__ import annotations

import contextlib
import fnmatch
import os
import stat
import time
from collections.abc import Iterator
from dataclasses import dataclass

# Kamu's own bookkeeping inside the folder (the trash, from file writes on).
INTERNAL = frozenset({".kamu-trash"})
# Folders a recursive listing or a search doesn't go into (named in the output).
HEAVY = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".mypy_cache",
        ".ruff_cache",
        ".pytest_cache",
        ".tox",
        ".cache",
        "dist",
        "build",
        "target",
    }
)
MAX_PATH = 1024
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC | getattr(os, "O_NOCTTY", 0)


class ShareError(Exception):
    """A message for the model (and the user): no paths outside the folder, no OS details."""


@dataclass(frozen=True)
class Limits:
    read_max_bytes: int = 1_000_000
    read_max_chars: int = 10_000
    list_max_entries: int = 500
    search_max_results: int = 50
    search_max_files: int = 5000


def split_path(path: str) -> tuple[str, ...]:
    """A path inside the folder, as its components. ``""`` and ``"."`` are the folder itself."""
    if not isinstance(path, str) or len(path) > MAX_PATH:
        raise ShareError("the path is too long")
    if "\x00" in path or any(ord(c) < 32 or ord(c) == 127 for c in path):
        raise ShareError("the path contains control characters")
    if path.startswith("/"):
        raise ShareError("use a path relative to the shared folder, without a leading /")
    if path.startswith("~"):
        raise ShareError("use a path relative to the shared folder, not one starting with ~")
    parts = tuple(p for p in path.split("/") if p not in ("", "."))
    for p in parts:
        if p == "..":
            raise ShareError("'..' is not allowed: paths stay inside the shared folder")
        if p in INTERNAL:
            raise ShareError(f"{p} is Kamu's own folder")
        if len(p.encode("utf-8", "surrogateescape")) > 255:
            raise ShareError("a name in the path is too long")
    return parts


def show(parts: tuple[str, ...]) -> str:
    return "/".join(parts) or "."


def _size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024  # type: ignore[assignment]
    return f"{n} B"


def _when(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def _kind(mode: int) -> str:
    if stat.S_ISDIR(mode):
        return "folder"
    if stat.S_ISREG(mode):
        return "file"
    if stat.S_ISLNK(mode):
        return "link"
    return "special"


def decode_text(data: bytes) -> str | None:
    """The text of a file, or None if it isn't UTF-8 text."""
    if b"\x00" in data[:8192]:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


class Share:
    def __init__(self, root: str, limits: Limits | None = None) -> None:
        self.root = root
        self.limits = limits or Limits()

    # ---- opening ------------------------------------------------------------

    def _root_fd(self) -> int:
        try:
            return os.open(self.root, _DIR_FLAGS)
        except OSError as e:
            raise ShareError("the shared folder is not available") from e

    @contextlib.contextmanager
    def _dir(self, parts: tuple[str, ...]) -> Iterator[int]:
        """A file descriptor of the folder at ``parts``, opened without following links."""
        fd = self._root_fd()
        try:
            for i, p in enumerate(parts):
                try:
                    nfd = os.open(p, _DIR_FLAGS, dir_fd=fd)
                except FileNotFoundError:
                    raise ShareError(f"{show(parts[: i + 1])} does not exist") from None
                except OSError as e:
                    # O_NOFOLLOW | O_DIRECTORY on a link fails with ENOTDIR or ELOOP.
                    if self._is_link(fd, p):
                        raise ShareError(f"{show(parts[: i + 1])} is a link; links are not followed") from None
                    if isinstance(e, NotADirectoryError):
                        raise ShareError(f"{show(parts[: i + 1])} is not a folder") from None
                    raise ShareError(f"{show(parts[: i + 1])} can't be opened") from e
                os.close(fd)
                fd = nfd
            yield fd
        finally:
            os.close(fd)

    @staticmethod
    def _is_link(dir_fd: int, name: str) -> bool:
        try:
            return stat.S_ISLNK(os.lstat(name, dir_fd=dir_fd).st_mode)
        except OSError:
            return False

    def _lstat(self, parts: tuple[str, ...]) -> os.stat_result:
        if not parts:
            fd = self._root_fd()
            try:
                return os.fstat(fd)
            finally:
                os.close(fd)
        with self._dir(parts[:-1]) as d:
            try:
                return os.lstat(parts[-1], dir_fd=d)
            except FileNotFoundError:
                raise ShareError(f"{show(parts)} does not exist") from None

    def _read_bytes(self, dir_fd: int, name: str, shown: str, limit: int) -> bytes:
        try:
            fd = os.open(name, _FILE_FLAGS, dir_fd=dir_fd)
        except FileNotFoundError:
            raise ShareError(f"{shown} does not exist") from None
        except IsADirectoryError:
            raise ShareError(f"{shown} is a folder; use list") from None
        except OSError as e:
            if self._is_link(dir_fd, name):
                raise ShareError(f"{shown} is a link; links are not followed") from None
            raise ShareError(f"{shown} can't be opened") from e
        try:
            st = os.fstat(fd)
            if stat.S_ISDIR(st.st_mode):
                raise ShareError(f"{shown} is a folder; use list")
            if not stat.S_ISREG(st.st_mode):
                raise ShareError(f"{shown} is not a regular file")
            if st.st_size > limit:
                raise ShareError(f"{shown} is {_size(st.st_size)}, more than the {_size(limit)} limit")
            chunks, total = [], 0
            while True:
                b = os.read(fd, 65536)
                if not b:
                    break
                total += len(b)
                if total > limit:
                    raise ShareError(f"{shown} is more than the {_size(limit)} limit")
                chunks.append(b)
            return b"".join(chunks)
        finally:
            os.close(fd)

    def read_text(self, parts: tuple[str, ...]) -> str:
        """A whole text file (used by reads and, later, edits)."""
        if not parts:
            raise ShareError("give a file's path")
        with self._dir(parts[:-1]) as d:
            data = self._read_bytes(d, parts[-1], show(parts), self.limits.read_max_bytes)
        text = decode_text(data)
        if text is None:
            raise ShareError(f"{show(parts)} is not a text file (only UTF-8 text can be read)")
        return text

    # ---- tools --------------------------------------------------------------

    def list_dir(self, path: str = ".", recursive: bool = False, pattern: str | None = None) -> str:
        parts = split_path(path)
        lim = self.limits.list_max_entries
        lines: list[str] = []
        skipped: list[str] = []
        more = False
        with self._dir(parts) as top:
            if not recursive:
                entries = self._entries(top)
                for name, st in entries:
                    if pattern and not fnmatch.fnmatch(name, pattern):
                        continue
                    if len(lines) >= lim:
                        more = True
                        break
                    lines.append(self._entry_line(name, st))
            else:
                for rel, name, st in self._walk(top, skipped):
                    shown = f"{rel}/{name}" if rel else name
                    if pattern and not (fnmatch.fnmatch(name, pattern) or fnmatch.fnmatch(shown, pattern)):
                        continue
                    if len(lines) >= lim:
                        more = True
                        break
                    lines.append(self._entry_line(shown, st))
        head = f"Contents of {show(parts)}" + (" (with subfolders)" if recursive else "")
        if pattern:
            head += f", matching {pattern}"
        out = [head + ":"]
        out += lines or ["(nothing)"]
        if more:
            out.append(f"[... more entries; showing the first {lim}. Narrow it with path or pattern.]")
        if skipped:
            shown = ", ".join(show((*parts, x)) for x in sorted(skipped)[:20])
            out.append(f"Not listed inside: {shown} (list them by path)")
        return "\n".join(out)

    def _entries(self, dir_fd: int) -> list[tuple[str, os.stat_result]]:
        out = []
        with os.scandir(dir_fd) as it:
            for e in it:
                if e.name in INTERNAL:
                    continue
                try:
                    out.append((e.name, e.stat(follow_symlinks=False)))
                except OSError:
                    continue
        out.sort(key=lambda x: (not stat.S_ISDIR(x[1].st_mode), x[0].lower()))
        return out

    def _walk(self, top: int, skipped: list[str]) -> Iterator[tuple[str, str, os.stat_result]]:
        """Every entry under ``top``, depth first, folders first; heavy folders are named, not entered."""
        stack: list[tuple[str, int]] = [("", os.dup(top))]
        try:
            while stack:
                rel, fd = stack.pop()
                try:
                    sub: list[tuple[str, int]] = []
                    for name, st in self._entries(fd):
                        yield rel, name, st
                        if not stat.S_ISDIR(st.st_mode):
                            continue
                        shown = f"{rel}/{name}" if rel else name
                        if name in HEAVY:
                            skipped.append(shown)
                            continue
                        try:
                            sub.append((shown, os.open(name, _DIR_FLAGS, dir_fd=fd)))
                        except OSError:
                            continue
                    stack.extend(reversed(sub))
                finally:
                    os.close(fd)
        finally:
            for _, fd in stack:
                os.close(fd)

    @staticmethod
    def _entry_line(name: str, st: os.stat_result) -> str:
        kind = _kind(st.st_mode)
        if kind == "folder":
            return f"{name}/"
        if kind == "link":
            return f"{name} (link, not followed)"
        if kind == "special":
            return f"{name} (special file, can't be read)"
        return f"{name}  {_size(st.st_size)}  {_when(st.st_mtime)}"

    def read(self, path: str, start_line: int = 1, max_lines: int | None = None) -> str:
        parts = split_path(path)
        text = self.read_text(parts)
        lines = text.splitlines(keepends=True)
        total = len(lines)
        start = max(1, start_line)
        if total and start > total:
            raise ShareError(f"{show(parts)} has only {total} lines")
        budget = self.limits.read_max_chars
        end = start - 1
        taken: list[str] = []
        used = 0
        stop = total if max_lines is None else min(total, start - 1 + max(1, max_lines))
        for i in range(start - 1, stop):
            ln = lines[i]
            if taken and used + len(ln) > budget:
                break
            if not taken and len(ln) > budget:
                rest = len(ln.rstrip("\r\n")) - budget
                ln = ln[:budget] + f" [... line {i + 1} goes on for {rest} more characters]\n"
            taken.append(ln)
            used += len(ln)
            end = i + 1
        head = f"{show(parts)}: lines {start}-{end} of {total}" if total else f"{show(parts)}: empty file"
        body = "".join(taken)
        out = f"{head}\n\n{body}"
        if end < total:
            out = out.rstrip("\n") + f"\n\n[... continues: read with start_line={end + 1}]"
        return out

    def info(self, path: str) -> str:
        parts = split_path(path)
        st = self._lstat(parts)
        kind = _kind(st.st_mode)
        out = [f"{show(parts)}: {kind}"]
        if kind == "file":
            out.append(f"size: {_size(st.st_size)} ({st.st_size} bytes)")
        out.append(f"modified: {_when(st.st_mtime)}")
        if kind == "file":
            if st.st_mode & 0o111:
                out.append("executable: yes")
            if st.st_size <= self.limits.read_max_bytes:
                try:
                    text = self.read_text(parts)
                except ShareError:
                    out.append("text: no (can't be read)")
                else:
                    out.append(f"text: yes, {len(text.splitlines())} lines")
            else:
                out.append("text: too large to read")
        elif kind == "folder":
            with self._dir(parts) as d:
                out.append(f"entries: {len(self._entries(d))}")
        elif kind == "link":
            out.append("links are not followed")
        return "\n".join(out)

    def search(self, text: str, path: str = ".", pattern: str | None = None, case_sensitive: bool = False) -> str:
        if not text.strip():
            raise ShareError("give some text to search for")
        parts = split_path(path)
        lim = self.limits
        needle = text if case_sensitive else text.lower()
        results: list[str] = []
        skipped: list[str] = []
        scanned = 0
        truncated = False
        with self._dir(parts) as top:
            for rel, name, st in self._walk(top, skipped):
                if not stat.S_ISREG(st.st_mode) or st.st_size > lim.read_max_bytes:
                    continue
                shown = f"{rel}/{name}" if rel else name
                if pattern and not (fnmatch.fnmatch(name, pattern) or fnmatch.fnmatch(shown, pattern)):
                    continue
                if scanned >= lim.search_max_files:
                    truncated = True
                    break
                scanned += 1
                content = self._search_file(top, rel, name)
                if content is None:
                    continue
                for n, line in enumerate(content.splitlines(), 1):
                    hay = line if case_sensitive else line.lower()
                    if needle in hay:
                        snippet = line.strip()
                        if len(snippet) > 200:
                            snippet = snippet[:200] + " …"
                        results.append(f"{show((*parts, shown))}:{n}: {snippet}")
                        if len(results) >= lim.search_max_results:
                            truncated = True
                            break
                if len(results) >= lim.search_max_results:
                    break
        out = [f"Search for {text!r} in {show(parts)}" + (f" ({pattern})" if pattern else "") + ":"]
        out += results or ["no matches"]
        if truncated:
            out.append("[... stopped early; narrow it with path or pattern]")
        if skipped:
            out.append("Not searched: " + ", ".join(show((*parts, x)) for x in sorted(skipped)[:20]))
        return "\n".join(out)

    def _search_file(self, top: int, rel: str, name: str) -> str | None:
        """A file's text for search, or None if it isn't text or can't be opened safely."""
        rel_parts = tuple(p for p in rel.split("/") if p)
        fd = os.dup(top)
        try:
            for p in rel_parts:
                nfd = os.open(p, _DIR_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = nfd
            data = self._read_bytes(fd, name, name, self.limits.read_max_bytes)
        except (OSError, ShareError):
            return None
        finally:
            os.close(fd)
        return decode_text(data)
