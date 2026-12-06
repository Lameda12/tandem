"""Agent-specific hook payload adapters."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol

from tandem.adapters import antigravity, claude_code


@dataclass(frozen=True)
class HookEvent:
    agent: str
    event: Literal["pre", "post"]
    tool: str
    file_path: str
    old_snippets: list[str]
    new_snippets: list[str] | None  # None = whole-file write
    cwd: str
    content: str = ""  # incoming content for whole-file writes (used in pre())
    result: str = ""  # native PostToolUse tool result string, if provided


class HookAdapter(Protocol):
    MATCHER: str

    def parse(self, raw: dict) -> HookEvent | None: ...

    def format_decision(
        self,
        event: Literal["pre", "post"],
        allow: bool,
        reason: str = "",
        tool_result: str = "",
    ) -> dict | None: ...


_ADAPTERS: dict[str, HookAdapter] = {
    "claude-code": claude_code,
    "claude_code": claude_code,
    "antigravity": antigravity,
}


def get_adapter(name: str) -> HookAdapter:
    adapter = _ADAPTERS.get(name)
    if adapter is None:
        raise ValueError(f"unknown adapter: {name!r}")
    return adapter
