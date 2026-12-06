# tandem

your agents, same repo, not stepping on each other.

![tandem demo](docs/demo.gif)
[Watch the full 45s demo](docs/demo.mp4)

Two agents, one repo. Claude Code edits `a.py`. A minute later an Antigravity agent goes to edit the same file from a stale read. Real `tandem serve` log:

```
INFO:     127.0.0.1:58272 - "POST /v1/check HTTP/1.1" 200 OK    # claude code: pre-edit check, clear
INFO:     127.0.0.1:58273 - "POST /v1/events HTTP/1.1" 200 OK   # claude code: reports edit to a.py (symbol: login)
INFO:     127.0.0.1:58274 - "POST /v1/check HTTP/1.1" 200 OK    # antigravity: pre-edit check, conflict, denied
INFO:     127.0.0.1:58275 - "POST /v1/ack HTTP/1.1" 200 OK      # antigravity: warning acknowledged
INFO:     127.0.0.1:58276 - "POST /v1/check HTTP/1.1" 200 OK    # antigravity: retry after re-reading, allowed
INFO:     127.0.0.1:58277 - "POST /v1/events HTTP/1.1" 200 OK   # antigravity: reports its edit
```

check, ack, check, events. What the Antigravity agent got back on its first attempt:

```json
{"decision": "deny", "reason": "tandem: teammates' agents are active around a.py:\n- [high] dev's agent edited a.py just now (3 lines, branch master)\nRe-read the file (and the changed symbols) so you build on their work, adjust your plan if needed, then retry. The retry will be allowed."}
```

One denied attempt, one re-read, no overwrite.

## the problem

Two coding agents on one repo don't know about each other, so one rewrites a function the other changed a minute ago, working from a stale read of the file. Git only notices at merge time, or never, if both agents work in the same checkout. By then the context of why each change was made is gone and you're resolving it by hand.

## 60-second quickstart

Needs Python 3.10+ and git.

```sh
# terminal 1: install and run the server
git clone https://github.com/Lameda12/tandem.git && cd tandem
python3 -m venv .venv && .venv/bin/pip install -e '.[server,symbols,mcp]'
.venv/bin/tandem serve                     # http://127.0.0.1:8787, SQLite in ./tandem.db

# terminal 2: wire up your project
cd ~/code/your-project
~/path/to/tandem/.venv/bin/tandem init --agent all
```

Restart your agents so they pick up the new hooks. Check it's alive:

```sh
~/path/to/tandem/.venv/bin/tandem status   # recent edits and claims for this repo
```

`tandem init` writes, merging into existing files instead of overwriting them:

| file | for |
|---|---|
| `.claude/settings.json` | Claude Code PreToolUse/PostToolUse hooks |
| `.mcp.json` | Claude Code MCP server |
| `.agents/hooks.json` | Antigravity PreToolUse/PostToolUse hooks |
| `.agents/mcp_config.json` | Antigravity MCP server |
| `.git/hooks/post-commit` | git fallback for editors without hooks |

It also pre-downloads tree-sitter grammars and indexes which files use which symbols. Use `--agent claude-code` or `--agent antigravity` to install only one. Hook commands point at the absolute path of the Python that ran `init`, so run it from the venv you installed into. The files in [`examples/`](examples) show the same config with a `/path/to/tandem` placeholder; you don't need to copy them, `tandem init` writes the real paths.

## how it works

```
 Claude Code                      Antigravity
     |                                 |
 PreToolUse / PostToolUse          PreToolUse / PostToolUse
     |                                 |
 python -m tandem.hook            python -m tandem.hook
   --agent claude-code              --agent antigravity
     |                                 |
     +--> adapters: native JSON <--> {agent, pre|post, tool, file_path, snippets, cwd}
                         |
                         | HTTP, 1.5s timeout, stdlib only
                         v
              tandem server (FastAPI + SQLite)
              rooms = sha256(git origin URL)
              /v1/check /v1/ack /v1/events /v1/impact /v1/claims /v1/activity
                         ^
                         |
     MCP: who_is_working / claim / release      git post-commit fallback
```

**deny once, then retry.** Before every edit the hook calls `/v1/check` with the file path and the identifiers the file uses. The server returns advisories from other agents' activity in the last 30 minutes:

- `high` / `same_file`: another agent edited this file.
- `high` / `claimed`: a teammate claimed this path through MCP.
- `medium` / `symbol`: another agent changed a function or class this file uses.

On a new advisory the hook denies the edit with the advisory as the reason and calls `/v1/ack`. The agent reads the reason, re-reads the file, and retries. The retry finds every advisory acked and goes through. Each agent session is warned once per conflict, not on every edit.

