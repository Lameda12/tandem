"""End-to-end tests for tandem server and agent hooks."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_ready(url: str, proc: subprocess.Popen[str]) -> None:
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            out, err = proc.communicate()
            raise RuntimeError(f"server exited early ({proc.returncode}): {out}\n{err}")
        try:
            with urllib.request.urlopen(f"{url}/healthz", timeout=0.5) as resp:
                if resp.status == 200:
                    return
        except (urllib.error.URLError, TimeoutError, OSError):
            time.sleep(0.1)
    raise RuntimeError(f"server did not become ready at {url}")


@pytest.fixture(scope="module")
def tandem_server(tmp_path_factory: pytest.TempPathFactory) -> str:
    db_path = tmp_path_factory.mktemp("tandem_db") / "tandem.db"
    port = _free_port()
    url = f"http://127.0.0.1:{port}"
    env = {
        **os.environ,
        "TANDEM_DB": str(db_path),
        "PYTHONPATH": str(REPO_ROOT),
    }
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "tandem.server:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=str(REPO_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_ready(url, proc)
        yield url
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


@pytest.fixture()
def temp_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Alice"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "alice@example.com"], cwd=repo, check=True)
    (repo / "a.py").write_text("def login(user):\n    return f'hi {user}'\n")
    (repo / "b.py").write_text("from a import login\n\ndef greet():\n    return login('alice')\n")
    subprocess.run(["git", "add", "a.py", "b.py"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    return repo


def _run_hook(
    agent: str,
    payload: dict,
    tandem_url: str,
    cwd: Path,
    timeout: str = "1.5",
) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "TANDEM_URL": tandem_url,
        "TANDEM_TIMEOUT": timeout,
        "PYTHONPATH": str(REPO_ROOT),
    }
    return subprocess.run(
        [sys.executable, "-m", "tandem.hook", "--agent", agent],
        input=json.dumps(payload),
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_claude_code_same_file_and_symbol_and_fail_open(
    tandem_server: str, temp_repo: Path
) -> None:
    a_py = temp_repo / "a.py"
    b_py = temp_repo / "b.py"

    # Agent A edits a.py and reports PostToolUse
    old_a = "def login(user):\n    return f'hi {user}'"
    new_a = "def login(user, token=None):\n    return f'hi {user}'"
    a_py.write_text(new_a + "\n")
    post_a = _run_hook(
        "claude-code",
        {
            "session_id": "session-a",
            "hook_event_name": "PostToolUse",
            "tool_name": "Edit",
            "cwd": str(temp_repo),
            "tool_input": {
                "file_path": str(a_py),
                "old_string": old_a,
                "new_string": new_a,
            },
        },
        tandem_server,
        temp_repo,
    )
    assert post_a.returncode == 0
    assert post_a.stdout == ""

    # Agent B edits a.py: first attempt denied, retry allowed
    pre_b_a_1 = _run_hook(
        "claude-code",
        {
            "session_id": "session-b",
            "hook_event_name": "PreToolUse",
            "tool_name": "Edit",
            "cwd": str(temp_repo),
            "tool_input": {
                "file_path": str(a_py),
                "old_string": new_a,
                "new_string": "def login(user, token=None):\n    return user",
            },
        },
        tandem_server,
        temp_repo,
    )
    assert pre_b_a_1.returncode == 0
    out_1 = json.loads(pre_b_a_1.stdout)
    hook_out = out_1["hookSpecificOutput"]
    assert hook_out["hookEventName"] == "PreToolUse"
    assert hook_out["permissionDecision"] == "deny"
    assert "a.py" in hook_out["permissionDecisionReason"]
    assert "[high]" in hook_out["permissionDecisionReason"]

    pre_b_a_2 = _run_hook(
        "claude-code",
        {
            "session_id": "session-b",
            "hook_event_name": "PreToolUse",
            "tool_name": "Edit",
            "cwd": str(temp_repo),
            "tool_input": {
                "file_path": str(a_py),
                "old_string": new_a,
                "new_string": "def login(user, token=None):\n    return user",
            },
        },
        tandem_server,
        temp_repo,
    )
    assert pre_b_a_2.returncode == 0
    assert pre_b_a_2.stdout == ""

    # Agent B edits b.py (uses login): medium symbol advisory, then retry allowed
    pre_b_b_1 = _run_hook(
        "claude-code",
        {
            "session_id": "session-b",
            "hook_event_name": "PreToolUse",
            "tool_name": "Edit",
            "cwd": str(temp_repo),
            "tool_input": {
                "file_path": str(b_py),
                "old_string": "return login('alice')",
                "new_string": "return login('bob')",
            },
        },
        tandem_server,
        temp_repo,
    )
    assert pre_b_b_1.returncode == 0
    out_b = json.loads(pre_b_b_1.stdout)
    hook_out_b = out_b["hookSpecificOutput"]
    assert hook_out_b["permissionDecision"] == "deny"
    assert "[medium]" in hook_out_b["permissionDecisionReason"]
    assert "login" in hook_out_b["permissionDecisionReason"]

    pre_b_b_2 = _run_hook(
        "claude-code",
        {
            "session_id": "session-b",
            "hook_event_name": "PreToolUse",
            "tool_name": "Edit",
            "cwd": str(temp_repo),
            "tool_input": {
                "file_path": str(b_py),
                "old_string": "return login('alice')",
                "new_string": "return login('bob')",
            },
        },
        tandem_server,
        temp_repo,
    )
    assert pre_b_b_2.returncode == 0
    assert pre_b_b_2.stdout == ""

    # Server down: hook exits 0 with empty stdout
    closed_port = _free_port()
    down_res = _run_hook(
        "claude-code",
        {
            "session_id": "session-b",
            "hook_event_name": "PreToolUse",
            "tool_name": "Edit",
            "cwd": str(temp_repo),
            "tool_input": {
                "file_path": str(a_py),
                "old_string": new_a,
                "new_string": "def login(user):\n    return user",
            },
        },
        f"http://127.0.0.1:{closed_port}",
        temp_repo,
        timeout="0.5",
    )
    assert down_res.returncode == 0
    assert down_res.stdout == ""


def test_antigravity_and_cross_agent_coordination(
    tandem_server: str, temp_repo: Path
) -> None:
    a_py = temp_repo / "a.py"
    b_py = temp_repo / "b.py"

    # Claude Code agent A edits a.py
    old_a = "def login(user):\n    return f'hi {user}'"
    new_a = "def login(user, mfa=True):\n    return f'hi {user}'"
    a_py.write_text(new_a + "\n")
    post_cc = _run_hook(
        "claude-code",
        {
            "session_id": "cc-agent-a",
            "hook_event_name": "PostToolUse",
            "tool_name": "Edit",
            "cwd": str(temp_repo),
            "tool_input": {
                "file_path": str(a_py),
                "old_string": old_a,
                "new_string": new_a,
            },
        },
        tandem_server,
        temp_repo,
    )
    assert post_cc.returncode == 0

    # Antigravity agent B tries edit_file on a.py -> denied once, retry allowed
    agy_pre_a_1 = _run_hook(
        "antigravity",
        {
            "conversationId": "agy-conv-b",
            "hookEventName": "PreToolUse",
            "cwd": str(temp_repo),
            "toolCall": {
                "id": "call_1",
                "name": "edit_file",
                "args": {
                    "Path": str(a_py),
                    "Target": new_a,
                    "Replacement": "def login(user, mfa=True):\n    return user",
                },
            },
        },
        tandem_server,
        temp_repo,
    )
    assert agy_pre_a_1.returncode == 0
    out_a1 = json.loads(agy_pre_a_1.stdout)
    assert out_a1["decision"] == "deny"
    assert "[high]" in out_a1["reason"]
    assert "a.py" in out_a1["reason"]

    agy_pre_a_2 = _run_hook(
        "antigravity",
        {
            "conversationId": "agy-conv-b",
            "hookEventName": "PreToolUse",
            "cwd": str(temp_repo),
            "toolCall": {
                "id": "call_2",
                "name": "edit_file",
                "args": {
                    "Path": str(a_py),
                    "Target": new_a,
                    "Replacement": "def login(user, mfa=True):\n    return user",
                },
            },
        },
        tandem_server,
        temp_repo,
    )
    assert agy_pre_a_2.returncode == 0
    assert json.loads(agy_pre_a_2.stdout) == {"decision": "allow"}

    # Antigravity agent B edits b.py (uses login) -> medium symbol advisory
    agy_pre_b = _run_hook(
        "antigravity",
        {
            "conversationId": "agy-conv-b",
            "hookEventName": "PreToolUse",
            "cwd": str(temp_repo),
            "toolCall": {
                "id": "call_3",
                "name": "edit_file",
                "args": {
                    "Path": str(b_py),
                    "Target": "return login('alice')",
                    "Replacement": "return login('bob')",
                },
            },
        },
        tandem_server,
        temp_repo,
    )
    assert agy_pre_b.returncode == 0
    out_b = json.loads(agy_pre_b.stdout)
    assert out_b["decision"] == "deny"
    assert "[medium]" in out_b["reason"]
    assert "login" in out_b["reason"]

    # Antigravity PostToolUse on b.py returns {} and reports greet symbol to server
    old_b = "def greet():\n    return login('alice')"
    new_b = "def greet():\n    return login('bob')"
    b_py.write_text("from a import login\n\n" + new_b + "\n")
    agy_post_b = _run_hook(
        "antigravity",
        {
            "conversationId": "agy-conv-b",
            "hookEventName": "PostToolUse",
            "cwd": str(temp_repo),
            "toolCall": {
                "id": "call_4",
                "name": "edit_file",
                "args": {
                    "Path": str(b_py),
                    "Target": old_b,
                    "Replacement": new_b,
                },
            },
        },
        tandem_server,
        temp_repo,
    )
    assert agy_post_b.returncode == 0
    assert json.loads(agy_post_b.stdout) == {}

    # Claude Code agent A now sees b.py edit from Antigravity
    cc_pre_b = _run_hook(
        "claude-code",
        {
            "session_id": "cc-agent-a",
            "hook_event_name": "PreToolUse",
            "tool_name": "Edit",
            "cwd": str(temp_repo),
            "tool_input": {
                "file_path": str(b_py),
                "old_string": new_b,
                "new_string": "def greet():\n    return login('charlie')",
            },
        },
        tandem_server,
        temp_repo,
    )
    assert cc_pre_b.returncode == 0
    cc_out = json.loads(cc_pre_b.stdout)
    assert cc_out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "b.py" in cc_out["hookSpecificOutput"]["permissionDecisionReason"]

    # Antigravity server down: PreToolUse fails open with {"decision": "allow"}
    closed_port = _free_port()
    agy_down = _run_hook(
        "antigravity",
        {
            "conversationId": "agy-conv-b",
            "hookEventName": "PreToolUse",
            "cwd": str(temp_repo),
            "toolCall": {
                "id": "call_5",
                "name": "edit_file",
                "args": {
                    "Path": str(a_py),
                    "Target": new_a,
                    "Replacement": "def login(user):\n    return user",
                },
            },
        },
        f"http://127.0.0.1:{closed_port}",
        temp_repo,
        timeout="0.5",
    )
    assert agy_down.returncode == 0
    assert json.loads(agy_down.stdout) == {"decision": "allow"}


def test_tandem_dump_appends_raw_stdin(tmp_path: Path, temp_repo: Path) -> None:
    dump_file = tmp_path / "nested" / "hook-dump.jsonl"
    closed_port = _free_port()
    env = {
        **os.environ,
        "TANDEM_URL": f"http://127.0.0.1:{closed_port}",
        "TANDEM_TIMEOUT": "0.2",
        "TANDEM_DUMP": str(dump_file),
        "TANDEM_MODE": "off",
        "PYTHONPATH": str(REPO_ROOT),
    }

    p1 = {"conversationId": "c1", "hookEventName": "PreToolUse", "toolCall": {"name": "edit_file"}}
    p2 = {"session_id": "s1", "hook_event_name": "PostToolUse", "tool_name": "Edit"}

    res1 = subprocess.run(
        [sys.executable, "-m", "tandem.hook", "--agent", "antigravity"],
        input=json.dumps(p1),
        cwd=str(temp_repo),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res1.returncode == 0
    assert json.loads(res1.stdout) == {"decision": "allow"}

    res2 = subprocess.run(
        [sys.executable, "-m", "tandem.hook", "--agent", "claude-code"],
        input=json.dumps(p2),
        cwd=str(temp_repo),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res2.returncode == 0
    assert res2.stdout == ""

    lines = dump_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0]) == p1
    assert json.loads(lines[1]) == p2
