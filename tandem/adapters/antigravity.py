"""Antigravity PreToolUse / PostToolUse hook adapter."""
from __future__ import annotations

from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from tandem.adapters import HookEvent

MATCHER = (
    "edit_file|write_file|replace_file_content|multi_replace_file_content|write_to_file"
)
_EVENTS: dict[str, Literal["pre", "post"]] = {
    "PreToolUse": "pre",
    "PostToolUse": "post",
}


def parse(raw: dict) -> HookEvent | None:
    from tandem.adapters import HookEvent

    event = _EVENTS.get(raw.get("hookEventName", ""))
    if event is None:
        return None
    if event == "post" and raw.get("error"):
        return None

    tc = raw.get("toolCall") or {}
    tool = tc.get("name", "")
    args = tc.get("args") or {}

    file_path: str | None = None
    old_snippets: list[str] = []
    new_snippets: list[str] | None = None
    content = ""

    if tool == "edit_file":
        file_path = args.get("Path")
        edits = args.get("Edits")
        if isinstance(edits, list) and edits:
            items = [e for e in edits if isinstance(e, dict)]
            old_snippets = [e.get("Target", "") for e in items]
            new_snippets = [e.get("Replacement", "") for e in items]
        else:
            old_snippets = [args.get("Target", "")]
            new_snippets = [args.get("Replacement", "")]
    elif tool == "write_file":
        file_path = args.get("Path")
        raw_content = args.get("Content", "")
        if args.get("Append"):
            new_snippets = [raw_content]
        else:
            new_snippets = None
            content = raw_content
    elif tool == "replace_file_content":
        file_path = args.get("TargetFile")
        old_snippets = [args.get("TargetContent", "")]
        new_snippets = [args.get("ReplacementContent", "")]
    elif tool == "multi_replace_file_content":
        file_path = args.get("TargetFile")
        chunks = [c for c in (args.get("ReplacementChunks") or []) if isinstance(c, dict)]
        old_snippets = [c.get("TargetContent", "") for c in chunks]
        new_snippets = [c.get("ReplacementContent", "") for c in chunks]
    elif tool == "write_to_file":
        file_path = args.get("TargetFile")
        new_snippets = None
        content = args.get("CodeContent", "")
    else:
        return None

    if not file_path:
        return None

    ws = raw.get("workspacePaths")
    cwd = raw.get("cwd") or (ws[0] if isinstance(ws, list) and ws else ".")

    return HookEvent(
        agent=raw.get("conversationId") or "unknown",
        event=event,
        tool=tool,
        file_path=file_path,
        old_snippets=old_snippets,
        new_snippets=new_snippets,
        cwd=cwd,
        content=content,
        result=str(raw.get("result") or ""),
    )


def format_decision(
    event: Literal["pre", "post"],
    allow: bool,
    reason: str = "",
    tool_result: str = "",
) -> dict | None:
    if event == "post":
        if reason:
            msg = f"{tool_result}\n\n{reason}" if tool_result else reason
            return {"overwriteResult": msg}
        return {}
    if allow:
        return {"decision": "allow"}
    return {"decision": "deny", "reason": reason}
