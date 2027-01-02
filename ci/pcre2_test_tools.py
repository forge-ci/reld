# pyright: strict
"""The two helpers of PCRE2's RunGrepTest.bat, safe for binary data.

python pcre2_test_tools.py printf FORMAT [VALUE]
python pcre2_test_tools.py trnull < INPUT > OUTPUT

PCRE2's own versions are cscript programs. Cscript's output is text, so it
changes the carriage returns and null bytes that these tests are about.
"""

from __future__ import annotations

import argparse
import sys

ESCAPES = {r"\r": "\r", r"\n": "\n", r"\0": "\0"}


def printf(template: str, value: str | None) -> bytes:
    for escape, character in ESCAPES.items():
        template = template.replace(escape, character)
    if value is not None:
        template = template.replace("%s", value)
    return template.encode()


def trnull(data: bytes) -> bytes:
    return data.replace(b"\0", b"@")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    printer = commands.add_parser("printf", prefix_chars="\0")
    printer.add_argument("template")
    printer.add_argument("values", nargs="*")
    commands.add_parser("trnull")
    args = parser.parse_args(argv)
    if args.command == "printf":
        value = args.values[0] if args.values else None
        sys.stdout.buffer.write(printf(args.template, value))
    else:
        sys.stdout.buffer.write(trnull(sys.stdin.buffer.read()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
