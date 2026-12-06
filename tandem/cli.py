"""CLI entrypoint for tandem."""
from __future__ import annotations

import argparse
import copy
import json
import os
import shlex
import subprocess
import sys
import urllib.error
from collections.abc import Iterable
from pathlib import Path

from tandem import common, indexer, symbols
from tandem.adapters import antigravity, claude_code

_GIT_HOOK_START = "# >>> tandem post-commit >>>"
_GIT_HOOK_END = "# <<< tandem post-commit <<<"
DEFAULT_LOG_PATH = "~/.cache/tandem/tandem.log"


def _format_env_val(value: str) -> str:
    if value.startswith("~/") and not any(ch.isspace() for ch in value):
        return value
    return shlex.quote(value)


def _hook_command(python_bin: str, agent: str, log_path: str) -> str:
    return (
        f"TANDEM_LOG={_format_env_val(log_path)} "
        f"{shlex.quote(python_bin)} -m tandem.hook --agent {agent}"
    )


def _python_bin() -> str:
    # Keep the venv symlink path intact instead of resolving to the base interpreter.
    return os.path.abspath(sys.executable)


def _load_json(path: Path) -> dict:
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return {}
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return data


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _merge_mcp(path: Path, python_bin: str, url: str) -> None:
    data = _load_json(path)
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError(f"{path}: 'mcpServers' must be a JSON object")
    servers["tandem"] = {
        "command": python_bin,
        "args": ["-m", "tandem.mcp_server"],
        "env": {"TANDEM_URL": url},
    }
    _write_json(path, data)


def _is_tandem_hook_entry(entry: object) -> bool:
    if not isinstance(entry, dict):
        return False
    for hook in entry.get("hooks") or []:
        if isinstance(hook, dict):
            cmd = str(hook.get("command", ""))
            if "tandem.hook" in cmd or "tandem/hook.py" in cmd:
                return True
    return False


def _configure_claude_code(
    root: Path, python_bin: str, url: str, log_path: str
) -> list[Path]:
    settings_path = root / ".claude" / "settings.json"
    data = _load_json(settings_path)
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError(f"{settings_path}: 'hooks' must be a JSON object")

    cmd = _hook_command(python_bin, "claude-code", log_path)
    entry = {
        "matcher": claude_code.MATCHER,
        "hooks": [{"type": "command", "command": cmd, "timeout": 5}],
    }
    for event_name in ("PreToolUse", "PostToolUse"):
        entries = hooks.setdefault(event_name, [])
        if not isinstance(entries, list):
            raise ValueError(f"{settings_path}: 'hooks.{event_name}' must be a list")
        idx = next(
            (i for i, existing in enumerate(entries) if _is_tandem_hook_entry(existing)),
            None,
        )
        if idx is not None:
            entries[idx] = copy.deepcopy(entry)
        else:
            entries.append(copy.deepcopy(entry))
    _write_json(settings_path, data)

    mcp_path = root / ".mcp.json"
    _merge_mcp(mcp_path, python_bin, url)
    return [settings_path, mcp_path]


def _configure_antigravity(
    root: Path, python_bin: str, url: str, log_path: str
) -> list[Path]:
    hooks_path = root / ".agents" / "hooks.json"
    data = _load_json(hooks_path)
    cmd = _hook_command(python_bin, "antigravity", log_path)
    data["tandem"] = {
        "enabled": True,
        "PreToolUse": [
            {
                "matcher": antigravity.MATCHER,
                "hooks": [{"type": "command", "command": cmd, "timeout": 5}],
            }
        ],
        "PostToolUse": [
            {
                "matcher": antigravity.MATCHER,
                "hooks": [{"type": "command", "command": cmd, "timeout": 5}],
            }
        ],
    }
    _write_json(hooks_path, data)

    mcp_path = root / ".agents" / "mcp_config.json"
    _merge_mcp(mcp_path, python_bin, url)
    return [hooks_path, mcp_path]


