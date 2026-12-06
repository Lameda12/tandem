#!/usr/bin/env python3
"""Agent-neutral hook runner for tandem: `python -m tandem.hook --agent <name>`.

PreToolUse:  ask the server whether a teammate's agent touched this file or
             a symbol it uses. On a new conflict, deny the edit once with the
             advisory as the reason, then let the retry go through.
PostToolUse: report the edit and the symbols it touched.

Fail-open: any error, timeout or missing server exits 0 with an allow decision.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Literal

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tandem import common, symbols  # noqa: E402
from tandem.adapters import HookAdapter, HookEvent, get_adapter  # noqa: E402


def pre(ev: HookEvent, root: Path, rel: str, abs_path: Path) -> tuple[bool, str]:
    current = symbols.read(abs_path)
    incoming = (
        ev.content if ev.new_snippets is None else "\n".join(ev.new_snippets)
    )
    uses = symbols.used_names(rel, current) | symbols.used_names(rel, incoming)

    room = common.room_id(root)
    res = common.call("POST", "/v1/check", room, {
        "agent": ev.agent, "user": common.user_name(root),
        "path": rel, "uses": sorted(uses)[:5000],
    })
    if res.get("acked", True):
        return True, ""

    advisories = res.get("advisories", [])
    common.call("POST", "/v1/ack", room, {
        "agent": ev.agent, "keys": [a["key"] for a in advisories],
    })
    lines = "\n".join(f"- [{a['severity']}] {a['message']}" for a in advisories)
    reason = (
        f"tandem: teammates' agents are active around {rel}:\n{lines}\n"
        "Re-read the file (and the changed symbols) so you build on their work, "
        "adjust your plan if needed, then retry. The retry will be allowed."
    )
    return False, reason


def post(ev: HookEvent, root: Path, rel: str, abs_path: Path) -> tuple[bool, str]:
    after = symbols.read(abs_path)
    snippets = None if ev.new_snippets is None else ev.new_snippets + ev.old_snippets
    touched = symbols.touched(rel, after, snippets)
    lines = (
        after.count("\n") + 1
        if ev.new_snippets is None
        else sum(s.count("\n") + 1 for s in ev.new_snippets)
    )

    common.call("POST", "/v1/events", common.room_id(root), {
        "agent": ev.agent,
        "user": common.user_name(root),
        "path": rel,
        "branch": common.branch(root),
        "symbols": touched[:500],
        "lines": lines,
    })
    return True, ""


def _dump_stdin(raw_text: str) -> None:
    dump_path = os.environ.get("TANDEM_DUMP")
    if not dump_path or not raw_text.strip():
        return
    try:
        p = Path(dump_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as f:
            f.write(raw_text.rstrip("\n") + "\n")
    except OSError:
        pass


def _emit(out: dict | None) -> None:
    if out is not None:
        json.dump(out, sys.stdout)


def _infer_event_kind(raw: object) -> Literal["pre", "post"]:
    if isinstance(raw, dict):
        name = raw.get("hookEventName") or raw.get("hook_event_name")
        if name == "PostToolUse":
            return "post"
    return "pre"


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="tandem hook runner")
    parser.add_argument(
        "--agent",
        default="claude-code",
        help="Hook adapter name (e.g. claude-code, antigravity)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    adapter: HookAdapter | None = None
    event_kind: Literal["pre", "post"] = "pre"
    try:
        args = _parse_args(argv)
        adapter = get_adapter(args.agent)
        raw_text = sys.stdin.read()
        _dump_stdin(raw_text)
        raw = json.loads(raw_text)
        event_kind = _infer_event_kind(raw)

        if common.CFG.mode == "off":
            _emit(adapter.format_decision(event_kind, allow=True))
            return

        ev = adapter.parse(raw) if isinstance(raw, dict) else None
        if ev is None:
            _emit(adapter.format_decision(event_kind, allow=True))
            return

        event_kind = ev.event
        cwd = Path(ev.cwd)
        abs_path = (cwd / ev.file_path).resolve()
        root = common.repo_root(abs_path.parent if abs_path.parent.exists() else cwd)
        if root is None:
            _emit(adapter.format_decision(event_kind, allow=True))
            return

        try:
            rel = abs_path.relative_to(root).as_posix()
        except ValueError:
            _emit(adapter.format_decision(event_kind, allow=True))
            return

        handler = pre if ev.event == "pre" else post
        allow, reason = handler(ev, root, rel, abs_path)
        _emit(adapter.format_decision(event_kind, allow=allow, reason=reason))
    except Exception as exc:  # fail open, never block coding
        if os.environ.get("TANDEM_DEBUG"):
            print(f"tandem hook error: {exc!r}", file=sys.stderr)
        if adapter is not None:
            _emit(adapter.format_decision(event_kind, allow=True))


if __name__ == "__main__":
    main()
    sys.exit(0)
