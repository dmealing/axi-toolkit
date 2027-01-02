#!/usr/bin/env python3
"""Compare the standalone Blood hello-axi binary byte-for-byte with Python axi_toolkit.

Tests:
1. Normal calls (`greet`, `greet Ada`, `greet Ada --shout`)
2. Help & version (`--help`, `greet --help`, bare invocation, `--version`)
3. Bad flags / usage errors (`greet --wat`, `--shout greet`, `nope`, `greet a b`)
4. Error with a next step (`fail`)
5. Standalone isolation: copies the single executable into an empty temporary directory
   outside the repository and runs it with an empty environment (`env -i`) and no Blood
   directory anywhere in reach.
"""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "python" / "src"))

from axi_toolkit import errors, redact, toon  # noqa: E402
from axi_toolkit.errors import EXIT_OK, AxiError, UsageError  # noqa: E402
from axi_toolkit.render import cli as render_cli  # noqa: E402

BIN_NAME = "hello-axi"
VERSION = "0.1.0"
SUMMARY = "Greet people, the agent-friendly way."


def _py_top_help() -> str:
    return "\n".join(
        [
            f"usage: {BIN_NAME} <command> [args] [flags]",
            SUMMARY,
            "commands[2]:",
            "  greet, fail",
            "flags[2]:",
            "  --help, -v/-V/--version",
        ]
    )


def _py_command_help(cmd: str) -> str:
    if cmd == "greet":
        return "\n".join(
            [
                f"usage: {BIN_NAME} greet [NAME] [--shout]",
                "Greet NAME (default: world)",
                "flags:",
                "  --shout",
            ]
        )
    return f"usage: {BIN_NAME} fail"


def _py_help_block(lines: list[str]) -> str:
    if not lines:
        return ""
    items = [f"  - {toon.encode_scalar(line)}" for line in lines]
    return f"help[{len(lines)}]:\n" + "\n".join(items)


def _py_error_block(err: AxiError) -> str:
    fields: dict[str, object] = {"error": err.message}
    if err.code:
        fields["code"] = err.code
    help_lines = render_cli.lines(err.recovery, BIN_NAME)
    if help_lines:
        fields["help"] = help_lines
    return toon.encode(fields)


def run_python_hello(argv: list[str]) -> tuple[bytes, bytes, int]:
    """Run the Python sister hello-axi built directly on python/src/axi_toolkit."""
    redact.reset()
    try:
        if len(argv) == 1 and argv[0] == "--help":
            return (_py_top_help() + "\n").encode("utf-8"), b"", EXIT_OK
        if len(argv) == 1 and argv[0] in ("-v", "-V", "--version"):
            return (VERSION + "\n").encode("utf-8"), b"", EXIT_OK
        if not argv:
            return (_py_top_help() + "\n").encode("utf-8"), b"", EXIT_OK

        word = argv[0]
        if word.startswith("-"):
            raise UsageError(
                "Flags must come after the command",
                code="VALIDATION_ERROR",
                recovery=(
                    errors.run(("<command>", "[args]", "[flags]")),
                    errors.retry(
                        word,
                        lead="Move",
                        purpose="after the command instead of before it",
                    ),
                ),
            )

        rest = list(argv[1:])
        if "--help" in rest and word in ("greet", "fail"):
            return (_py_command_help(word) + "\n").encode("utf-8"), b"", EXIT_OK

        if word not in ("greet", "fail"):
            raise UsageError(
                f"Unknown command: {word}",
                code="VALIDATION_ERROR",
                recovery=(errors.retry("--help", lead="Run", purpose="to see available commands"),),
            )

        if word == "greet":
            shout = False
            if "--shout" in rest:
                rest.remove("--shout")
                shout = True
            for a in rest:
                if a.startswith("-"):
                    raise UsageError(
                        f"Unknown flag: {a}",
                        code="VALIDATION_ERROR",
                        recovery=(
                            errors.note("Run the command with --help to see supported flags"),
                        ),
                    )
            if len(rest) > 1:
                raise UsageError(
                    f"Expected 0-1 positional arguments, got {len(rest)}",
                    code="VALIDATION_ERROR",
                    recovery=(errors.note("usage: {tool} greet [NAME] [--shout]"),),
                )
            name = rest[0] if rest else "world"
            text = f"hello, {name}"
            if shout:
                text = text.upper()
            doc = "\n".join(
                [
                    toon.encode({"greeting": {"text": text}}),
                    _py_help_block(["Run `hello-axi greet --shout` to raise your voice"]),
                ]
            )
            return (redact.redact(doc) + "\n").encode("utf-8"), b"", EXIT_OK

        # word == "fail"
        for a in rest:
            if a.startswith("-"):
                raise UsageError(
                    f"Unknown flag: {a}",
                    code="VALIDATION_ERROR",
                    recovery=(errors.note("Run the command with --help to see supported flags"),),
                )
        if rest:
            raise UsageError(
                f"Expected no positional arguments, got {len(rest)}",
                code="VALIDATION_ERROR",
                recovery=(errors.note("usage: {tool} fail"),),
            )
        raise AxiError(
            "this command always fails",
            recovery=(errors.run(("greet",), purpose="to see a command that works"),),
        )
    except AxiError as err:
        return (redact.redact(_py_error_block(err)) + "\n").encode("utf-8"), b"", err.exit_code


CASES: list[tuple[str, list[str]]] = [
    ("normal default", ["greet"]),
    ("normal with name", ["greet", "Ada"]),
    ("normal shout", ["greet", "Ada", "--shout"]),
    ("top help", ["--help"]),
    ("command help", ["greet", "--help"]),
    ("bare invocation help", []),
    ("version", ["--version"]),
    ("bad flag after command", ["greet", "--wat"]),
    ("flag before command", ["--shout", "greet"]),
    ("unknown command", ["nope"]),
    ("too many positionals", ["greet", "a", "b"]),
    ("error with next step", ["fail"]),
]


def main() -> int:
    if len(sys.argv) != 2:
        print(f"usage: {sys.argv[0]} <path-to-built-hello-axi>", file=sys.stderr)
        return 2

    built = pathlib.Path(sys.argv[1]).resolve()
    if not built.is_file():
        print(f"hello-axi binary not found: {built}", file=sys.stderr)
        return 1

    scratch = os.environ.get("DEV_SCRATCH") or tempfile.gettempdir()
    with tempfile.TemporaryDirectory(prefix="axi-hello-isolated-", dir=scratch) as iso_dir:
        iso_bin = pathlib.Path(iso_dir) / "hello-axi"
        shutil.copy2(built, iso_bin)
        # Ensure nothing else sits beside the binary.
        assert list(pathlib.Path(iso_dir).iterdir()) == [iso_bin]

        for label, argv in CASES:
            py_out, py_err, py_rc = run_python_hello(argv)
            # Run the standalone Blood binary with an empty environment and cwd in the isolated dir.
            proc = subprocess.run(
                [str(iso_bin), *argv],
                cwd=iso_dir,
                env={},
                capture_output=True,
                check=False,
            )
            if (proc.stdout, proc.stderr, proc.returncode) != (py_out, py_err, py_rc):
                print(f"MISMATCH on {label!r} ({argv}):", file=sys.stderr)
                print(f"  python rc={py_rc} stdout={py_out!r} stderr={py_err!r}", file=sys.stderr)
                print(
                    f"  blood  rc={proc.returncode} stdout={proc.stdout!r} stderr={proc.stderr!r}",
                    file=sys.stderr,
                )
                return 1

    print(
        f"hello-axi parity: {len(CASES)}/{len(CASES)} cases match Python byte-for-byte (empty env, isolated dir)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
