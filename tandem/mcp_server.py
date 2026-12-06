"""MCP server so agents can coordinate while *planning*, not only at edit time.

Tools: who_is_working, claim, release.
Claims are owned by "user:<git user.name>", so your own claims never block
your own agents but do warn every teammate's agent.

Run (stdio):  python -m tandem.mcp_server
"""
from __future__ import annotations

import json
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from tandem import common

mcp = FastMCP("tandem")


def _ctx() -> tuple[str, str]:
    root = common.repo_root(Path.cwd())
    if root is None:
        raise RuntimeError("not inside a git repository")
    return common.room_id(root), common.user_name(root)


@mcp.tool()
def who_is_working(minutes: int = 30) -> str:
    """Show teammates' active claims and recent agent edits in this repo.

    Call this before planning a task that spans several files so you can
    avoid areas another agent is changing right now.
    """
    room, me = _ctx()
    data = common.call("GET", f"/v1/activity?minutes={minutes}", room)
    data["you"] = me
    return json.dumps(data, indent=2)


@mcp.tool()
def claim(paths: list[str], intent: str, ttl_minutes: int = 60) -> str:
    """Claim files before working on them so teammates' agents get warned.

    paths: repo-relative paths or globs, e.g. ["src/auth/*", "lib/db.ts"].
    intent: one line on what you plan to change, e.g. "rename login() to signIn()".
    Claims are advisory and expire after ttl_minutes.
    """
    room, me = _ctx()
    res = common.call("POST", "/v1/claims", room, {
        "agent": f"user:{me}", "user": me, "paths": paths,
        "intent": intent, "ttl_min": ttl_minutes,
    })
    return f"claimed {len(paths)} pattern(s) until {res['expires']:.0f} (unix)"


@mcp.tool()
def release() -> str:
    """Release all of your claims in this repo once the work is done."""
    room, me = _ctx()
    res = common.call("POST", "/v1/claims/release", room, {"agent": f"user:{me}"})
    return f"released {res['released']} claim(s)"


if __name__ == "__main__":
    mcp.run()
