"""Language-agnostic symbol extraction with tree-sitter.

Works for any grammar in tree-sitter-language-pack: a definition is any
node whose type looks like a function/class/method/etc. and has a `name`
field. Not perfect, but it covers Python, TS/JS, Go, Rust, Swift, Java,
Kotlin, C#, Ruby... without per-language query files.

If tree-sitter isn't installed every function returns empty results and
tandem falls back to file-level conflicts.
"""
from __future__ import annotations

from collections.abc import Iterable
from functools import cache
from pathlib import Path

try:
    import tree_sitter as ts
    import tree_sitter_language_pack as tslp
except ImportError:  # optional dependency
    ts = tslp = None

DEF_HINTS = ("function", "method", "class", "struct", "interface",
             "enum", "trait", "protocol", "type_alias", "type_declaration")
IDENT_TYPES = {"identifier", "type_identifier", "property_identifier",
               "field_identifier", "simple_identifier"}
MAX_BYTES = 1_000_000
WARM_LANGUAGES = (
    "python",
    "typescript",
    "tsx",
    "javascript",
    "go",
    "swift",
    "rust",
)

Def = tuple[str, int, int]  # name, start_line, end_line (0-based, inclusive)


@cache
def _parser(lang: str):
    return ts.Parser(tslp.get_language(lang))


def _lang_for(path: str) -> str | None:
    if tslp is None:
        return None
    try:
        return tslp.detect_language_from_path(path)
    except Exception:
        return None


def _parse(path: str, source: str):
    lang = _lang_for(path)
    if not lang or len(source) > MAX_BYTES:
        return None
    try:
        return _parser(lang).parse(source.encode())
    except Exception:
        return None


def _walk(node):
    stack = [node]
    while stack:
        n = stack.pop()
        yield n
        stack.extend(reversed(n.children))


def _def_name(node) -> str | None:
    t = node.type
    if any(h in t for h in DEF_HINTS):
        name = node.child_by_field_name("name")
        if name is not None and name.type in IDENT_TYPES | {"name", "constant"}:
            return name.text.decode(errors="replace")
    # const foo = () => {} / const Foo = class {}
    if t == "variable_declarator":
        value = node.child_by_field_name("value")
        name = node.child_by_field_name("name")
        if value is not None and name is not None and any(
            h in value.type for h in ("function", "class")
        ):
            return name.text.decode(errors="replace")
    return None


def definitions(path: str, source: str) -> list[Def]:
    tree = _parse(path, source)
    if tree is None:
        return []
    out: list[Def] = []
    for n in _walk(tree.root_node):
        if name := _def_name(n):
            out.append((name, n.start_point[0], n.end_point[0]))
    return out


def used_names(path: str, source: str) -> set[str]:
    """Identifiers this file references but doesn't define itself."""
    tree = _parse(path, source)
    if tree is None:
        return set()
    defined, used = set(), set()
    for n in _walk(tree.root_node):
        if name := _def_name(n):
            defined.add(name)
        elif n.type in IDENT_TYPES:
            used.add(n.text.decode(errors="replace"))
    return {u for u in used - defined if len(u) > 2}


def touched(path: str, after: str, snippets: list[str] | None) -> list[str]:
    """Symbols whose definition overlaps the edited text.

    snippets=None means the whole file was written. Snippets are also parsed
    on their own so deleted or renamed definitions are still reported.
    """
    defs = definitions(path, after)
    if snippets is None:
        return sorted({d[0] for d in defs})

    names: set[str] = set()
    for snip in snippets:
        if not snip.strip():
            continue
        names |= {d[0] for d in definitions(path, snip)}
        start = 0
        while (i := after.find(snip, start)) != -1:
            lo = after.count("\n", 0, i)
            hi = lo + snip.count("\n")
            names |= {n for n, s, e in defs if s <= hi and e >= lo}
            start = i + max(len(snip), 1)
    return sorted(names)


def signatures(path: str, source: str) -> dict[str, list[str]]:
    """First line of each symbol definition, keyed by symbol name."""
    defs = definitions(path, source)
    if not defs:
        return {}
    lines = source.splitlines()
    sigs: dict[str, list[str]] = {}
    for name, start_line, _ in defs:
        if 0 <= start_line < len(lines):
            sigs.setdefault(name, []).append(lines[start_line].strip())
    return {name: sorted(vals) for name, vals in sigs.items()}


def breaking_symbols(
    before: dict[str, list[str]], after: dict[str, list[str]]
) -> list[str]:
    """Return symbols whose signature changed or whose definition was deleted."""
    return sorted(name for name, sigs in before.items() if after.get(name) != sigs)


def warm(languages: Iterable[str] = WARM_LANGUAGES) -> dict[str, str | None]:
    """Pre-download and cache tree-sitter grammars for the given languages."""
    if tslp is None:
        raise RuntimeError("tree-sitter-language-pack is not installed")
    results: dict[str, str | None] = {}
    for lang in languages:
        try:
            tslp.get_language(lang)
            results[lang] = None
        except Exception as exc:
            results[lang] = str(exc)
    return results


def read(path: Path) -> str:
    try:
        return path.read_text(errors="replace")
    except OSError:
        return ""
