# pyright: strict
"""Helpers shared by the phase 1 scripts: run tools, check versions, log tests."""

from __future__ import annotations

import shutil
import subprocess
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from ci._env import EnvKey, child_env
from ci._env import get as env_get
from ci.run_logged import run_logged

REPO_ROOT = Path(__file__).resolve().parents[1]
VERSIONS = Path("versions.txt")
PLATFORM_LOG = Path("platform-tests.log")
C_MAIN = "int main(void) { return 0; }\n"


class Phase1Error(RuntimeError):
    """A phase 1 step did not do what the job needs."""


def cargo(*arguments: str) -> list[str]:
    """The Cargo command that CI configured, `soldr cargo` unless it says otherwise."""
    return [*(env_get(EnvKey.CARGO_COMMAND) or "soldr cargo").split(), *arguments]


def argv(command: Sequence[str | Path]) -> list[str]:
    """`command` with its program looked up like a shell does.

    Windows itself does not find `ld.lld.exe` for `ld.lld`, because of the dot.
    """
    program, *arguments = (str(word) for word in command)
    return [shutil.which(program) or program, *arguments]


def run(
    command: Sequence[str | Path],
    *,
    values: Mapping[EnvKey, str] | None = None,
    cwd: Path | None = None,
) -> None:
    """Show the command, then run it. A failure raises."""
    words = argv(command)
    print("+", *words, flush=True)
    environment = child_env(values=values) if values else None
    subprocess.run(words, check=True, env=environment, cwd=cwd)


def capture(
    command: Sequence[str | Path],
    *,
    values: Mapping[EnvKey, str] | None = None,
    cwd: Path | None = None,
) -> str:
    """Output of a command, stdout and stderr joined. A failure raises."""
    words = argv(command)
    print("+", *words, flush=True)
    done = subprocess.run(
        words,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        env=child_env(values=values) if values else None,
        cwd=cwd,
    )
    sys.stdout.write(done.stdout)
    if done.returncode:
        raise Phase1Error(f"{words[0]} exited with {done.returncode}")
    return done.stdout


@dataclass(frozen=True)
class Tool:
    """A reference tool and the pinned version its output has to contain."""

    command: tuple[str, ...]
    expected: str
    # How many lines of its output go into versions.txt.
    lines: int = 1


def record_versions(tools: Iterable[Tool], versions: Path = VERSIONS) -> None:
    """Write every tool's version to `versions`, then fail on the wrong ones."""
    recorded: list[str] = []
    wrong: list[str] = []
    for tool in tools:
        output = capture(tool.command)
        recorded.extend(output.splitlines()[: tool.lines])
        if tool.expected not in output:
            wrong.append(f"{tool.command[0]} is not version {tool.expected}")
    versions.write_text("".join(f"{line}\n" for line in recorded), encoding="utf-8")
    if wrong:
        raise Phase1Error("; ".join(wrong))


def log_tests(commands: Iterable[Sequence[str]], log: Path = PLATFORM_LOG) -> None:
    """Run test commands in order into one log. The first failure stops."""
    for index, command in enumerate(commands):
        print("+", *command, flush=True)
        code = run_logged(command, log, append=index > 0)
        if code:
            raise Phase1Error(
                f"tests failed with exit code {code}: {' '.join(command)}"
            )
