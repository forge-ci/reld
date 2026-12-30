# macOS / Mach-O agent guide

This guide owns macOS-specific contributor policy. Read [`../../DESIGN.md`](../../DESIGN.md) §3.1
and the root [`AGENTS.md`](../../AGENTS.md) first.

## Current architecture and references

- Rust 1.98.1 is the MSRV; normal local and CI builds use the exact 1.98.1 pin, not floating
  `stable`.
- Shared CI runs `python3 ci/check_dependencies.py` before platform builds; an approved dependency
  change must update its baseline in the same reviewed change.
- macOS links currently use reld's `ld64.lld` bridge; native Mach-O code generation is future work.
- The byte-identity reference for bridge-only changes is the same pinned `ld64.lld` backend invoked
  directly with the same effective arguments, inputs, environment, and deterministic options.
- Pin the LLVM/Rust toolchain that supplies `ld64.lld`. Apple's linker is a compatibility and
  performance reference, not a byte-identity reference, because its Mach-O layout policy differs.
- Phase 1 CI runs on `macos-15` (macos-14 was retired 2026-11-02) with Xcode 16.4 selected
  explicitly, pinning Apple `ld` at `ld-1167.5` (`APPLE_XCODE_APP` / `APPLE_LD_VERSION` in `ci.yml`).

## Required evidence

For routing, argument-forwarding, output-I/O, and other behavior-preserving changes, require the
reld bridge and direct pinned `ld64.lld` invocation to emit byte-identical Mach-O artifacts. Run
each side twice before comparing candidate to reference.

UUIDs, code-signature material, paths, or other metadata must not become a blanket exemption. If an
unavoidable field changes between identical invocations, document its exact load command or byte
range, normalize only that field, and compare every other byte. Prefer deterministic generation
over normalization.

For an intentional output-policy change, compare at least the Mach header, load commands, segment
and section layout and bytes, symbol and string tables, relocations/fixups, exports, dylib and rpath
commands, unwind information, UUID, and code-signature metadata. Use `otool`, `llvm-objdump`,
`llvm-readobj`, or a committed parser with stable output, and add a focused regression test for the
expected delta.

Every executable must run on a native macOS runner with exact exit status, stdout, and stderr. Test
dynamic-library loading when the change touches dylibs, rpaths, exports, fixups, or signing. A link
performed or inspected only on Linux is not acceptance evidence.

macOS-only host mechanics (`target_os = "macos"`, `libc`, `std::os::macos`) go in
`crates/reld-core/src/platforms/platform_macos` or the shared `platform_unix` tree; the `dylint` CI
job ([`../../dylints/README.md`](../../dylints/README.md)) rejects them elsewhere.

## Consumer acceptance

Keep the locked release build eligible for Soldr cache reuse. The Rust consumer uses the
checksum-pinned xsv source and `ci/e2e/xsv.lock` because the published crate omits its lockfile.
Pass the linker and a fresh probe identifier after `soldr cargo rustc --bin xsv --` so only
the final binary needs a new invocation. Run the hashed executable from the successful JSONL
record. To check reuse, repeat with an empty work directory and the same Soldr store. Check
named dependency hits and a new matching link record on each warm run.

The three-platform consumer job builds the host-named `reld` Mach-O driver through `setup-soldr`,
then links the pinned Rust and C/C++ consumers through that release executable. Set
`RELD_INVOCATION_LOG` for every build
and require a successful JSONL record naming each expected final artifact and the `ld64.lld`
bridge. This invocation record is mandatory even when verbose compiler output appears to name reld.
Then run `xsv count`, the full pinned PCRE2 CTest suite, and the C++ name-mangling CTest natively.

## Where macOS policy lives

- Bridge and routing implementation: `crates/reld/src/` and `crates/reld-core/src/`
- Cross-platform mode validation: `ci/linker_modes.py`
- Benchmark replay and execution oracle: `ci/benchmark_runner.py`
- Consumer acceptance driver: `ci/consumer_acceptance.py`
- Platform workflows: `.github/workflows/ci.yml`, `.github/workflows/linker-modes.yml`, and
  `.github/workflows/benchmark-stats.yml`; consumer acceptance runs in
  `.github/workflows/linker-artifacts.yml`

When native Mach-O code generation lands, update this guide in the same change to name its pinned
behavioral baseline and native structural/differential test suite.
