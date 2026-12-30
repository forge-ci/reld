# Windows / PE-COFF agent guide

This guide owns Windows-specific contributor policy. Read [`../../DESIGN.md`](../../DESIGN.md) §3.1
and the root [`AGENTS.md`](../../AGENTS.md) first.

## Current architecture and references

- Rust 1.98.1 is the MSRV; normal local and CI builds use the exact 1.98.1 pin, not floating
  `stable`.
- Shared CI runs `python3 ci/check_dependencies.py` before platform builds; an approved dependency
  change must update its baseline in the same reviewed change.
- Windows links currently use reld's `lld-link` bridge; native PE/COFF code generation is future
  work.
- The byte-identity reference for bridge-only changes is the same pinned `lld-link` backend invoked
  directly with the same effective arguments, inputs, environment, and deterministic options.
- Pin the LLVM/Rust toolchain that supplies `lld-link`. `link.exe` is a compatibility reference,
  not a byte-identity reference, because it has different PE/COFF and PDB policies.
- The GNU COFF compatibility fixture in `ci.consumer_acceptance` uses the workflow-pinned LLVM
  18.1.8 `ld.lld -m i386pep` as its direct reference. It compares two direct links and two reld
  links byte-for-byte, disabling only the PE timestamp with `--no-insert-timestamp` on both sides,
  runs each executable natively, and checks that unresolved symbols still fail. This fixture does
  not advertise a general `x86_64-pc-windows-gnu` consumer platform; broader acceptance remains #90.

## Required evidence

For routing, argument-forwarding, output-I/O, and other behavior-preserving changes, require the
reld bridge and direct pinned `lld-link` invocation to emit byte-identical PE/COFF artifacts. Run
each side twice first. Enable deterministic linker options where supported.

PE timestamps, PDB identity/age data, paths, or other metadata must not become a blanket exemption.
If an unavoidable field changes between identical invocations, document its exact location and
meaning, normalize only that field, and compare the rest of the executable and associated PDB.

For an intentional output-policy change, compare at least COFF/PE headers, section table and bytes,
imports/exports, base relocations, exception/unwind data, resources, debug-directory entries, and
PDB association. Use `llvm-readobj`, `dumpbin`, or a committed parser with stable output, and add a
focused regression test for the expected delta.

Every executable must run on a native Windows runner with exact exit status, stdout, and stderr.
Test DLL loading or imported functionality when the change touches imports, exports, delay loading,
TLS, or runtime metadata. Cross-compilation alone is not acceptance evidence.

Windows-only host mechanics (`windows`, `std::os::windows`, `windows_sys`) go in
`crates/reld-core/src/platforms/platform_win`; the `dylint` CI job
([`../../dylints/README.md`](../../dylints/README.md)) rejects them elsewhere.

## Consumer acceptance

Keep the locked release build eligible for Soldr cache reuse. The Rust consumer uses the
checksum-pinned xsv source and `ci/e2e/xsv.lock` because the published crate omits its lockfile.
Pass the linker and a fresh probe identifier after `soldr cargo rustc --bin xsv --` so only
the final binary needs a new invocation. Run the hashed executable from the successful JSONL
record. To check reuse, repeat with an empty work directory and the same Soldr store. Check
named dependency hits and a new matching link record on each warm run.

The three-platform consumer job builds `reld-link.exe` through `setup-soldr`, then links the pinned
Rust and C/C++ consumers through the release executable. Set `RELD_INVOCATION_LOG` for every build
and require a successful JSONL record naming each expected final `.exe` and the `lld-link` bridge.
This is the proof that `reld-link.exe` was actually hit; `PATH`, compiler configuration, or verbose
command text alone is insufficient. Then run `xsv count`, the full pinned PCRE2 CTest suite, and the
C++ name-mangling CTest natively.

## Runtime DLL deployment (reld#208)

After a **successful** PE/COFF link (MinGW `ld.lld -m i386pep` or `lld-link`, in-process
llvm-ld-coff or subprocess bridge), reld copies the toolchain runtime DLLs the output needs
(`libc++.dll`, `libunwind.dll`, `libwinpthread-1.dll`, sanitizer runtimes, ...) next to the
`.exe`/`.dll`, so it runs without the toolchain on `PATH`. It is native and in-process
(`crates/reld-core/src/runtime_dlls.rs`): reld reads the output's import and delay-load tables,
keeps only toolchain runtime names, walks their imports transitively and copies anything missing or
stale. No Python, no subprocess.

The output path comes from the forwarded args (`-o <path>`, `-o<path>`, `--output=<path>`,
`--output <path>`; `/OUT:`/`-out:` for lld-link); a MinGW link without `-o` writes `a.exe`.

Search order for each DLL:

1. `RELD_RUNTIME_DIR`, if set.
2. `<toolchain root>/<arch triple>/bin`, where the root is the parent of the linker's directory.
3. `<toolchain root>/bin`.

The linker is the discovered bridge linker, or `RELD_BRIDGE_LINKER` for the in-process path.

Environment:

- `RELD_NO_DEPLOY_LIBS` — disable deployment.
- `RELD_NO_AUTO` — disable all automatic post-link conveniences, including this one.
- `RELD_NO_DEPLOY_SHARED_LIB` — skip deployment when the output is a `.dll`.
- `RELD_RUNTIME_DIR` — search this directory first.
- `RELD_LIB_DEPLOY_VERBOSE` — print deployment warnings.
- `RELD_LOG_ENGINE` — also report `reld: deployed runtime DLL <name>` and
  `reld: runtime DLL up to date <name>` lines plus warnings.

Deployment is best-effort: a missing DLL or copy failure is a warning, never an error, and the
link's exit status is never changed. A clean successful link prints nothing unless one of the two
logging variables is set.

## Where Windows policy lives

- Bridge and routing implementation: `crates/reld/src/` and `crates/reld-core/src/`
- Windows CI orchestration: `ci/windows_ci.py`
- Consumer acceptance driver: `ci/consumer_acceptance.py`
- Cross-platform mode validation: `ci/linker_modes.py`
- Benchmark replay and execution oracle: `ci/benchmark_runner.py`
- Platform workflows: `.github/workflows/ci.yml`, `.github/workflows/linker-modes.yml`, and
  `.github/workflows/benchmark-stats.yml`; consumer acceptance runs in
  `.github/workflows/linker-artifacts.yml`

When native PE/COFF code generation lands, update this guide in the same change to name its pinned
behavioral baseline and native structural/differential test suite.
