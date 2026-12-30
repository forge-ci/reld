"""Rust command policy shared by native CI and local entrypoints."""

import uuid


def cargo_argv(value: str, error: type[Exception] = ValueError) -> list[str]:
    # Older callers pass "cargo" as the command name. Keep that spelling
    # working without executing an unmanaged compiler or parsing shell text.
    if value not in ("soldr cargo", "cargo"):
        raise error("CARGO_COMMAND must be soldr cargo")
    return ["soldr", "cargo"]


def fresh_link_args() -> list[str]:
    """Invalidate just the final Cargo rustc unit, including a warm binary cache."""
    return ["--cfg", f"reld_probe_{uuid.uuid4().hex}"]
