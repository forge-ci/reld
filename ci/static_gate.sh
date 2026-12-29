#!/usr/bin/env bash
set -euo pipefail

dylint_dir=dylints/ban_platform_cfg_outside_boundary

case "${1:?expected lint, dependencies, hygiene, py-static, dylint, compile, or cross-release}" in
  lint)
    bash "$0" dependencies
    bash "$0" hygiene
    (cd "$dylint_dir" && env -u RUSTUP_TOOLCHAIN soldr lint --check --only fmt)
    env -u RUSTUP_TOOLCHAIN soldr lint --check --only dylint --locked --no-default-features
    ;;
  dependencies)
    python3 ci/check_dependencies.py
    ;;
  hygiene)
    env -u RUSTUP_TOOLCHAIN soldr lint --check --locked
    soldr cargo deny check licenses
    ;;
  py-static)
    env -u RUSTUP_TOOLCHAIN soldr lint python --check
    uvx --with pillow --with pytest --from https://github.com/forge-ci/pyrighter/releases/download/v0.3.0/pyrighter-0.3.0-py3-none-any.whl pyrighter --baselinemode lock # ci-lint: allow GEN-039 soldr 0.9.70 lint python does not run extra yet (forge-ci/soldr#5777)
    ;;
  dylint)
    (
      cd "$dylint_dir"
      # Setup Soldr exports the root workspace's stable toolchain in CI.
      unset RUSTUP_TOOLCHAIN
      soldr lint --check --only fmt
      # Use the library's pinned nightly and let Soldr provision dylint-link.
      soldr cargo test --no-run
    )
    env -u RUSTUP_TOOLCHAIN soldr lint --check --only dylint --locked
    env -u RUSTUP_TOOLCHAIN soldr lint --check --only dylint --locked --no-default-features
    ;;
  compile)
    for target in x86_64-unknown-linux-gnu aarch64-unknown-linux-gnu \
      x86_64-pc-windows-gnu x86_64-pc-windows-msvc aarch64-apple-darwin; do
      soldr cargo check --locked --workspace --all-targets --target "$target"
      soldr build --locked --workspace --all-targets --target "$target"
    done
    soldr cargo test --locked --workspace --all-targets --no-default-features --no-run
    ;;
  cross-release)
    target=x86_64-pc-windows-gnu
    # Match Setup Soldr's platform-default input, which leaves linker selection to Cargo.
    env -u SOLDR_LINKER soldr build --package reld --bin reld --release --locked --target "$target"
    file -b "${CARGO_TARGET_DIR:-target}/$target/release/reld.exe" | grep -q 'PE32'
    ;;
  *)
    printf 'unknown static gate: %s\n' "$1" >&2
    exit 2
    ;;
esac