**impact warnings.** Before an edit the hook caches the first line of every definition in the file. After the edit it diffs them. If a signature changed, it asks `/v1/impact` which files use that symbol and tells the agent:

```
login() signature changed; b.py calls it. Update callers or confirm they're fine.
```

The usage index comes from `tandem init` (or `tandem index`), PostToolUse reports and the post-commit hook.

**MCP tools.** For coordinating while planning, not just at edit time:

- `who_is_working(minutes=30)`: teammates' claims and recent agent edits.
- `claim(paths, intent, ttl_minutes=60)`: advisory claim on paths or globs, e.g. `["src/auth/*"]`, `"rename login() to signIn()"`.
- `release()`: drop all your claims.

**fail-open.** If the server is down, slow (over `TANDEM_TIMEOUT`, default 1.5s), or anything throws, the hook exits 0 and allows the edit. tandem never stops you coding.

**privacy.** The server gets paths, symbol names, line counts, branch and git user name. Never diffs or file contents.

## supported agents

| | Claude Code | Antigravity |
|---|---|---|
| edit tools matched | `Edit`, `Write`, `MultiEdit` | `edit_file`, `write_file`, `replace_file_content`, `multi_replace_file_content`, `write_to_file` |
| agent identity | `session_id` | `conversationId` |
| block an edit | `permissionDecision: "deny"` + `permissionDecisionReason` | `{"decision": "deny", "reason": ...}` |
| post-edit warning | `additionalContext` | `overwriteResult` (no `additionalContext` exists, so tandem appends the warning to the original tool result and returns that) |
| MCP config | `.mcp.json` | `.agents/mcp_config.json` |
| hook config | `.claude/settings.json` | `.agents/hooks.json` |

Anything else (Codex, Cursor, a human in vim) is covered only by the git post-commit hook: its commits show up as advisories for everyone else's agents, but it gets no warnings itself.

## config

All via environment variables. Hooks read them from the agent's environment.

| var | default | |
|---|---|---|
| `TANDEM_URL` | `http://127.0.0.1:8787` | server URL |
| `TANDEM_TOKEN` | none | bearer token; set the same value on server and clients |
| `TANDEM_TIMEOUT` | `1.5` | seconds before the hook gives up and allows |
| `TANDEM_MODE` | `warn` | `off` disables checks |
| `TANDEM_USER` | `git config user.name` | who you are |
| `TANDEM_ROOM` | origin URL | override the room key |
| `TANDEM_WINDOW_MIN` | `30` | server: how far back edits count |
| `TANDEM_DB` | `tandem.db` | server: SQLite path (`tandem serve --db` sets it) |
| `TANDEM_LOG` | `~/.cache/tandem/tandem.log` via `init` | JSONL log of every hook call and what it returned |

For a team on several machines: `tandem serve --host 0.0.0.0` with `TANDEM_TOKEN` set, and export `TANDEM_URL` and `TANDEM_TOKEN` in each dev's shell before starting agents. `init --url` only writes the URL into the MCP configs, not the hook commands. Same origin URL means same room.

## honest limits

- **Symbols are heuristic.** A definition is any tree-sitter node whose type contains `function`, `class`, `method`, etc. and has a `name` field. Matching is by name only, so two different `login` functions in different files will false-positive.
- **Deny-once depends on the model reading the reason.** tandem can block one attempt and explain why. Whether the agent actually re-reads the file and adapts is up to the model, and that behavior isn't guaranteed across agent versions.
- **Impact warnings are unproven on large repos.** Tested on small repos and the test suite. The index is a flat name-to-files lookup; on a big monorepo with common names like `get` or `run` expect noise.
- **Any signature change counts as breaking.** Adding an optional parameter, reformatting the def line or adding a type hint all trigger a warning, because tandem compares the raw first line of the definition.
- **Claims are per user, not per session.** Your own claims never warn your own agents.
- **Same checkout, same user.** Two agents you run yourself still warn each other on edits (identity is per session), but git commits from your own user don't warn your own agents.

## roadmap

- **Neon resolver (opt-in).** On a `same_file` or `symbol` advisory, send both agents' diffs of the overlapping region to Gemini 4 Neon, get back `{conflict, kind, explanation, merged_patch?}` and put it in the deny reason. Off by default, needs the room to allow diffs, 8s timeout, falls back to the plain advisory. Provider swappable for Claude or a local Ollama model.
- **Web live view.** WebSocket `/v1/ws` plus a single page at `/` showing who is editing what.
- **More adapters.** Codex and Cursor, so they get warnings and not just the git fallback.

## development

```sh
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest -q
```

## license

MIT, see [LICENSE](LICENSE).
