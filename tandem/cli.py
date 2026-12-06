"""CLI entrypoint for tandem."""
from __future__ import annotations

import argparse
import sys

from tandem import symbols


def _cmd_warm(args: argparse.Namespace) -> int:
    langs = args.languages or symbols.WARM_LANGUAGES
    try:
        results = symbols.warm(langs)
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    failed = False
    for lang, err in results.items():
        if err is None:
            print(f"{lang}: ok")
        else:
            print(f"{lang}: error: {err}", file=sys.stderr)
            failed = True
    return 1 if failed else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tandem", description="tandem CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_warm = sub.add_parser(
        "warm",
        help="Pre-download tree-sitter grammars for symbol analysis",
    )
    p_warm.add_argument(
        "languages",
        nargs="*",
        help=f"Languages to warm (default: {', '.join(symbols.WARM_LANGUAGES)})",
    )
    p_warm.set_defaults(func=_cmd_warm)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
