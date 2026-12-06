"""Unit tests for Claude Code and Antigravity hook adapters."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from tandem.adapters import HookEvent, antigravity, claude_code, get_adapter

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def test_get_adapter() -> None:
    assert get_adapter("claude-code") is claude_code
    assert get_adapter("claude_code") is claude_code
    assert get_adapter("antigravity") is antigravity
    with pytest.raises(ValueError, match="unknown adapter"):
        get_adapter("unknown-agent")


def test_claude_code_parse_edit_write_multiedit() -> None:
    edit_ev = claude_code.parse({
        "session_id": "s1",
        "hook_event_name": "PreToolUse",
        "tool_name": "Edit",
        "cwd": "/repo",
        "tool_input": {
            "file_path": "a.py",
            "old_string": "old",
            "new_string": "new",
        },
    })
    assert edit_ev == HookEvent(
        agent="s1",
        event="pre",
        tool="Edit",
        file_path="a.py",
        old_snippets=["old"],
        new_snippets=["new"],
        cwd="/repo",
        content="",
    )

    write_ev = claude_code.parse({
        "session_id": "s2",
        "hook_event_name": "PostToolUse",
        "tool_name": "Write",
        "cwd": "/repo",
        "tool_input": {
            "file_path": "b.py",
            "content": "print(1)\n",
        },
    })
    assert write_ev == HookEvent(
        agent="s2",
        event="post",
        tool="Write",
        file_path="b.py",
        old_snippets=[],
        new_snippets=None,
        cwd="/repo",
        content="print(1)\n",
    )

    multi_ev = claude_code.parse({
        "session_id": "s3",
        "hook_event_name": "PreToolUse",
        "tool_name": "MultiEdit",
        "tool_input": {
            "file_path": "c.py",
            "edits": [
                {"old_string": "a", "new_string": "b"},
                {"old_string": "c", "new_string": "d"},
            ],
        },
    })
    assert multi_ev == HookEvent(
        agent="s3",
        event="pre",
        tool="MultiEdit",
        file_path="c.py",
        old_snippets=["a", "c"],
        new_snippets=["b", "d"],
        cwd=".",
        content="",
    )


def test_claude_code_ignores_non_edit_and_missing_path() -> None:
    assert claude_code.parse({
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "ls"},
    }) is None
    assert claude_code.parse({
        "hook_event_name": "PreToolUse",
        "tool_name": "Edit",
        "tool_input": {},
    }) is None


def test_claude_code_format_decision() -> None:
    assert claude_code.format_decision("pre", True) is None
    assert claude_code.format_decision("post", True) is None
    assert claude_code.format_decision("post", True, "login() signature changed") == {
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": "login() signature changed",
        }
    }
    assert claude_code.format_decision("pre", False, "conflict") == {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": "conflict",
        }
    }


def test_antigravity_parse_active_tools() -> None:
    single = antigravity.parse({
        "conversationId": "conv-1",
        "hookEventName": "PreToolUse",
        "cwd": "/ws",
        "toolCall": {
            "id": "t1",
            "name": "edit_file",
            "args": {"Path": "/ws/a.py", "Target": "x", "Replacement": "y"},
        },
    })
    assert single == HookEvent(
        agent="conv-1",
        event="pre",
        tool="edit_file",
        file_path="/ws/a.py",
        old_snippets=["x"],
        new_snippets=["y"],
        cwd="/ws",
        content="",
    )

    multi = antigravity.parse({
        "conversationId": "conv-1",
        "hookEventName": "PostToolUse",
        "workspacePaths": ["/ws-fallback"],
        "toolCall": {
            "id": "t2",
            "name": "edit_file",
            "args": {
                "Path": "/ws-fallback/a.py",
                "Edits": [
                    {"Target": "t1", "Replacement": "r1"},
                    {"Target": "t2", "Replacement": "r2"},
                ],
            },
        },
    })
    assert multi == HookEvent(
        agent="conv-1",
        event="post",
        tool="edit_file",
        file_path="/ws-fallback/a.py",
        old_snippets=["t1", "t2"],
        new_snippets=["r1", "r2"],
        cwd="/ws-fallback",
        content="",
    )

    write_full = antigravity.parse({
        "conversationId": "conv-2",
        "hookEventName": "PreToolUse",
        "cwd": "/ws",
        "toolCall": {
            "name": "write_file",
            "args": {"Path": "/ws/new.py", "Content": "def f(): pass\n"},
        },
    })
    assert write_full == HookEvent(
        agent="conv-2",
        event="pre",
        tool="write_file",
        file_path="/ws/new.py",
        old_snippets=[],
        new_snippets=None,
        cwd="/ws",
        content="def f(): pass\n",
    )

    write_append = antigravity.parse({
        "conversationId": "conv-2",
        "hookEventName": "PostToolUse",
        "cwd": "/ws",
        "toolCall": {
            "name": "write_file",
            "args": {"Path": "/ws/log.py", "Content": "x = 1\n", "Append": True},
        },
    })
    assert write_append == HookEvent(
        agent="conv-2",
        event="post",
        tool="write_file",
        file_path="/ws/log.py",
        old_snippets=[],
        new_snippets=["x = 1\n"],
        cwd="/ws",
        content="",
    )


def test_antigravity_parse_legacy_tools_and_error() -> None:
    rep = antigravity.parse({
        "conversationId": "conv-3",
        "hookEventName": "PreToolUse",
        "cwd": "/ws",
        "toolCall": {
            "name": "replace_file_content",
            "args": {
                "TargetFile": "/ws/a.py",
                "TargetContent": "old",
                "ReplacementContent": "new",
            },
        },
    })
    assert rep == HookEvent(
        agent="conv-3",
        event="pre",
        tool="replace_file_content",
        file_path="/ws/a.py",
        old_snippets=["old"],
        new_snippets=["new"],
        cwd="/ws",
        content="",
    )

    mrep = antigravity.parse({
        "conversationId": "conv-3",
        "hookEventName": "PostToolUse",
        "cwd": "/ws",
        "toolCall": {
            "name": "multi_replace_file_content",
            "args": {
                "TargetFile": "/ws/a.py",
                "ReplacementChunks": [
                    {"TargetContent": "a", "ReplacementContent": "b"},
                ],
            },
        },
    })
    assert mrep == HookEvent(
        agent="conv-3",
        event="post",
        tool="multi_replace_file_content",
        file_path="/ws/a.py",
        old_snippets=["a"],
        new_snippets=["b"],
        cwd="/ws",
        content="",
    )

    wtf = antigravity.parse({
        "conversationId": "conv-3",
        "hookEventName": "PreToolUse",
        "cwd": "/ws",
        "toolCall": {
            "name": "write_to_file",
            "args": {"TargetFile": "/ws/b.py", "CodeContent": "pass\n"},
        },
    })
    assert wtf == HookEvent(
        agent="conv-3",
        event="pre",
        tool="write_to_file",
        file_path="/ws/b.py",
        old_snippets=[],
        new_snippets=None,
        cwd="/ws",
        content="pass\n",
    )

    # Failed PostToolUse or non-edit tool returns None
    assert antigravity.parse({
        "conversationId": "conv-3",
        "hookEventName": "PostToolUse",
        "error": "Target not found",
        "toolCall": {
            "name": "edit_file",
            "args": {"Path": "/ws/a.py", "Target": "x", "Replacement": "y"},
        },
    }) is None
    assert antigravity.parse({
        "conversationId": "conv-3",
        "hookEventName": "PreToolUse",
        "toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}},
    }) is None


def test_antigravity_format_decision() -> None:
    assert antigravity.format_decision("pre", True) == {"decision": "allow"}
    assert antigravity.format_decision("pre", False, "busy") == {
        "decision": "deny",
        "reason": "busy",
    }
    assert antigravity.format_decision("post", True) == {}
    assert antigravity.format_decision(
        "post", True, "login() signature changed", tool_result="Made 1 replacement."
    ) == {"overwriteResult": "Made 1 replacement.\n\nlogin() signature changed"}
    assert antigravity.format_decision(
        "post", True, "login() signature changed"
    ) == {"overwriteResult": "login() signature changed"}


def _load_fixture(name: str) -> list[dict]:
    lines = (FIXTURES / name).read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def test_claude_code_captured_fixtures() -> None:
    payloads = _load_fixture("claude_code_captured.jsonl")
    assert len(payloads) == 6
    parsed = [claude_code.parse(p) for p in payloads]

    expected = [
        HookEvent(
            agent="11111111-1111-4111-8111-111111111111",
            event="pre",
            tool="Edit",
            file_path="/private/tmp/tandem-scratch/a.py",
            old_snippets=["def login(user):\n    return True"],
            new_snippets=[
                'def login(user):\n    """Log in user. Return True on success."""\n    return True'
            ],
            cwd="/private/tmp/tandem-scratch",
            content="",
        ),
        HookEvent(
            agent="11111111-1111-4111-8111-111111111111",
            event="post",
            tool="Edit",
            file_path="/private/tmp/tandem-scratch/a.py",
            old_snippets=["def login(user):\n    return True"],
            new_snippets=[
                'def login(user):\n    """Log in user. Return True on success."""\n    return True'
            ],
            cwd="/private/tmp/tandem-scratch",
            content="",
        ),
        HookEvent(
            agent="11111111-1111-4111-8111-111111111111",
            event="pre",
            tool="Write",
            file_path="/private/tmp/tandem-scratch/b.py",
            old_snippets=[],
            new_snippets=None,
            cwd="/private/tmp/tandem-scratch",
            content='from a import login\n\nlogin("alice")\n',
        ),
        HookEvent(
            agent="11111111-1111-4111-8111-111111111111",
            event="post",
            tool="Write",
            file_path="/private/tmp/tandem-scratch/b.py",
            old_snippets=[],
            new_snippets=None,
            cwd="/private/tmp/tandem-scratch",
            content='from a import login\n\nlogin("alice")\n',
        ),
        HookEvent(
            agent="11111111-1111-4111-8111-111111111111",
            event="pre",
            tool="Edit",
            file_path="/private/tmp/tandem-scratch/a.py",
            old_snippets=["def login(user):"],
            new_snippets=["def login(username: str):"],
            cwd="/private/tmp/tandem-scratch",
            content="",
        ),
        HookEvent(
            agent="11111111-1111-4111-8111-111111111111",
            event="post",
            tool="Edit",
            file_path="/private/tmp/tandem-scratch/a.py",
            old_snippets=["def login(user):"],
            new_snippets=["def login(username: str):"],
            cwd="/private/tmp/tandem-scratch",
            content="",
        ),
    ]
    assert parsed == expected


def test_antigravity_captured_fixtures() -> None:
    payloads = _load_fixture("antigravity_captured.jsonl")
    assert len(payloads) == 6
    parsed = [antigravity.parse(p) for p in payloads]

    expected = [
        HookEvent(
            agent="22222222-2222-4222-8222-222222222222",
            event="pre",
            tool="edit_file",
            file_path="/private/tmp/tandem-scratch/a.py",
            old_snippets=["def login(user):\n    return True"],
            new_snippets=[
                'def login(user):\n    """Log in a user."""\n    return True'
            ],
            cwd="/private/tmp/tandem-scratch",
            content="",
        ),
        HookEvent(
            agent="22222222-2222-4222-8222-222222222222",
            event="post",
            tool="edit_file",
            file_path="/private/tmp/tandem-scratch/a.py",
            old_snippets=["def login(user):\n    return True"],
            new_snippets=[
                'def login(user):\n    """Log in a user."""\n    return True'
            ],
            cwd="/private/tmp/tandem-scratch",
            content="",
            result="Made 1 replacement in /private/tmp/tandem-scratch/a.py starting at line 1 (+1/-0 lines).",
        ),
        HookEvent(
            agent="22222222-2222-4222-8222-222222222222",
            event="pre",
            tool="write_file",
            file_path="/private/tmp/tandem-scratch/b.py",
            old_snippets=[],
            new_snippets=None,
            cwd="/private/tmp/tandem-scratch",
            content='from a import login\n\nlogin("alice")\n',
        ),
        HookEvent(
            agent="22222222-2222-4222-8222-222222222222",
            event="post",
            tool="write_file",
            file_path="/private/tmp/tandem-scratch/b.py",
            old_snippets=[],
            new_snippets=None,
            cwd="/private/tmp/tandem-scratch",
            content='from a import login\n\nlogin("alice")\n',
            result="Created file.",
        ),
        HookEvent(
            agent="22222222-2222-4222-8222-222222222222",
            event="pre",
            tool="edit_file",
            file_path="/private/tmp/tandem-scratch/a.py",
            old_snippets=["def login(user):"],
            new_snippets=["def login(username: str) -> bool:"],
            cwd="/private/tmp/tandem-scratch",
            content="",
        ),
        HookEvent(
            agent="22222222-2222-4222-8222-222222222222",
            event="post",
            tool="edit_file",
            file_path="/private/tmp/tandem-scratch/a.py",
            old_snippets=["def login(user):"],
            new_snippets=["def login(username: str) -> bool:"],
            cwd="/private/tmp/tandem-scratch",
            content="",
            result="Made 1 replacement in /private/tmp/tandem-scratch/a.py starting at line 1 (+1/-1 lines).",
        ),
    ]
    assert parsed == expected
