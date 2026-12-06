"""Tests for the git post-commit fallback client."""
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

from tandem import common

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
    db_path = tmp_path_factory.mktemp("tandem_git_db") / "tandem.db"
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
    return repo.resolve()


def _run_git_hook(
    tandem_url: str,
    cwd: Path,
    timeout: str = "1.5",
    agent: str | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "TANDEM_URL": tandem_url,
        "TANDEM_TIMEOUT": timeout,
        "PYTHONPATH": str(REPO_ROOT),
    }
    if agent is not None:
        env["TANDEM_AGENT"] = agent
    return subprocess.run(
        [sys.executable, "-m", "tandem.git_hook"],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _fetch_activity(tandem_url: str, room: str) -> dict:
    req = urllib.request.Request(
        f"{tandem_url}/v1/activity",
        headers={"X-Tandem-Room": room},
    )
    with urllib.request.urlopen(req, timeout=2.0) as resp:
        return json.loads(resp.read())


def test_git_hook_root_modify_delete_and_fail_open(
    tandem_server: str, temp_repo: Path
) -> None:
    room = common.room_id(temp_repo)
    a_py = temp_repo / "a.py"
    b_py = temp_repo / "b.py"

    # 1. Initial (root) commit adds a.py and b.py
    a_py.write_text("def login(user):\n    return True\n\ndef helper():\n    return 1\n")
    b_py.write_text("from a import login\n\ndef greet():\n    return login('alice')\n")
    subprocess.run(["git", "add", "a.py", "b.py"], cwd=temp_repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=temp_repo, check=True, capture_output=True)

    res_init = _run_git_hook(tandem_server, temp_repo)
    assert res_init.returncode == 0
    assert res_init.stdout == ""

    activity = _fetch_activity(tandem_server, room)
    by_path = {e["path"]: e for e in activity["edits"]}
    assert "a.py" in by_path
    assert set(by_path["a.py"]["symbols"]) >= {"login", "helper"}

    # 2. Modify login() in a.py and commit
    a_py.write_text("def login(username: str):\n    return bool(username)\n\ndef helper():\n    return 1\n")
    subprocess.run(["git", "add", "a.py"], cwd=temp_repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "update login"], cwd=temp_repo, check=True, capture_output=True)

    res_mod = _run_git_hook(tandem_server, temp_repo)
    assert res_mod.returncode == 0
    assert res_mod.stdout == ""

    def _run_cc_pre(user: str, session_id: str, file_path: Path, old: str, new: str) -> subprocess.CompletedProcess[str]:
        env = {
            **os.environ,
            "TANDEM_URL": tandem_server,
            "TANDEM_USER": user,
            "PYTHONPATH": str(REPO_ROOT),
        }
        return subprocess.run(
            [sys.executable, "-m", "tandem.hook", "--agent", "claude-code"],
            input=json.dumps({
                "session_id": session_id,
                "hook_event_name": "PreToolUse",
                "tool_name": "Edit",
                "cwd": str(temp_repo),
                "tool_input": {
                    "file_path": str(file_path),
                    "old_string": old,
                    "new_string": new,
                },
            }),
            cwd=str(temp_repo),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    # Alice's own agent (different session_id, same git user.name) gets no advisory
    alice_a = _run_cc_pre("Alice", "cc-alice", a_py, "return 1", "return 2")
    assert alice_a.returncode == 0
    assert alice_a.stdout == ""

    alice_b = _run_cc_pre("Alice", "cc-alice", b_py, "return login('alice')", "return login('bob')")
    assert alice_b.returncode == 0
    assert alice_b.stdout == ""

    # Custom TANDEM_AGENT=git:custom-bot by Alice also does not warn Alice's agent
    res_custom = _run_git_hook(tandem_server, temp_repo, agent="git:custom-bot")
    assert res_custom.returncode == 0
    alice_a_custom = _run_cc_pre("Alice", "cc-alice", a_py, "return 1", "return 2")
    assert alice_a_custom.returncode == 0
    assert alice_a_custom.stdout == ""

    # Teammate Bob's agent sees same_file and symbol advisories from Alice's commit
    bob_a = _run_cc_pre("Bob", "cc-bob", a_py, "return 1", "return 2")
    assert bob_a.returncode == 0
    out_a = json.loads(bob_a.stdout)["hookSpecificOutput"]
    assert out_a["permissionDecision"] == "deny"
    assert "[high]" in out_a["permissionDecisionReason"]
    assert "a.py" in out_a["permissionDecisionReason"]
    assert "Alice (git commit)" in out_a["permissionDecisionReason"]

    bob_b = _run_cc_pre("Bob", "cc-bob", b_py, "return login('alice')", "return login('bob')")
    assert bob_b.returncode == 0
    out_b = json.loads(bob_b.stdout)["hookSpecificOutput"]
    assert out_b["permissionDecision"] == "deny"
    assert "[medium]" in out_b["permissionDecisionReason"]
    assert "login" in out_b["permissionDecisionReason"]

    # 3. Delete helper() from a.py -> deleted symbol name is still reported
    a_py.write_text("def login(username: str):\n    return bool(username)\n")
    subprocess.run(["git", "add", "a.py"], cwd=temp_repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "remove helper"], cwd=temp_repo, check=True, capture_output=True)

    res_del = _run_git_hook(tandem_server, temp_repo)
    assert res_del.returncode == 0
    activity_del = _fetch_activity(tandem_server, room)
    latest_a = next(e for e in activity_del["edits"] if e["path"] == "a.py")
    assert "helper" in latest_a["symbols"]

    # 4. Server down -> exits 0 with empty stdout
    closed_port = _free_port()
    res_down = _run_git_hook(f"http://127.0.0.1:{closed_port}", temp_repo, timeout="0.3")
    assert res_down.returncode == 0
    assert res_down.stdout == ""
