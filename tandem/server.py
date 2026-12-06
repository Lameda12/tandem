"""tandem coordination server.

One process, one SQLite file. Agents report edits and claims per "room"
(a hash of the repo's origin URL) and ask before editing whether a
teammate's agent touched the same file or a symbol the file uses.

Run:  uvicorn tandem.server:app --port 8787
"""
from __future__ import annotations

import fnmatch
import json
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Literal

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

DB_PATH = Path(os.environ.get("TANDEM_DB", "tandem.db"))
TOKEN = os.environ.get("TANDEM_TOKEN", "")
WINDOW_MIN = int(os.environ.get("TANDEM_WINDOW_MIN", "30"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  room TEXT NOT NULL, user TEXT NOT NULL, agent TEXT NOT NULL,
  branch TEXT, path TEXT NOT NULL, symbols TEXT NOT NULL DEFAULT '[]',
  lines INTEGER NOT NULL DEFAULT 0, ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS events_room_ts ON events(room, ts);
CREATE TABLE IF NOT EXISTS claims (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  room TEXT NOT NULL, user TEXT NOT NULL, agent TEXT NOT NULL,
  pattern TEXT NOT NULL, intent TEXT NOT NULL DEFAULT '', expires REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS claims_room ON claims(room, expires);
CREATE TABLE IF NOT EXISTS acks (
  room TEXT NOT NULL, agent TEXT NOT NULL, key TEXT NOT NULL, ts REAL NOT NULL,
  PRIMARY KEY (room, agent, key)
);
CREATE TABLE IF NOT EXISTS file_uses (
  room TEXT NOT NULL, path TEXT NOT NULL,
  uses TEXT NOT NULL DEFAULT '[]', ts REAL NOT NULL,
  PRIMARY KEY (room, path)
);
CREATE INDEX IF NOT EXISTS file_uses_room ON file_uses(room);
"""


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=5, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


@contextmanager
def db() -> Iterator[sqlite3.Connection]:
    conn = _connect()
    try:
        yield conn
    finally:
        conn.close()


with db() as _c:
    _c.executescript(SCHEMA)

app = FastAPI(title="tandem", version="0.1.0")


def room_dep(
    x_tandem_room: str = Header(..., min_length=4, max_length=128),
    authorization: str = Header(""),
) -> str:
    if TOKEN and authorization != f"Bearer {TOKEN}":
        raise HTTPException(401, "bad token")
    return x_tandem_room


# ---------- models ----------

class EditEvent(BaseModel):
    agent: str
    user: str
    path: str
    branch: str | None = None
    symbols: list[str] = Field(default_factory=list, max_length=500)
    lines: int = 0
    uses: list[str] | None = Field(default=None, max_length=5000)


class IndexRequest(BaseModel):
    files: dict[str, list[str]] = Field(default_factory=dict)
    deleted: list[str] = Field(default_factory=list)


class ImpactRequest(BaseModel):
    path: str
    symbols: list[str] = Field(default_factory=list, max_length=500)


class ImpactItem(BaseModel):
    symbol: str
    files: list[str]


class ImpactResponse(BaseModel):
    impact: list[ImpactItem]


class CheckRequest(BaseModel):
    agent: str
    user: str
    path: str
    uses: list[str] = Field(default_factory=list, max_length=5000)


class Advisory(BaseModel):
    key: str
    severity: Literal["high", "medium"]
    kind: Literal["claimed", "same_file", "symbol"]
    by: str
    message: str


class CheckResponse(BaseModel):
    advisories: list[Advisory]
    acked: bool


class AckRequest(BaseModel):
    agent: str
    keys: list[str]


class ClaimRequest(BaseModel):
    agent: str
    user: str
    paths: list[str] = Field(min_length=1, max_length=100)
    intent: str = ""
    ttl_min: int = Field(60, ge=1, le=24 * 60)


class ReleaseRequest(BaseModel):
    agent: str


# ---------- helpers ----------

def _owned_by_me(row: sqlite3.Row, agent: str, user: str) -> bool:
    # Claims ("user:<name>") and git fallback commits ("git:*" by the same
    # user) are owned per user so a dev's own claims/commits never warn their
    # own agents. Hook edits are per agent session, so two agents run by the
    # same dev still see each other's edits.
    return (
        row["agent"] == agent
        or row["agent"] == f"user:{user}"
        or (row["agent"].startswith("git:") and row["user"] == user)
    )


def _ago(ts: float) -> str:
    mins = int((time.time() - ts) // 60)
    return "just now" if mins < 1 else f"{mins}m ago"


# ---------- routes ----------

@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True}


@app.post("/v1/events")
def report_edit(ev: EditEvent, room: str = Depends(room_dep)) -> dict:
    now = time.time()
    with db() as c:
        c.execute(
            "INSERT INTO events(room,user,agent,branch,path,symbols,lines,ts)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (room, ev.user, ev.agent, ev.branch, ev.path,
             json.dumps(sorted(set(ev.symbols))), ev.lines, now),
        )
        if ev.uses is not None:
            c.execute(
                "INSERT OR REPLACE INTO file_uses(room,path,uses,ts) VALUES (?,?,?,?)",
                (room, ev.path, json.dumps(sorted(set(ev.uses))[:5000]), now),
            )
    return {"ok": True}


@app.post("/v1/index")
def index_files(req: IndexRequest, room: str = Depends(room_dep)) -> dict:
    now = time.time()
    with db() as c:
        if req.files:
            c.executemany(
                "INSERT OR REPLACE INTO file_uses(room,path,uses,ts) VALUES (?,?,?,?)",
                [
                    (room, path, json.dumps(sorted(set(uses))[:5000]), now)
                    for path, uses in req.files.items()
                ],
            )
        if req.deleted:
            c.executemany(
                "DELETE FROM file_uses WHERE room=? AND path=?",
                [(room, path) for path in req.deleted],
            )
    return {"ok": True, "indexed": len(req.files), "deleted": len(req.deleted)}


@app.post("/v1/impact", response_model=ImpactResponse)
def impact(req: ImpactRequest, room: str = Depends(room_dep)) -> ImpactResponse:
    wanted = set(req.symbols)
    if not wanted:
        return ImpactResponse(impact=[])

    hits: dict[str, list[str]] = {}
    with db() as c:
        rows = c.execute(
            "SELECT path, uses FROM file_uses WHERE room=? AND path!=? ORDER BY path",
            (room, req.path),
        ).fetchall()

    for row in rows:
        matched = wanted & set(json.loads(row["uses"]))
        for sym in matched:
            hits.setdefault(sym, []).append(row["path"])

    return ImpactResponse(
        impact=[
            ImpactItem(symbol=sym, files=sorted(paths))
            for sym, paths in sorted(hits.items())
        ]
    )


@app.post("/v1/check", response_model=CheckResponse)
def check(req: CheckRequest, room: str = Depends(room_dep)) -> CheckResponse:
    now = time.time()
    since = now - WINDOW_MIN * 60
    uses = set(req.uses)
    out: dict[str, Advisory] = {}

    with db() as c:
        for cl in c.execute(
            "SELECT * FROM claims WHERE room=? AND expires>?", (room, now)
        ):
            if _owned_by_me(cl, req.agent, req.user):
                continue
            if fnmatch.fnmatch(req.path, cl["pattern"]):
                key = f"claimed:{cl['id']}"
                intent = f": {cl['intent']}" if cl["intent"] else ""
                out[key] = Advisory(
                    key=key, severity="high", kind="claimed", by=cl["user"],
                    message=f"{cl['user']} claimed {cl['pattern']}{intent}",
                )

        # newest event per (agent, path) inside the window
        rows = c.execute(
            "SELECT e.* FROM events e JOIN ("
            "  SELECT agent, path, MAX(id) AS mid FROM events"
            "  WHERE room=? AND ts>? GROUP BY agent, path"
            ") m ON e.id = m.mid ORDER BY e.id DESC",
            (room, since),
        ).fetchall()

    for ev in rows:
        if _owned_by_me(ev, req.agent, req.user):
            continue
        who = (
            f"{ev['user']} (git commit)"
            if ev["agent"].startswith("git:")
            else f"{ev['user']}'s agent"
        )
        if ev["path"] == req.path:
            key = f"same_file:{ev['id']}"
            out[key] = Advisory(
                key=key, severity="high", kind="same_file", by=ev["user"],
                message=f"{who} edited {ev['path']} {_ago(ev['ts'])}"
                        f" ({ev['lines']} lines, branch {ev['branch'] or '?'})",
            )
            continue
        hit = uses & set(json.loads(ev["symbols"]))
        if hit:
            key = f"symbol:{ev['id']}"
            names = ", ".join(sorted(hit)[:8])
            out[key] = Advisory(
                key=key, severity="medium", kind="symbol", by=ev["user"],
                message=f"{who} changed {names} in {ev['path']} {_ago(ev['ts'])};"
                        f" this file uses it",
            )

    advisories = list(out.values())
    if not advisories:
        return CheckResponse(advisories=[], acked=True)

    with db() as c:
        acked_keys = {
            r["key"] for r in c.execute(
                "SELECT key FROM acks WHERE room=? AND agent=?", (room, req.agent)
            )
        }
    acked = all(a.key in acked_keys for a in advisories)
    return CheckResponse(advisories=advisories, acked=acked)


@app.post("/v1/ack")
def ack(req: AckRequest, room: str = Depends(room_dep)) -> dict:
    now = time.time()
    with db() as c:
        c.executemany(
            "INSERT OR REPLACE INTO acks(room,agent,key,ts) VALUES (?,?,?,?)",
            [(room, req.agent, k, now) for k in req.keys],
        )
    return {"ok": True}


@app.post("/v1/claims")
def claim(req: ClaimRequest, room: str = Depends(room_dep)) -> dict:
    expires = time.time() + req.ttl_min * 60
    with db() as c:
        c.executemany(
            "INSERT INTO claims(room,user,agent,pattern,intent,expires)"
            " VALUES (?,?,?,?,?,?)",
            [(room, req.user, req.agent, p, req.intent, expires) for p in req.paths],
        )
    return {"ok": True, "expires": expires}


@app.post("/v1/claims/release")
def release(req: ReleaseRequest, room: str = Depends(room_dep)) -> dict:
    with db() as c:
        n = c.execute(
            "DELETE FROM claims WHERE room=? AND agent=?", (room, req.agent)
        ).rowcount
    return {"ok": True, "released": n}


@app.get("/v1/activity")
def activity(minutes: int = WINDOW_MIN, room: str = Depends(room_dep)) -> dict:
    now = time.time()
    since = now - minutes * 60
    with db() as c:
        claims = [
            {"user": r["user"], "pattern": r["pattern"], "intent": r["intent"],
             "expires_in_min": int((r["expires"] - now) // 60)}
            for r in c.execute(
                "SELECT * FROM claims WHERE room=? AND expires>? ORDER BY id DESC",
                (room, now),
            )
        ]
        edits = [
            {"user": r["user"], "agent": r["agent"][:8], "path": r["path"],
             "branch": r["branch"], "symbols": json.loads(r["symbols"]),
             "edits": r["n"], "last": _ago(r["ts"])}
            for r in c.execute(
                "SELECT user, agent, path, branch, symbols, COUNT(*) AS n, MAX(ts) AS ts"
                " FROM events WHERE room=? AND ts>? GROUP BY agent, path"
                " ORDER BY ts DESC LIMIT 200",
                (room, since),
            )
        ]
    return {"claims": claims, "edits": edits}
