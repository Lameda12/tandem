"""Unit tests for tree-sitter symbol extraction."""
from __future__ import annotations

from tandem import symbols

TS_SOURCE = """\
export interface User {
  id: string;
}

export type Role = "admin" | "member";

export function login(user: User): boolean {
  return Boolean(user.id);
}

export class AuthService {
  verify(token: string): boolean {
    return token.length > 0;
  }
}

const logout = (user: User): void => {
  void user;
};
"""

TS_CALLER = """\
import { AuthService, User, login } from "./auth";

function runSession(currentUser: User): boolean {
  const svc = new AuthService();
  return login(currentUser) && svc.verify("tok");
}
"""


def test_typescript_definitions() -> None:
    defs = symbols.definitions("auth.ts", TS_SOURCE)
    names = {name for name, _, _ in defs}
    assert {"User", "Role", "login", "AuthService", "verify", "logout"} <= names


def test_typescript_used_names() -> None:
    used = symbols.used_names("caller.ts", TS_CALLER)
    assert {"User", "AuthService", "login", "verify"} <= used
    assert "runSession" not in used


def test_typescript_touched() -> None:
    updated = TS_SOURCE.replace(
        "return Boolean(user.id);",
        "return user.id.length > 0;",
    )
    touched = symbols.touched(
        "auth.ts",
        updated,
        ["return user.id.length > 0;", "return Boolean(user.id);"],
    )
    assert "login" in touched
    assert "logout" not in touched