def _install_git_hook(root: Path, python_bin: str) -> Path:
    res = subprocess.run(
        ["git", "rev-parse", "--git-path", "hooks"],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
        timeout=5,
    )
    raw_hooks = res.stdout.strip()
    hooks_dir = Path(raw_hooks)
    if not hooks_dir.is_absolute():
        hooks_dir = (root / hooks_dir).resolve()
    hooks_dir.mkdir(parents=True, exist_ok=True)

    hook_path = hooks_dir / "post-commit"
    block = "\n".join([
        _GIT_HOOK_START,
        f"{shlex.quote(python_bin)} -m tandem.git_hook",
        _GIT_HOOK_END,
    ])

    if hook_path.exists():
        existing = hook_path.read_text(encoding="utf-8")
        start = existing.find(_GIT_HOOK_START)
        end = existing.find(_GIT_HOOK_END)
        if start != -1 and end != -1 and start <= end:
            content = (
                existing[:start]
                + block
                + existing[end + len(_GIT_HOOK_END) :]
            )
        else:
            sep = "" if not existing or existing.endswith("\n") else "\n"
            content = f"{existing}{sep}{block}\n"
    else:
        content = f"#!/bin/sh\n{block}\n"

    hook_path.write_text(content, encoding="utf-8")
    os.chmod(hook_path, hook_path.stat().st_mode | 0o111)
    return hook_path


def _run_warm(
    languages: Iterable[str] = symbols.WARM_LANGUAGES, *, warn_only: bool
) -> int:
    try:
        results = symbols.warm(languages)
    except RuntimeError as exc:
        msg = f"{'warning' if warn_only else 'error'}: {exc}"
        print(msg, file=sys.stderr)
        return 0 if warn_only else 1

    failed = False
    for lang, err in results.items():
        if err is None:
            print(f"{lang}: ok")
        else:
            print(f"{lang}: error: {err}", file=sys.stderr)
            failed = True
    if failed and not warn_only:
        return 1
    return 0


def _cmd_warm(args: argparse.Namespace) -> int:
    return _run_warm(args.languages or symbols.WARM_LANGUAGES, warn_only=False)


def _cmd_init(args: argparse.Namespace) -> int:
    root = common.repo_root(Path.cwd())
    target_root = root if root is not None else Path.cwd().resolve()
    python_bin = _python_bin()

    written: list[Path] = []
    try:
        if args.agent in ("claude-code", "all"):
            written.extend(
                _configure_claude_code(target_root, python_bin, args.url, args.log)
            )
        if args.agent in ("antigravity", "all"):
            written.extend(
                _configure_antigravity(target_root, python_bin, args.url, args.log)
            )
        if root is not None:
            written.append(_install_git_hook(root, python_bin))
    except (ValueError, json.JSONDecodeError, OSError, subprocess.SubprocessError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    for path in written:
        try:
            display = path.relative_to(target_root)
        except ValueError:
            display = path
        print(f"configured: {display}")

    _run_warm(warn_only=True)
    if root is not None:
        try:
            res = indexer.index_repo(root, url=args.url)
            print(f"indexed {res['indexed']} file(s)")
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, subprocess.SubprocessError) as exc:
            print(f"warning: skipped initial index ({exc})", file=sys.stderr)
    return 0


def _cmd_index(args: argparse.Namespace) -> int:
    root = common.repo_root(Path.cwd())
    if root is None:
        print("error: not inside a git repository", file=sys.stderr)
        return 1
    try:
        res = indexer.index_repo(root)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"error: failed to index repository: {exc}", file=sys.stderr)
        return 1
    print(f"indexed {res['indexed']} file(s)")
    return 0


def _format_table(headers: list[str], rows: list[list[str]]) -> list[str]:
    widths = [
        max([len(h), *(len(r[i]) for r in rows)])
        for i, h in enumerate(headers)
    ]
    fmt = lambda vals: "  ".join(v.ljust(widths[i]) for i, v in enumerate(vals)).rstrip()
    return [fmt(headers), fmt(["-" * w for w in widths]), *(fmt(r) for r in rows)]


