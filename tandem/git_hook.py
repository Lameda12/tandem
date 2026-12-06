#!/usr/bin/env python3
"""Git post-commit fallback client for tandem.

Reports changed files and touched symbols from HEAD to the tandem server
for editors or agents that do not run PreToolUse/PostToolUse hooks.

Run: python -m tandem.git_hook
Fail-open: any error, timeout, or unreachable server exits 0 silently.
"""
from __future__ import annotations

import os
import subprocess
import sys
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tandem import common, indexer, symbols  # noqa: E402


def _git_raw(cwd: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, timeout=5
    )
    return out.stdout if out.returncode == 0 else ""


def _changed_files(root: Path) -> list[tuple[str, str]]:
    raw = _git_raw(
        root,
        "diff-tree",
        "-m",
        "--first-parent",
        "--no-commit-id",
        "--name-status",
        "-r",
        "--root",
        "-z",
        "HEAD",
    )
    if not raw:
        return []
    tokens = raw.split("\0")
    changes: list[tuple[str, str]] = []
    i = 0
    while i < len(tokens):
        status = tokens[i]
        if not status:
            i += 1
            continue
        if status[0] in ("R", "C") and i + 2 < len(tokens):
            changes.append((status, tokens[i + 2]))
            i += 3
        elif i + 1 < len(tokens):
            changes.append((status, tokens[i + 1]))
            i += 2
        else:
            break
    return changes


def _extract_hunks(patch: str) -> tuple[list[str], list[str], int, int]:
    added_hunks: list[str] = []
    removed_hunks: list[str] = []
    cur_add: list[str] = []
    cur_rem: list[str] = []
    added_count = 0
    removed_count = 0
    in_hunk = False

    def _flush() -> None:
        if cur_add:
            added_hunks.append("\n".join(cur_add))
            cur_add.clear()
        if cur_rem:
            removed_hunks.append("\n".join(cur_rem))
            cur_rem.clear()

    for line in patch.splitlines():
        if line.startswith("diff --git "):
            _flush()
            in_hunk = False
            continue
        if line.startswith("@@ "):
            _flush()
            in_hunk = True
            continue
        if not in_hunk:
            continue
        if line.startswith("+"):
            if cur_rem:
                removed_hunks.append("\n".join(cur_rem))
                cur_rem.clear()
            cur_add.append(line[1:])
            added_count += 1
        elif line.startswith("-"):
            if cur_add:
                added_hunks.append("\n".join(cur_add))
                cur_add.clear()
            cur_rem.append(line[1:])
            removed_count += 1
        else:
            _flush()

    _flush()
    return added_hunks, removed_hunks, added_count, removed_count


def _report_commit(root: Path) -> None:
    changes = _changed_files(root)
    if not changes:
        return

    room = common.room_id(root)
    user = common.user_name(root)
    branch = common.branch(root)
    agent = os.environ.get("TANDEM_AGENT") or f"git:{user}"

    updated_paths: list[str] = []
    deleted_paths: list[str] = []

    for status, rel_path in changes:
        code = status[0]
        if code == "D":
            deleted_paths.append(rel_path)
        else:
            updated_paths.append(rel_path)
        if code == "A":
            after = symbols.read(root / rel_path)
            touched = symbols.touched(rel_path, after, None)
            lines = after.count("\n") + 1 if after else 0
        else:
            patch = _git_raw(
                root,
                "diff-tree",
                "-m",
                "--first-parent",
                "--no-commit-id",
                "--root",
                "--unified=0",
                "--no-color",
                "-p",
                "HEAD",
                "--",
                rel_path,
            )
            added_hunks, removed_hunks, added_count, removed_count = _extract_hunks(
                patch
            )
            after = "" if code == "D" else symbols.read(root / rel_path)
            snippets = added_hunks + removed_hunks
            touched = symbols.touched(rel_path, after, snippets) if snippets else []
            lines = added_count or removed_count

        try:
            common.call("POST", "/v1/events", room, {
                "agent": agent,
                "user": user,
                "path": rel_path,
                "branch": branch,
                "symbols": touched[:500],
                "lines": lines,
            })
        except (urllib.error.URLError, TimeoutError, OSError):
            # Stop immediately on unreachable/slow server rather than waiting timeout * N.
            return

    try:
        indexer.index_files(root, updated_paths, deleted_paths)
    except (urllib.error.URLError, TimeoutError, OSError):
        return


def main() -> None:
    try:
        if common.CFG.mode == "off":
            return
        root = common.repo_root(Path.cwd())
        if root is None:
            return
        _report_commit(root)
    except Exception as exc:  # fail open, never block git commits
        if os.environ.get("TANDEM_DEBUG"):
            print(f"tandem git_hook error: {exc!r}", file=sys.stderr)


if __name__ == "__main__":
    main()
    sys.exit(0)
