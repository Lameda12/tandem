"""Tests for the tandem CLI (init, status, serve, warm)."""
from __future__ import annotations

import json
import os
import shlex
import socket
import subprocess
import sys
import time
import types
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from tandem import cli, common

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
    db_path = tmp_path_factory.mktemp("tandem_cli_db") / "tandem.db"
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


def _run_cli(
    args: list[str], cwd: Path, env_extra: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, **(env_extra or {})}
    return subprocess.run(
        [os.path.abspath(sys.executable), "-m", "tandem.cli", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_init_merges_without_clobbering_is_idempotent_and_wires_git_hook(
    tandem_server: str, temp_repo: Path
) -> None:
    expected_python = os.path.abspath(sys.executable)
    quoted_python = shlex.quote(expected_python)

    # Pre-populate existing configs and post-commit hook
    (temp_repo / ".claude").mkdir()
    (temp_repo / ".claude" / "settings.json").write_text(json.dumps({
        "theme": "dark",
        "hooks": {
            "PreToolUse": [
                {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo keep-cc"}]}
            ]
        },
    }))
    (temp_repo / ".mcp.json").write_text(json.dumps({
        "mcpServers": {"other": {"command": "node", "args": ["other.js"]}},
    }))
    (temp_repo / ".agents").mkdir()
    (temp_repo / ".agents" / "hooks.json").write_text(json.dumps({
        "custom-lint": {"enabled": True, "PostToolUse": []},
    }))
    (temp_repo / ".agents" / "mcp_config.json").write_text(json.dumps({
        "mcpServers": {"sqlite": {"command": "sqlite-mcp"}},
    }))
    git_hook_path = temp_repo / ".git" / "hooks" / "post-commit"
    git_hook_path.parent.mkdir(parents=True, exist_ok=True)
    git_hook_path.write_text("#!/bin/sh\necho existing-post-commit >/dev/null\n")
    os.chmod(git_hook_path, 0o755)

    res = _run_cli(["init", "--agent", "all", "--url", tandem_server], temp_repo)
    assert res.returncode == 0, res.stderr
    assert "python: ok" in res.stdout
    assert "typescript: ok" in res.stdout

    # Run a second time to verify idempotency
    res2 = _run_cli(["init", "--agent", "all", "--url", tandem_server], temp_repo)
    assert res2.returncode == 0, res2.stderr

    # Claude Code settings preserved + tandem hook added once
    cc = json.loads((temp_repo / ".claude" / "settings.json").read_text())
    assert cc["theme"] == "dark"
    assert len(cc["hooks"]["PreToolUse"]) == 2
    assert cc["hooks"]["PreToolUse"][0]["matcher"] == "Bash"
    assert len(cc["hooks"]["PostToolUse"]) == 1
    assert cc["hooks"]["PreToolUse"][1]["hooks"][0]["command"] == (
        f"TANDEM_LOG=~/.cache/tandem/tandem.log {quoted_python} -m tandem.hook --agent claude-code"
    )

    # .mcp.json preserved + tandem added with absolute interpreter
    mcp = json.loads((temp_repo / ".mcp.json").read_text())
    assert mcp["mcpServers"]["other"] == {"command": "node", "args": ["other.js"]}
    assert mcp["mcpServers"]["tandem"] == {
        "command": expected_python,
        "args": ["-m", "tandem.mcp_server"],
        "env": {"TANDEM_URL": tandem_server},
    }

    # Antigravity hooks.json & mcp_config.json preserved + tandem added
    agy_hooks = json.loads((temp_repo / ".agents" / "hooks.json").read_text())
    assert "custom-lint" in agy_hooks
    assert agy_hooks["tandem"]["enabled"] is True
    assert agy_hooks["tandem"]["PreToolUse"][0]["hooks"][0]["command"] == (
        f"TANDEM_LOG=~/.cache/tandem/tandem.log {quoted_python} -m tandem.hook --agent antigravity"
    )
    agy_mcp = json.loads((temp_repo / ".agents" / "mcp_config.json").read_text())
    assert agy_mcp["mcpServers"]["sqlite"] == {"command": "sqlite-mcp"}
    assert agy_mcp["mcpServers"]["tandem"]["command"] == expected_python

    # Git post-commit hook preserved + single managed block + executable
    hook_text = git_hook_path.read_text()
    assert "echo existing-post-commit >/dev/null" in hook_text
    assert hook_text.count("# >>> tandem post-commit >>>") == 1
    assert f"{quoted_python} -m tandem.git_hook" in hook_text
    assert os.access(git_hook_path, os.X_OK)

    # Actual git commit runs installed post-commit hook against live server
    (temp_repo / "app.py").write_text("def handle_request():\n    return 200\n")
    subprocess.run(["git", "add", "app.py"], cwd=temp_repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "add app"],
        cwd=temp_repo,
        env={**os.environ, "TANDEM_URL": tandem_server},
        check=True,
        capture_output=True,
    )
    status_res = _run_cli(["status"], temp_repo, {"TANDEM_URL": tandem_server})
    assert status_res.returncode == 0, status_res.stderr
    assert "app.py" in status_res.stdout
    assert "handle_request" in status_res.stdout


def test_init_agent_filter(temp_repo: Path) -> None:
    res_cc = _run_cli(["init", "--agent", "claude-code"], temp_repo)
    assert res_cc.returncode == 0, res_cc.stderr
    assert (temp_repo / ".claude" / "settings.json").exists()
    assert (temp_repo / ".mcp.json").exists()
    assert not (temp_repo / ".agents" / "hooks.json").exists()
    assert not (temp_repo / ".agents" / "mcp_config.json").exists()

    res_agy = _run_cli(["init", "--agent", "antigravity"], temp_repo)
    assert res_agy.returncode == 0, res_agy.stderr
    assert (temp_repo / ".agents" / "hooks.json").exists()
    assert (temp_repo / ".agents" / "mcp_config.json").exists()


def test_status_empty_and_with_claims_and_edits(
    tandem_server: str, temp_repo: Path
) -> None:
    (temp_repo / "readme.txt").write_text("hi\n")
    subprocess.run(["git", "add", "readme.txt"], cwd=temp_repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=temp_repo, check=True, capture_output=True)

    empty_res = _run_cli(["status", "--minutes", "15"], temp_repo, {"TANDEM_URL": tandem_server})
    assert empty_res.returncode == 0, empty_res.stderr
    assert "No recent activity in the last 15m." in empty_res.stdout

    room = common.room_id(temp_repo)
    for path, body in [
        (
            "/v1/claims",
            {
                "agent": "user:Bob",
                "user": "Bob",
                "paths": ["src/auth.py"],
                "intent": "refactor login",
                "ttl_min": 45,
            },
        ),
        (
            "/v1/events",
            {
                "agent": "sess-12345678",
                "user": "Alice",
                "path": "src/api.py",
                "branch": "main",
                "symbols": ["login", "logout"],
                "lines": 12,
            },
        ),
    ]:
        req = urllib.request.Request(
            f"{tandem_server}{path}",
            method="POST",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "X-Tandem-Room": room},
        )
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            assert resp.status == 200

    res = _run_cli(["status"], temp_repo, {"TANDEM_URL": tandem_server})
    assert res.returncode == 0, res.stderr
    assert "Claims:" in res.stdout
    assert "Bob" in res.stdout
    assert "src/auth.py" in res.stdout
    assert "refactor login" in res.stdout
    assert "Edits:" in res.stdout
    assert "Alice" in res.stdout
    assert "src/api.py" in res.stdout
    assert "login, logout" in res.stdout


def test_serve_invokes_uvicorn_and_sets_db(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    called: dict = {}

    def fake_run(app: str, host: str, port: int, reload: bool) -> None:
        called["app"] = app
        called["host"] = host
        called["port"] = port
        called["reload"] = reload
        called["db"] = os.environ.get("TANDEM_DB")

    fake_uvicorn = types.SimpleNamespace(run=fake_run)
    monkeypatch.setitem(sys.modules, "uvicorn", fake_uvicorn)
    db_file = tmp_path / "custom.db"

    rc = cli.main([
        "serve",
        "--host",
        "0.0.0.0",
        "--port",
        "9001",
        "--db",
        str(db_file),
        "--reload",
    ])
    assert rc == 0
    assert called == {
        "app": "tandem.server:app",
        "host": "0.0.0.0",
        "port": 9001,
        "reload": True,
        "db": str(db_file),
    }
