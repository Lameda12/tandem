"""Repo-wide and incremental symbol-uses indexing for tandem."""
from __future__ import annotations

import subprocess
from collections.abc import Iterable
from pathlib import Path

from tandem import common, symbols


def tracked_files(root: Path) -> list[str]:
    """Return repo-relative paths of all git-tracked files."""
    out = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=5,
    )
    if out.returncode != 0 or not out.stdout:
        return []
    return [p for p in out.stdout.split("\0") if p]


def index_files(
    root: Path,
    paths: Iterable[str],
    deleted: Iterable[str] = (),
    *,
    batch_size: int = 200,
    url: str | None = None,
) -> dict[str, int]:
    """Compute used_names() for paths and POST to /v1/index."""
    file_map: dict[str, list[str]] = {}
    for rel_path in dict.fromkeys(paths):
        full = root / rel_path
        if not full.is_file():
            continue
        src = symbols.read(full)
        file_map[rel_path] = sorted(symbols.used_names(rel_path, src))[:5000]

    del_list = list(dict.fromkeys(deleted))
    if not file_map and not del_list:
        return {"indexed": 0, "deleted": 0}

    room = common.room_id(root)
    items = list(file_map.items())
    if not items:
        common.call(
            "POST",
            "/v1/index",
            room,
            {"files": {}, "deleted": del_list},
            base_url=url,
        )
        return {"indexed": 0, "deleted": len(del_list)}

    for start in range(0, len(items), batch_size):
        chunk = dict(items[start : start + batch_size])
        batch_deleted = del_list if start == 0 else []
        common.call(
            "POST",
            "/v1/index",
            room,
            {"files": chunk, "deleted": batch_deleted},
            base_url=url,
        )
    return {"indexed": len(file_map), "deleted": len(del_list)}


def index_repo(root: Path, *, url: str | None = None) -> dict[str, int]:
    """Index all git-tracked files in root."""
    return index_files(root, tracked_files(root), url=url)
