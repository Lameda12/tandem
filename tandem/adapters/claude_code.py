"""Claude Code PreToolUse / PostToolUse hook adapter."""
from __future__ import annotations

from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from tandem.adapters import HookEvent

EDIT_TOOLS = {"Edit", "Write", "MultiEdit"}
MATCHER = "Edit|Write|MultiEdit"
_EVENTS: dict[str, Literal["pre", "post"]] = {
    "PreToolUse": "pre",
    "PostToolUse": "post",
}


def parse(raw: dict) -> HookEvent | None:
    from tandem.adapters import HookEvent

    event = _EVENTS.get(raw.get("hook_event_name", ""))
    tool = raw.get("tool_name", "")
    if event is None or tool not in EDIT_TOOLS:
        return None

    ti = raw.get("tool_input") or {}
    file_path = ti.get("file_path")
    if not file_path:
        return None

    if tool == "Write":
        old_snippets: list[str] = []
        new_snippets: list[str] | None = None
        content = ti.get("content", "")
    elif tool == "MultiEdit":
        edits = [e for e in (ti.get("edits") or []) if isinstance(e, dict)]
        old_snippets = [e.get("old_string", "") for e in edits]
        new_snippets = [e.get("new_string", "") for e in edits]
        content = ""
    else:  # Edit
        old_snippets = [ti.get("old_string", "")]
        new_snippets = [ti.get("new_string", "")]
        content = ""

    return HookEvent(
        agent=raw.get("session_id") or "unknown",
        event=event,
        tool=tool,
        file_path=file_path,
        old_snippets=old_snippets,
        new_snippets=new_snippets,
        cwd=raw.get("cwd") or ".",
        content=content,
    )


def format_decision(
    event: Literal["pre", "post"],
    allow: bool,
    reason: str = "",
    tool_result: str = "",
) -> dict | None:
    if event == "pre" and not allow:
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        }
    if event == "post" and reason:
        return {
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "additionalContext": reason,
            }
        }
    return None