def _cmd_status(args: argparse.Namespace) -> int:
    root = common.repo_root(Path.cwd())
    if root is None:
        print("error: not inside a git repository", file=sys.stderr)
        return 1

    try:
        data = common.call(
            "GET", f"/v1/activity?minutes={args.minutes}", common.room_id(root)
        )
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        print(f"error: failed to query tandem server: {exc}", file=sys.stderr)
        return 1

    claims = data.get("claims") or []
    edits = data.get("edits") or []
    if not claims and not edits:
        print(f"No recent activity in the last {args.minutes}m.")
        return 0

    if claims:
        print("Claims:")
        claim_rows = [
            [
                str(c.get("user", "")),
                str(c.get("pattern", "")),
                str(c.get("intent", "")),
                f"{c.get('expires_in_min', 0)}m",
            ]
            for c in claims
        ]
        for line in _format_table(["USER", "PATTERN", "INTENT", "EXPIRES"], claim_rows):
            print(line)

    if edits:
        if claims:
            print()
        print("Edits:")
        edit_rows = [
            [
                str(e.get("user", "")),
                str(e.get("agent", "")),
                str(e.get("path", "")),
                str(e.get("branch") or "-"),
                ", ".join(e.get("symbols") or []) or "-",
                str(e.get("edits", 0)),
                str(e.get("last", "")),
            ]
            for e in edits
        ]
        for line in _format_table(
            ["USER", "AGENT", "PATH", "BRANCH", "SYMBOLS", "EDITS", "LAST"],
            edit_rows,
        ):
            print(line)

    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    if args.db:
        os.environ["TANDEM_DB"] = str(args.db)
    try:
        import uvicorn
    except ImportError:
        print(
            "error: uvicorn is not installed (install with `pip install 'tandem[server]'`)",
            file=sys.stderr,
        )
        return 1
    uvicorn.run(
        "tandem.server:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tandem", description="tandem CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser(
        "init",
        help="Install tandem hooks, MCP configs, and git post-commit hook",
    )
    p_init.add_argument(
        "--agent",
        choices=("claude-code", "antigravity", "all"),
        default="all",
        help="Target agent configuration to install (default: all)",
    )
    p_init.add_argument(
        "--url",
        default=common.CFG.url,
        help=f"Tandem server URL for MCP config (default: {common.CFG.url})",
    )
    p_init.add_argument(
        "--log",
        default=DEFAULT_LOG_PATH,
        help=f"Hook JSONL log path for TANDEM_LOG (default: {DEFAULT_LOG_PATH})",
    )
    p_init.set_defaults(func=_cmd_init)

    p_index = sub.add_parser(
        "index",
        help="Index symbol uses of tracked files for impact warnings",
    )
    p_index.set_defaults(func=_cmd_index)

    p_status = sub.add_parser(
        "status",
        help="Show active claims and recent edits for the current repo",
    )
    p_status.add_argument(
        "--minutes",
        type=int,
        default=30,
        help="Lookback window in minutes (default: 30)",
    )
    p_status.set_defaults(func=_cmd_status)

    p_serve = sub.add_parser("serve", help="Run the tandem coordination server")
    p_serve.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    p_serve.add_argument("--port", type=int, default=8787, help="Bind port (default: 8787)")
    p_serve.add_argument("--db", help="Path to SQLite database file (sets TANDEM_DB)")
    p_serve.add_argument("--reload", action="store_true", help="Enable uvicorn auto-reload")
    p_serve.set_defaults(func=_cmd_serve)

    p_warm = sub.add_parser(
        "warm",
        help="Pre-download tree-sitter grammars for symbol analysis",
    )
    p_warm.add_argument(
        "languages",
        nargs="*",
        help=f"Languages to warm (default: {', '.join(symbols.WARM_LANGUAGES)})",
    )
    p_warm.set_defaults(func=_cmd_warm)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
