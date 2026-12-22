"""The terminal's workspace: scratch copies of projects in the shared folder.

A project (a top-level folder of the shared folder, or the whole folder) is
copied into kamu-term's own state directory the first time a command needs
it. Commands only ever change the copy. The copy remembers each file's
SHA-256 as it was in the shared folder, so its changes can go back as a
change set whose every step requires the shared folder's file to be exactly
as it was copied (kamu-files' ``replace`` and ``delete`` with
``base_sha256``, and ``create`` only where nothing exists).

Reading the shared folder and the workspace never follows links (see
``kamu.files.share``): commands can put links in the workspace, but they
are not exported.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from kamu.files.rules import write_refusal
from kamu.files.share import (
    _DIR_FLAGS,
    _FILE_FLAGS,
    HEAVY,
    INTERNAL,
    Share,
    ShareError,
    _size,
    decode_text,
    show,
    split_path,
)

ALL = "_all"  # the workspace name of the whole shared folder


@dataclass(frozen=True)
class WorkLimits:
    max_copy_bytes: int = 2_000_000_000
    # A change set's limits (kamu-files'): files per set and bytes per file.
    max_changes: int = 20
    write_max_bytes: int = 512_000


def _skip_export(parts: tuple[str, ...]) -> str | None:
    """Why a workspace path is not brought back, or None."""
    for p in parts[:-1]:
        if p in HEAVY or p in INTERNAL:
            return f"{p}/"
    return "a protected place" if write_refusal(parts) else None


def _remove(path: Path) -> None:
    """Remove a workspace, even where a command took away write permission."""
    if path.is_symlink() or path.is_file():
        path.unlink()
        return
    if not path.exists():
        return

    def fix(func: Any, p: str, _exc: BaseException) -> None:
        with contextlib.suppress(OSError):
            os.chmod(os.path.dirname(p), 0o700)
            if not os.path.islink(p) and os.path.isdir(p):
                os.chmod(p, 0o700)
        func(p)

    shutil.rmtree(path, onexc=fix)


class Workspace:
    def __init__(self, share_root: str, work_dir: str, limits: WorkLimits | None = None) -> None:
        self.share = Share(share_root)
        self.work = Path(work_dir)
        self.limits = limits or WorkLimits()

    # ---- projects -----------------------------------------------------------

    def project(self, name: str) -> tuple[str, ...]:
        """A project's path in the shared folder: one top-level folder, or () for all of it."""
        parts = split_path(name)
        if len(parts) > 1:
            raise ShareError("a project is a top-level folder of the shared folder (or '.' for all of it)")
        if parts:
            with self.share._dir(parts):
                pass
        return parts

    def _key(self, parts: tuple[str, ...]) -> str:
        return parts[0] if parts else ALL

    def root_of(self, parts: tuple[str, ...]) -> Path:
        return self.work / "projects" / self._key(parts)

    def _manifest_path(self, parts: tuple[str, ...]) -> Path:
        return self.work / "projects" / f".{self._key(parts)}.json"

    def manifest(self, parts: tuple[str, ...]) -> dict[str, Any] | None:
        try:
            data = json.loads(self._manifest_path(parts).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) and isinstance(data.get("files"), dict) else None

    def ensure(self, parts: tuple[str, ...]) -> Path:
        """The project's workspace, copied from the shared folder if there is none yet."""
        if self.manifest(parts) is None or not self.root_of(parts).is_dir():
            self.reset(parts)
        return self.root_of(parts)

    def reset(self, parts: tuple[str, ...]) -> str:
        """Throw the copy away and copy the project again."""
        dest = self.root_of(parts)
        (self.work / "projects").mkdir(parents=True, exist_ok=True, mode=0o700)
        _remove(dest)
        with contextlib.suppress(FileNotFoundError):
            self._manifest_path(parts).unlink()
        dest.mkdir(mode=0o700)
        files: dict[str, str] = {}
        budget = [self.limits.max_copy_bytes]
        try:
            with self.share._dir(parts) as src:
                self._copy(src, dest, (), files, budget)
        except BaseException:
            _remove(dest)
            raise
        self._manifest_path(parts).write_text(json.dumps({"copied_at": time.time(), "files": files}), encoding="utf-8")
        used = self.limits.max_copy_bytes - budget[0]
        return f"Fresh copy of {show(parts)}: {len(files)} files, {_size(used)}."

    def _copy(self, src: int, dest: Path, rel: tuple[str, ...], files: dict[str, str], budget: list[int]) -> None:
        with os.scandir(src) as it:
            entries = list(it)
        for e in entries:
            if e.name in INTERNAL:
                continue
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            target = dest / e.name
            if stat.S_ISDIR(st.st_mode):
                try:
                    sub = os.open(e.name, _DIR_FLAGS, dir_fd=src)
                except OSError:
                    continue
                try:
                    target.mkdir(mode=0o700)
                    self._copy(sub, target, (*rel, e.name), files, budget)
                finally:
                    os.close(sub)
            elif stat.S_ISREG(st.st_mode):
                budget[0] -= st.st_size
                if budget[0] < 0:
                    raise ShareError(
                        f"{show(rel) if rel else 'the project'} is larger than the "
                        f"{_size(self.limits.max_copy_bytes)} the workspace may copy"
                    )
                try:
                    fd = os.open(e.name, _FILE_FLAGS, dir_fd=src)
                except OSError:
                    continue
                h = hashlib.sha256()
                try:
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        continue
                    # Keep the execute bits, so the project's own scripts run in the sandbox.
                    mode = (stat.S_IMODE(st.st_mode) & 0o755) | 0o600
                    with open(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode), "wb") as out:
                        while chunk := os.read(fd, 1 << 20):
                            h.update(chunk)
                            out.write(chunk)
                finally:
                    os.close(fd)
                files["/".join((*rel, e.name))] = h.hexdigest()
            elif stat.S_ISLNK(st.st_mode):
                with contextlib.suppress(OSError):
                    os.symlink(os.readlink(e.name, dir_fd=src), target)

    # ---- comparing ----------------------------------------------------------

    def diff(self, parts: tuple[str, ...], only: list[str] | None = None) -> dict[str, Any]:
        """The workspace's changes against the shared folder as copied: a change set
        (paths in the shared folder), what was left out and why, and what didn't fit."""
        manifest = self.manifest(parts)
        if manifest is None:
            raise ShareError(f"there is no workspace for {show(parts)} yet; run a command first")
        copied: dict[str, str] = manifest["files"]
        ws = Share(str(self.root_of(parts)))
        lim = self.limits
        wanted = None if not only else [split_path(p) for p in only]

        def selected(rel: tuple[str, ...]) -> bool:
            return wanted is None or any(rel[: len(w)] == w for w in wanted)

        changes: list[dict[str, Any]] = []
        skipped: list[str] = []
        seen: set[str] = set()
        skipped_dirs: list[str] = []
        with ws._dir(()) as top:
            for rel_dir, name, st in ws._walk(top, skipped_dirs):
                rel = (*(p for p in rel_dir.split("/") if p), name)
                key = "/".join(rel)
                if stat.S_ISDIR(st.st_mode):
                    continue
                seen.add(key)
                if not selected(rel):
                    continue
                why = _skip_export(rel)
                if why:
                    if stat.S_ISLNK(st.st_mode) or (
                        stat.S_ISREG(st.st_mode) and self._changed(ws, rel, copied.get(key))
                    ):
                        skipped.append(f"{key}: in {why}")
                    continue
                if stat.S_ISLNK(st.st_mode):
                    skipped.append(f"{key}: links are not brought back")
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                if st.st_size > lim.write_max_bytes:
                    if self._changed(ws, rel, copied.get(key)):
                        skipped.append(f"{key}: larger than {_size(lim.write_max_bytes)}")
                    continue
                with ws._dir(rel[:-1]) as d:
                    data = ws._read_bytes(d, name, key, lim.write_max_bytes)
                sha = hashlib.sha256(data).hexdigest()
                base = copied.get(key)
                if base == sha:
                    continue
                text = decode_text(data)
                if text is None:
                    skipped.append(f"{key}: not text")
                    continue
                path = "/".join((*parts, *rel))
                if base is None:
                    changes.append({"op": "create", "path": path, "content": text})
                else:
                    changes.append({"op": "replace", "path": path, "content": text, "base_sha256": base})
        for key, base in sorted(copied.items()):
            rel = tuple(key.split("/"))
            if key in seen or not selected(rel) or _skip_export(rel):
                continue
            if any(rel[: len(d.split("/"))] == tuple(d.split("/")) for d in skipped_dirs):
                continue  # inside a folder the walk didn't enter
            changes.append({"op": "delete", "path": "/".join((*parts, *rel)), "base_sha256": base})
        more = max(0, len(changes) - lim.max_changes)
        return {"changes": changes[: lim.max_changes], "skipped": skipped, "more": more}

    @staticmethod
    def _changed(ws: Share, rel: tuple[str, ...], base: str | None) -> bool:
        if base is None:
            return True
        h = hashlib.sha256()
        with ws._dir(rel[:-1]) as d:
            fd = os.open(rel[-1], _FILE_FLAGS, dir_fd=d)
            try:
                while chunk := os.read(fd, 1 << 20):
                    h.update(chunk)
            finally:
                os.close(fd)
        return h.hexdigest() != base

    def status(self, parts: tuple[str, ...]) -> str:
        manifest = self.manifest(parts)
        if manifest is None:
            return f"No workspace for {show(parts)} yet: the first command copies it from the shared folder."
        d = self.diff(parts)
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(float(manifest.get("copied_at") or 0)))
        out = [f"Workspace for {show(parts)}, copied from the shared folder at {when}."]
        names = {"create": "new", "replace": "changed", "delete": "deleted"}
        if d["changes"]:
            out.append("Changes not yet in the shared folder:")
            out += [f"  {names[c['op']]}: {c['path']}" for c in d["changes"]]
            if d["more"]:
                out.append(f"  ... and {d['more']} more")
        else:
            out.append("No changes to bring back.")
        if d["skipped"]:
            out.append("Not brought back:")
            out += [f"  {s}" for s in d["skipped"][:30]]
        return "\n".join(out)
