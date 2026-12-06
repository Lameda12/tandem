# tandem: build brief for Claude Code

tandem is a coordination layer for teams running several AI coding agents
(Claude Code, Antigravity, Codex, ...) on one repo. Each agent reports its
edits and the symbols they touched to a small server. Before an edit, the agent
asks the server whether a teammate's agent changed the same file or a symbol
this file uses. If so, the edit gets denied once with a warning, and the retry
goes through, so the agent adapts instead of overwriting.

## What already exists (scaffold, untested)

- `tandem/server.py`: FastAPI + SQLite. Endpoints `/v1/events`, `/v1/check`,
  `/v1/ack`, `/v1/claims`, `/v1/claims/release`, `/v1/activity`, `/healthz`.
  Room = `X-Tandem-Room` header (hash of git origin URL). Optional bearer token.
- `tandem/common.py`: stdlib-only config, git helpers, HTTP client.
- `tandem/symbols.py`: language-agnostic definitions/uses via tree-sitter
  (`tree-sitter-language-pack` 2.x API: `get_language()` +
  `detect_language_from_path()`; there is NO `get_parser` in 2.x).
- `tandem/hook.py`: Claude Code PreToolUse/PostToolUse hook. Deny-once-then-allow.
  Fails open on every error.
- `tandem/mcp_server.py`: FastMCP tools `who_is_working`, `claim`, `release`.
- `examples/`: Claude Code settings + MCP config.

## Design rules (don't break these)

1. **Fail open.** Hooks never block coding when the server is down or slow.
   Hard timeout (`TANDEM_TIMEOUT`, default 1.5s), exit 0 on any error.
2. **Hook client stays stdlib-only** apart from optional tree-sitter.
3. **Agent-neutral core.** Agent-specific stuff lives in adapters. Only the
   adapters know about Claude Code or Antigravity event formats.
4. **Privacy default.** Send paths, symbol names, line counts, branch. Never diffs
   or file contents, except through the opt-in resolver in task 7.
5. Python 3.10+, type hints, pathlib, no tutorial-style code.

## Tasks, in order

1. **Smoke-test what exists.** Write `tests/test_e2e.py` (pytest): start the
   server on a temp DB, make a temp git repo with `a.py` defining `login()` and
   `b.py` calling `login()`, then pipe fake hook JSON into `hook.py` as two
   different `session_id`s. Assert:
   - agent B editing `a.py` after agent A: first attempt denied, retry allowed
   - agent B editing `b.py` after A changed `login`: medium "symbol" advisory
   - server down: hook exits 0 with empty stdout
   Fix whatever fails.
2. **Refactor into adapters.** Move event parsing into
   `tandem/adapters/claude_code.py` and `tandem/adapters/antigravity.py`, each
   turning native hook JSON into `{agent, event: pre|post, tool, file_path,
   old_snippets, new_snippets, cwd}` and turning a decision back into the
   agent's native output. `hook.py` becomes `python -m tandem.hook --agent <name>`.
3. **Antigravity adapter.** Antigravity has hooks: `hooks.json` in `.agents/`
   (workspace) or `~/.gemini/config/`, keyed by hook name, with
   PreToolUse/PostToolUse + `matcher` + command hooks. MCP config lives at
   `.agents/mcp_config.json` (workspace) or `~/.gemini/config/mcp_config.json`.
   **Check the current docs (antigravity.google/docs/ide/hooks) for: the stdin
   payload shape, the file-edit tool names to match, and how a hook denies a
   tool call and feeds a reason back to the model.** Don't guess. If deny
   isn't supported, fall back to warning through whatever output channel exists.
4. **Git fallback client.** `tandem/git_hook.py` installed as `post-commit`:
   reports every changed file + touched symbols for agents/editors without hooks.
5. **Installer CLI.** `tandem init [--agent claude-code|antigravity|all]` writes
   `.claude/settings.json` hooks, `.agents/hooks.json`, both MCP configs and
   the git post-commit hook, merging into existing files without clobbering.
   `tandem status` prints `/v1/activity` as a compact table. `tandem serve`
   runs uvicorn.
6. **Live view (stretch).** WebSocket `/v1/ws` broadcasting events + a single
   static HTML page served at `/` showing who is editing what.
7. **Gemini 4 Neon resolver (opt-in).** New module `tandem/resolver.py` plus
   endpoint `POST /v1/resolve`. When an agent hits a `same_file` or `symbol`
   advisory, the hook can (only if `TANDEM_RESOLVER=gemini` is set and the
   room has `allow_diffs` enabled) send both agents' diffs of the overlapping
   region. The server asks Gemini 4 Neon via the Gemini API (`GEMINI_API_KEY`;
   **look up the exact model ID in the Gemini API docs and don't guess**,
   default thinking level "low", it's latency-sensitive) for JSON:
   `{conflict: bool, kind: "none"|"textual"|"semantic", explanation, merged_patch?}`.
   Put `explanation` (and the merged patch if one is proposed) into the deny
   reason so the agent builds on it. Hard timeout of 8s. On timeout, fall back
   to the plain advisory. Cache by (event ids) so each conflict is resolved
   once. Keep the provider swappable behind a `Resolver` protocol so Claude or
   a local Ollama model can slot in later.
8. README: 60-second quickstart, architecture diagram, limits, and a "mixed
   team" recipe: Claude Code in one terminal plus Antigravity agents on Neon
   in the same repo, both wired to one tandem server.

## Known limits to keep honest in the README

- Symbol detection is heuristic (node types containing function/class/etc.
  with a `name` field). Same-named symbols in different files can false-positive.
- MCP claims are owned per user, not per session, so your own claims never
  warn your own agents.
- Deny-once relies on the agent reading the deny reason. That behavior is not
  guaranteed across agent versions.
