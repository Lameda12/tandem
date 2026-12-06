"""End-to-end tests for indexing, signature diffing, and PostToolUse impact warnings."""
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
    db_path = tmp_path_factory.mktemp("tandem_impact_db") / "tandem.db"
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
    (repo / "a.py").write_text("def login(user):\n    return True\n")
    (repo / "b.py").write_text('from a import login\n\nlogin("alice")\n')
    subprocess.run(["git", "add", "a.py", "b.py"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    return repo.resolve()


def _run_hook(
    agent: str,
    payload: dict,
    tandem_url: str,
    cwd: Path,
    cache_dir: Path,
    timeout: str = "1.5",
    log_path: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "TANDEM_URL": tandem_url,
        "TANDEM_TIMEOUT": timeout,
        "TANDEM_CACHE_DIR": str(cache_dir),
        "PYTHONPATH": str(REPO_ROOT),
    }
    if log_path is not None:
        env["TANDEM_LOG"] = str(log_path)
    return subprocess.run(
        [sys.executable, "-m", "tandem.hook", "--agent", agent],
        input=json.dumps(payload),
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _run_cli(args: list[str], tandem_url: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "TANDEM_URL": tandem_url,
        "PYTHONPATH": str(REPO_ROOT),
    }
    return subprocess.run(
        [os.path.abspath(sys.executable), "-m", "tandem.cli", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_impact_warning_claude_code_and_antigravity(
    tandem_server: str, temp_repo: Path, tmp_path: Path
) -> None:
    cache_dir = tmp_path / "cache"
    a_py = temp_repo / "a.py"

    idx = _run_cli(["index"], tandem_server, temp_repo)
    assert idx.returncode == 0, idx.stderr
    assert "indexed 2 file(s)" in idx.stdout

    # --- Claude Code: breaking signature change warns via additionalContext ---
    old_sig = "def login(user):\n    return True"
    new_sig = "def login(user, password):\n    return bool(user and password)"

    cc_pre = _run_hook(
        "claude-code",
        {
            "session_id": "cc-impact-1",
            "hook_event_name": "PreToolUse",
            "tool_name": "Edit",
            "cwd": str(temp_repo),
            "tool_input": {
                "file_path": str(a_py),
                "old_string": old_sig,
                "new_string": new_sig,
            },
        },
        tandem_server,
        temp_repo,
        cache_dir,
    )
    assert cc_pre.returncode == 0
    assert cc_pre.stdout == ""

    a_py.write_text(new_sig + "\n")
    cc_post = _run_hook(
        "claude-code",
        {
            "session_id": "cc-impact-1",
            "hook_event_name": "PostToolUse",
            "tool_name": "Edit",
            "cwd": str(temp_repo),
            "tool_input": {
                "file_path": str(a_py),
                "old_string": old_sig,
                "new_string": new_sig,
            },
        },
        tandem_server,
        temp_repo,
        cache_dir,
    )
    assert cc_post.returncode == 0
    cc_out = json.loads(cc_post.stdout)["hookSpecificOutput"]
    assert cc_out["hookEventName"] == "PostToolUse"
    assert "login()" in cc_out["additionalContext"]
    assert "b.py" in cc_out["additionalContext"]
    assert "Update callers or confirm they're fine." in cc_out["additionalContext"]

    # Claude Code body-only edit produces no impact warning
    body_new = "def login(user, password):\n    return bool(password)"
    cc_pre_body = _run_hook(
        "claude-code",
        {
            "session_id": "cc-impact-1",
            "hook_event_name": "PreToolUse",
            "tool_name": "Edit",
            "cwd": str(temp_repo),
            "tool_input": {
                "file_path": str(a_py),
                "old_string": new_sig,
                "new_string": body_new,
            },
        },
        tandem_server,
        temp_repo,
        cache_dir,
    )
    assert cc_pre_body.returncode == 0
    a_py.write_text(body_new + "\n")
    cc_post_body = _run_hook(
        "claude-code",
        {
            "session_id": "cc-impact-1",
            "hook_event_name": "PostToolUse",
            "tool_name": "Edit",
            "cwd": str(temp_repo),
            "tool_input": {
                "file_path": str(a_py),
                "old_string": new_sig,
                "new_string": body_new,
            },
        },
        tandem_server,
        temp_repo,
        cache_dir,
    )
    assert cc_post_body.returncode == 0
    assert cc_post_body.stdout == ""

    # --- Antigravity: breaking signature change warns via overwriteResult ---
    agy_new = "def login(username: str, password: str) -> bool:\n    return bool(password)"
    agy_pre = _run_hook(
        "antigravity",
        {
            "conversationId": "agy-impact-1",
            "hookEventName": "PreToolUse",
            "cwd": str(temp_repo),
            "toolCall": {
                "id": "c1",
                "name": "edit_file",
                "args": {
                    "Path": str(a_py),
                    "Target": body_new,
                    "Replacement": agy_new,
                },
            },
        },
        tandem_server,
        temp_repo,
        cache_dir,
    )
    assert agy_pre.returncode == 0
    # First edit after cc-impact-1 triggers same_file deny; retry allows.
    assert json.loads(agy_pre.stdout)["decision"] == "deny"

    agy_pre_retry = _run_hook(
        "antigravity",
        {
            "conversationId": "agy-impact-1",
            "hookEventName": "PreToolUse",
            "cwd": str(temp_repo),
            "toolCall": {
                "id": "c2",
                "name": "edit_file",
                "args": {
                    "Path": str(a_py),
                    "Target": body_new,
                    "Replacement": agy_new,
                },
            },
        },
        tandem_server,
        temp_repo,
        cache_dir,
    )
    assert agy_pre_retry.returncode == 0
    assert json.loads(agy_pre_retry.stdout) == {"decision": "allow"}

    a_py.write_text(agy_new + "\n")
    agy_post = _run_hook(
        "antigravity",
        {
            "conversationId": "agy-impact-1",
            "hookEventName": "PostToolUse",
            "cwd": str(temp_repo),
            "error": "",
            "result": "Made 1 replacement in a.py.",
            "toolCall": {
                "id": "c2",
                "name": "edit_file",
                "args": {
                    "Path": str(a_py),
                    "Target": body_new,
                    "Replacement": agy_new,
                },
            },
        },
        tandem_server,
        temp_repo,
        cache_dir,
    )
    assert agy_post.returncode == 0
    agy_out = json.loads(agy_post.stdout)
    assert "Made 1 replacement in a.py." in agy_out["overwriteResult"]
    assert "login()" in agy_out["overwriteResult"]
    assert "b.py" in agy_out["overwriteResult"]
    assert "Update callers or confirm they're fine." in agy_out["overwriteResult"]

    # Antigravity body-only edit returns {}
    agy_body = "def login(username: str, password: str) -> bool:\n    return bool(username and password)"
    _run_hook(
        "antigravity",
        {
            "conversationId": "agy-impact-1",
            "hookEventName": "PreToolUse",
            "cwd": str(temp_repo),
            "toolCall": {
                "id": "c3",
                "name": "edit_file",
                "args": {
                    "Path": str(a_py),
                    "Target": agy_new,
                    "Replacement": agy_body,
                },
            },
        },
        tandem_server,
        temp_repo,
        cache_dir,
    )
    a_py.write_text(agy_body + "\n")
    agy_post_body = _run_hook(
        "antigravity",
        {
            "conversationId": "agy-impact-1",
            "hookEventName": "PostToolUse",
            "cwd": str(temp_repo),
            "error": "",
            "result": "Made 1 replacement in a.py.",
            "toolCall": {
                "id": "c3",
                "name": "edit_file",
                "args": {
                    "Path": str(a_py),
                    "Target": agy_new,
                    "Replacement": agy_body,
                },
            },
        },
        tandem_server,
        temp_repo,
        cache_dir,
    )
    assert agy_post_body.returncode == 0
    assert json.loads(agy_post_body.stdout) == {}


def test_incremental_git_hook_index_and_init_and_fail_open(
    tandem_server: str, temp_repo: Path, tmp_path: Path
) -> None:
    cache_dir = tmp_path / "cache2"
    a_py = temp_repo / "a.py"
    c_py = temp_repo / "c.py"

    # tandem init indexes tracked files when server is reachable
    init_res = _run_cli(["init", "--url", tandem_server], tandem_server, temp_repo)
    assert init_res.returncode == 0, init_res.stderr
    assert "indexed 2 file(s)" in init_res.stdout

    # Add c.py via git commit -> post-commit hook incrementally indexes c.py
    c_py.write_text('from a import login\n\nlogin("carol")\n')
    subprocess.run(["git", "add", "c.py"], cwd=temp_repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "add c"],
        cwd=temp_repo,
        env={**os.environ, "TANDEM_URL": tandem_server},
        check=True,
        capture_output=True,
    )

    old_a = a_py.read_text()
    new_a = "def login(user, mfa=True):\n    return True\n"
    _run_hook(
        "claude-code",
        {
            "session_id": "cc-idx",
            "hook_event_name": "PreToolUse",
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
        cache_dir,
    )
    a_py.write_text(new_a)
    post_both = _run_hook(
        "claude-code",
        {
            "session_id": "cc-idx",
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
        cache_dir,
    )
    ctx_both = json.loads(post_both.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "b.py" in ctx_both
    assert "c.py" in ctx_both
    assert "call it." in ctx_both

    # Delete c.py via git commit -> post-commit hook removes c.py from index
    subprocess.run(["git", "rm", "c.py"], cwd=temp_repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "remove c"],
        cwd=temp_repo,
        env={**os.environ, "TANDEM_URL": tandem_server},
        check=True,
        capture_output=True,
    )

    newer_a = "def login(user, mfa=False, audit=True):\n    return True\n"
    _run_hook(
        "claude-code",
        {
            "session_id": "cc-idx",
            "hook_event_name": "PreToolUse",
            "tool_name": "Edit",
            "cwd": str(temp_repo),
            "tool_input": {
                "file_path": str(a_py),
                "old_string": new_a,
                "new_string": newer_a,
            },
        },
        tandem_server,
        temp_repo,
        cache_dir,
    )
    a_py.write_text(newer_a)
    post_one = _run_hook(
        "claude-code",
        {
            "session_id": "cc-idx",
            "hook_event_name": "PostToolUse",
            "tool_name": "Edit",
            "cwd": str(temp_repo),
            "tool_input": {
                "file_path": str(a_py),
                "old_string": new_a,
                "new_string": newer_a,
            },
        },
        tandem_server,
        temp_repo,
        cache_dir,
    )
    ctx_one = json.loads(post_one.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "b.py" in ctx_one
    assert "c.py" not in ctx_one
    assert "calls it." in ctx_one

    # Fail-open on PostToolUse when server is down even after a breaking signature edit
    closed_port = _free_port()
    down_url = f"http://127.0.0.1:{closed_port}"
    newest_a = "def login(uid: int):\n    return True\n"
    for agent, sess_key in [("claude-code", "session_id"), ("antigravity", "conversationId")]:
        payload_pre = (
            {
                "session_id": "cc-down",
                "hook_event_name": "PreToolUse",
                "tool_name": "Edit",
                "cwd": str(temp_repo),
                "tool_input": {"file_path": str(a_py), "old_string": newer_a, "new_string": newest_a},
            }
            if agent == "claude-code"
            else {
                "conversationId": "agy-down",
                "hookEventName": "PreToolUse",
                "cwd": str(temp_repo),
                "toolCall": {
                    "name": "edit_file",
                    "args": {"Path": str(a_py), "Target": newer_a, "Replacement": newest_a},
                },
            }
        )
        _run_hook(agent, payload_pre, down_url, temp_repo, cache_dir, timeout="0.3")
        a_py.write_text(newest_a)
        payload_post = dict(payload_pre)
        payload_post["hook_event_name" if agent == "claude-code" else "hookEventName"] = "PostToolUse"
        if agent == "antigravity":
            payload_post["result"] = "Made 1 replacement."
        res_down = _run_hook(agent, payload_post, down_url, temp_repo, cache_dir, timeout="0.3")
        assert res_down.returncode == 0
        if agent == "claude-code":
            assert res_down.stdout == ""
        else:
            assert json.loads(res_down.stdout) == {}


def test_tandem_log_records_pre_post_and_fails_open(
    tandem_server: str, temp_repo: Path, tmp_path: Path
) -> None:
    cache_dir = tmp_path / "log_cache"
    log_file = tmp_path / "logs" / "tandem.log"
    a_py = temp_repo / "a.py"

    idx = _run_cli(["index"], tandem_server, temp_repo)
    assert idx.returncode == 0, idx.stderr

    # Agent A edits a.py so Agent B gets a same_file advisory
    old_a = a_py.read_text()
    mid_a = "def login(user):\n    return bool(user)\n"
    a_py.write_text(mid_a)
    r_post_a = _run_hook(
        "claude-code",
        {
            "session_id": "cc-log-a",
            "hook_event_name": "PostToolUse",
            "tool_name": "Edit",
            "cwd": str(temp_repo),
            "tool_input": {"file_path": str(a_py), "old_string": old_a, "new_string": mid_a},
        },
        tandem_server,
        temp_repo,
        cache_dir,
        log_path=log_file,
    )
    assert r_post_a.returncode == 0

    # Agent B (antigravity): PreToolUse denied, retry allowed, then breaking PostToolUse impact
    new_a = "def login(user, password):\n    return bool(user and password)\n"
    agy_pre_payload = {
        "conversationId": "agy-log-b",
        "hookEventName": "PreToolUse",
        "cwd": str(temp_repo),
        "toolCall": {
            "id": "call_log_1",
            "name": "edit_file",
            "args": {"Path": str(a_py), "Target": mid_a, "Replacement": new_a},
        },
    }
    r_deny = _run_hook(
        "antigravity", agy_pre_payload, tandem_server, temp_repo, cache_dir, log_path=log_file
    )
    assert json.loads(r_deny.stdout)["decision"] == "deny"

    r_allow = _run_hook(
        "antigravity", agy_pre_payload, tandem_server, temp_repo, cache_dir, log_path=log_file
    )
    assert json.loads(r_allow.stdout) == {"decision": "allow"}

    a_py.write_text(new_a)
    r_impact = _run_hook(
        "antigravity",
        {
            **agy_pre_payload,
            "hookEventName": "PostToolUse",
            "error": "",
            "result": "Made 1 replacement in a.py.",
        },
        tandem_server,
        temp_repo,
        cache_dir,
        log_path=log_file,
    )
    assert "b.py" in json.loads(r_impact.stdout)["overwriteResult"]

    entries = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
    assert len(entries) == 4
    for entry in entries:
        assert set(entry) == {"ts", "adapter", "event", "file", "advisories", "impact", "sent"}

    assert entries[0]["adapter"] == "claude-code"
    assert entries[0]["event"] == "post"
    assert entries[0]["file"] == "a.py"
    assert entries[0]["sent"] == r_post_a.stdout

    assert entries[1]["adapter"] == "antigravity"
    assert entries[1]["event"] == "pre"
    assert entries[1]["file"] == "a.py"
    assert any(a["kind"] == "same_file" for a in entries[1]["advisories"])
    assert entries[1]["impact"] == []
    assert entries[1]["sent"] == r_deny.stdout

    assert entries[2]["adapter"] == "antigravity"
    assert entries[2]["event"] == "pre"
    assert entries[2]["sent"] == r_allow.stdout

    assert entries[3]["adapter"] == "antigravity"
    assert entries[3]["event"] == "post"
    assert entries[3]["file"] == "a.py"
    assert entries[3]["advisories"] == []
    assert entries[3]["impact"] == [{"symbol": "login", "files": ["b.py"]}]
    assert entries[3]["sent"] == r_impact.stdout

    # Unwritable TANDEM_LOG fails open silently
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("x")
    r_bad_log = _run_hook(
        "antigravity",
        agy_pre_payload,
        tandem_server,
        temp_repo,
        cache_dir,
        log_path=blocker / "tandem.log",
    )
    assert r_bad_log.returncode == 0
    assert json.loads(r_bad_log.stdout) == {"decision": "allow"}
