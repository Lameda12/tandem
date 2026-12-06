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
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tandem import common, symbols  # noqa: E402
from tandem.adapters import HookAdapter, HookEvent, get_adapter  # noqa: E402


def _sig_cache_path(agent: str, abs_path: Path) -> Path:
    base = Path(
        os.environ.get("TANDEM_CACHE_DIR") or (Path.home() / ".cache" / "tandem")
    )
    session = re.sub(r"[^A-Za-z0-9_-]+", "_", agent) or "unknown"
    digest = hashlib.sha256(str(abs_path).encode()).hexdigest()[:16]
    return base / session / f"{digest}.json"


def _save_signatures(agent: str, abs_path: Path, sigs: dict[str, list[str]]) -> None:
    try:
        path = _sig_cache_path(agent, abs_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(sigs), encoding="utf-8")
    except OSError:
        pass


def _pop_signatures(agent: str, abs_path: Path) -> dict[str, list[str]] | None:
    path = _sig_cache_path(agent, abs_path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        path.unlink(missing_ok=True)
        if isinstance(data, dict):
            return {
                str(k): [str(x) for x in v]
                for k, v in data.items()
                if isinstance(v, list)
            }
    except (OSError, ValueError):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    return None


def pre(
    ev: HookEvent, root: Path, rel: str, abs_path: Path
) -> tuple[bool, str, list[dict]]:
    current = symbols.read(abs_path)
    _save_signatures(ev.agent, abs_path, symbols.signatures(rel, current))
    incoming = (
        ev.content if ev.new_snippets is None else "\n".join(ev.new_snippets)
    )
    uses = symbols.used_names(rel, current) | symbols.used_names(rel, incoming)

    room = common.room_id(root)
    res = common.call("POST", "/v1/check", room, {
        "agent": ev.agent, "user": common.user_name(root),
        "path": rel, "uses": sorted(uses)[:5000],
    })
    advisories = res.get("advisories") or []
    if res.get("acked", True):
        return True, "", advisories

    common.call("POST", "/v1/ack", room, {
        "agent": ev.agent, "keys": [a["key"] for a in advisories],
    })
    lines = "\n".join(f"- [{a['severity']}] {a['message']}" for a in advisories)
    reason = (
        f"tandem: teammates' agents are active around {rel}:\n{lines}\n"
        "Re-read the file (and the changed symbols) so you build on their work, "
        "adjust your plan if needed, then retry. The retry will be allowed."
    )
    return False, reason, advisories


def post(
    ev: HookEvent, root: Path, rel: str, abs_path: Path
) -> tuple[bool, str, list[dict]]:
    after = symbols.read(abs_path)
    snippets = None if ev.new_snippets is None else ev.new_snippets + ev.old_snippets
    touched = symbols.touched(rel, after, snippets)
    uses = sorted(symbols.used_names(rel, after))[:5000]
    lines = (
        after.count("\n") + 1
        if ev.new_snippets is None
        else sum(s.count("\n") + 1 for s in ev.new_snippets)
    )

    room = common.room_id(root)
    common.call("POST", "/v1/events", room, {
        "agent": ev.agent,
        "user": common.user_name(root),
        "path": rel,
        "branch": common.branch(root),
        "symbols": touched[:500],
        "lines": lines,
        "uses": uses,
    })

    impact: list[dict] = []
    before_sigs = _pop_signatures(ev.agent, abs_path)
    if before_sigs is not None:
        breaking = symbols.breaking_symbols(
            before_sigs, symbols.signatures(rel, after)
        )
        if breaking:
            res = common.call("POST", "/v1/impact", room, {
                "path": rel,
                "symbols": breaking[:500],
            })
            impact = res.get("impact") or []
            parts = []
            for item in impact:
                files = item.get("files") or []
                if not files:
                    continue
                verb = "calls" if len(files) == 1 else "call"
                parts.append(
                    f"{item['symbol']}() signature changed; {', '.join(files)} {verb} it."
                )
            if parts:
                return (
                    True,
                    " ".join(parts) + " Update callers or confirm they're fine.",
                    impact,
                )
    return True, "", impact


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


def _write_log(entry: dict) -> None:
    log_path = os.environ.get("TANDEM_LOG")
    if not log_path:
        return
    try:
        p = Path(log_path).expanduser()
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError:
        pass


def _emit(out: dict | None) -> str:
    if out is None:
        return ""
    text = json.dumps(out)
    sys.stdout.write(text)
    return text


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
    adapter_name = "claude-code"
    event_kind: Literal["pre", "post"] = "pre"
    logged_file = ""
    advisories: list[dict] = []
    impact: list[dict] = []
    sent = ""
    try:
        args = _parse_args(argv)
        adapter_name = args.agent
        adapter = get_adapter(adapter_name)
        raw_text = sys.stdin.read()
        _dump_stdin(raw_text)
        raw = json.loads(raw_text)
        event_kind = _infer_event_kind(raw)

        if common.CFG.mode == "off":
            sent = _emit(adapter.format_decision(event_kind, allow=True))
            return

        ev = adapter.parse(raw) if isinstance(raw, dict) else None
        if ev is None:
            sent = _emit(adapter.format_decision(event_kind, allow=True))
            return

        event_kind = ev.event
        logged_file = ev.file_path
        cwd = Path(ev.cwd)
        abs_path = (cwd / ev.file_path).resolve()
        root = common.repo_root(abs_path.parent if abs_path.parent.exists() else cwd)
        if root is None:
            sent = _emit(adapter.format_decision(event_kind, allow=True))
            return

        try:
            rel = abs_path.relative_to(root).as_posix()
        except ValueError:
            sent = _emit(adapter.format_decision(event_kind, allow=True))
            return

        logged_file = rel
        if ev.event == "pre":
            allow, reason, advisories = pre(ev, root, rel, abs_path)
        else:
            allow, reason, impact = post(ev, root, rel, abs_path)
        sent = _emit(
            adapter.format_decision(
                event_kind, allow=allow, reason=reason, tool_result=ev.result
            )
        )
    except Exception as exc:  # fail open, never block coding
        if os.environ.get("TANDEM_DEBUG"):
            print(f"tandem hook error: {exc!r}", file=sys.stderr)
        if adapter is not None:
            sent = _emit(adapter.format_decision(event_kind, allow=True))
    finally:
        _write_log({
            "ts": datetime.now(timezone.utc).isoformat(),
            "adapter": adapter_name,
            "event": event_kind,
            "file": logged_file,
            "advisories": advisories,
            "impact": impact,
            "sent": sent,
        })


if __name__ == "__main__":
    main()
    sys.exit(0)
