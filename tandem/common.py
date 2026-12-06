"""Stdlib-only helpers shared by the hook and the MCP server."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import urllib.request
from dataclasses import dataclass
from functools import cache
from pathlib import Path


@dataclass(frozen=True)
class Config:
    url: str = os.environ.get("TANDEM_URL", "http://127.0.0.1:8787").rstrip("/")
    token: str = os.environ.get("TANDEM_TOKEN", "")
    timeout: float = float(os.environ.get("TANDEM_TIMEOUT", "1.5"))
    mode: str = os.environ.get("TANDEM_MODE", "warn")  # warn | off


CFG = Config()


def _git(cwd: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, timeout=2
    )
    return out.stdout.strip() if out.returncode == 0 else ""


@cache
def repo_root(cwd: Path) -> Path | None:
    root = _git(cwd, "rev-parse", "--show-toplevel")
    return Path(root).resolve() if root else None


@cache
def room_id(root: Path) -> str:
    """Same remote -> same room, so teammates on different machines meet."""
    key = os.environ.get("TANDEM_ROOM") or _git(root, "remote", "get-url", "origin")
    key = key or str(root)
    return hashlib.sha256(key.removesuffix(".git").encode()).hexdigest()[:24]


@cache
def user_name(root: Path) -> str:
    return (
        os.environ.get("TANDEM_USER")
        or _git(root, "config", "user.name")
        or os.environ.get("USER", "unknown")
    )


def branch(root: Path) -> str:
    return _git(root, "rev-parse", "--abbrev-ref", "HEAD")


def call(
    method: str,
    path: str,
    room: str,
    body: dict | None = None,
    *,
    base_url: str | None = None,
) -> dict:
    url = (base_url or CFG.url).rstrip("/")
    req = urllib.request.Request(
        f"{url}{path}",
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={
            "Content-Type": "application/json",
            "X-Tandem-Room": room,
            **({"Authorization": f"Bearer {CFG.token}"} if CFG.token else {}),
        },
    )
    with urllib.request.urlopen(req, timeout=CFG.timeout) as resp:
        return json.loads(resp.read() or b"{}")
