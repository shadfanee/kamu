"""Where Kamu may write in the shared folder, and which files can run code.

Pure functions on path components, used by kamu-files (to refuse) and by the
gateway and clients (to warn on approval cards).
"""

from __future__ import annotations

# Places that run code on the user's side without being asked: git hooks and
# config, direnv, editor tasks and settings, desktop launchers. Kamu never
# creates, changes, moves or deletes anything there.
NO_WRITE_DIRS = frozenset({".git", ".hg", ".svn", ".vscode", ".idea", ".direnv", ".fleet", ".zed", ".kamu-trash"})
NO_WRITE_NAMES = frozenset({".envrc", ".git"})
NO_WRITE_SUFFIXES = (".desktop",)

# Files that run code when the user builds, tests, installs or commits.
RUNNABLE_NAMES = frozenset(
    {
        "makefile",
        "gnumakefile",
        "justfile",
        "taskfile.yml",
        "taskfile.yaml",
        "dockerfile",
        "containerfile",
        "jenkinsfile",
        "package.json",
        "pyproject.toml",
        "setup.py",
        "setup.cfg",
        "conftest.py",
        "noxfile.py",
        "tox.ini",
        "build.rs",
        "cmakelists.txt",
        "meson.build",
        "build.gradle",
        "build.gradle.kts",
        "pom.xml",
        ".gitlab-ci.yml",
        ".pre-commit-config.yaml",
        ".gitmodules",
        ".gitattributes",
        "docker-compose.yml",
        "docker-compose.yaml",
        "compose.yml",
        "compose.yaml",
    }
)
RUNNABLE_SUFFIXES = (".sh", ".bash", ".zsh", ".fish", ".ps1", ".bat", ".cmd", ".mk", ".service", ".timer")
RUNNABLE_DIRS = frozenset({".github", ".gitlab", ".circleci", ".husky", ".buildkite", "hooks"})


def write_refusal(parts: tuple[str, ...]) -> str | None:
    """Why Kamu may not write at this path, or None."""
    shown = "/".join(parts)
    for p in parts[:-1]:
        if p in NO_WRITE_DIRS:
            return f"{shown}: Kamu doesn't write inside {p}/ (it can run code on your side)"
    name = parts[-1] if parts else ""
    if name in NO_WRITE_DIRS or name in NO_WRITE_NAMES:
        return f"{shown}: Kamu doesn't create, change, move or delete {name} (it can run code on your side)"
    if name.lower().endswith(NO_WRITE_SUFFIXES):
        return f"{shown}: Kamu doesn't write .desktop launchers"
    return None


def runs_code(parts: tuple[str, ...]) -> bool:
    """True for files that run code when the user builds, tests, installs or commits."""
    if not parts:
        return False
    name = parts[-1].lower()
    if name in RUNNABLE_NAMES or name.endswith(RUNNABLE_SUFFIXES):
        return True
    return any(p.lower() in RUNNABLE_DIRS for p in parts[:-1])
