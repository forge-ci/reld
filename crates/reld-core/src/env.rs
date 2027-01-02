//! Typed environment access for reld (ENV-01..06, forge-ci/ci.yml#768).
//!
//! Every process-environment read and child-process environment write routes through this module
//! using [`EnvKey`] rather than raw string literals. The registry in `docs/env.json` is kept in
//! exact 1-to-1 sync with [`EnvKey::ALL`] by unit tests.
//!
//! Empty-string semantics: zkVM currently returns an empty string instead of `NotPresent` for
//! missing environment variables (<https://github.com/succinctlabs/sp1/issues/2883>), so
//! [`get_non_empty`] treats empty values as absent.

use crate::platforms::host::HostOs;
use std::collections::BTreeMap;
use std::ffi::OsStr;
use std::ffi::OsString;
use std::path::PathBuf;
use std::process::Command;

/// Ownership classification of an environment key.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum KeyScope {
    /// Owned by reld (`RELD_*`, `LINKER_DIFF_*`).
    Owned,
    /// Provided by the host OS, toolchain, or CI environment.
    External,
}

/// Closed enum of every environment variable registered in `docs/env.json`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum EnvKey {
    ActionsIdTokenRequestToken,
    ActionsIdTokenRequestUrl,
    BaselineSha,
    CargoCommand,
    CargoFeaturePlugins,
    CargoManifestDir,
    CargoTargetAarch64AppleDarwinLinker,
    CargoTargetAarch64AppleDarwinRustflags,
    CargoTargetDir,
    CargoTargetX8664PcWindowsMsvcLinker,
    CargoTermColor,
    Cc,
    Ci,
    Clang,
    ClicolorForce,
    CollectGcc,
    CollectGccOptions,
    DyldFallbackLibraryPath,
    ForgeArtifactCacheUrl,
    ForgeArtifactDaemonUrl,
    ForgeArtifactDownloadToken,
    ForgeArtifactPurgeToken,
    ForgeArtifactUploaderUrl,
    ForgeArtifactUploadToken,
    ForgeArtifactUseOidc,
    GhToken,
    GithubActions,
    GithubPath,
    GithubRef,
    GithubRepository,
    GithubRunAttempt,
    GithubRunId,
    GithubSha,
    GithubStepSummary,
    GithubWorkspace,
    InSoldrPid,
    InSoldrRole,
    ImageOs,
    ImageVersion,
    LdLibraryPath,
    LibraryPath,
    LinkerDiffFocusFunction,
    LldVersion,
    MsvcLinkVersion,
    Nextest,
    NixDontSetRpath,
    NixLdflags,
    NixStore,
    NoColor,
    OutDir,
    Path,
    Phase1NextestArchive,
    ProgramFiles,
    ReldBenchmarkPagesUrl,
    ReldBenchmarkPublishOutcome,
    ReldBenchmarkRawBaseUrl,
    ReldBridgeLinker,
    ReldDhatOutput,
    ReldDifftestInjectBug,
    ReldDifftestReld,
    ReldEngine,
    ReldExternalLinker,
    ReldExternalTests,
    ReldFilesPerGroup,
    ReldForceSframeBacktrace,
    ReldIgnoreSkip,
    ReldInvocationLog,
    ReldLibDeployVerbose,
    ReldLlvmLd,
    ReldLog,
    ReldLogEngine,
    ReldMalfunction,
    ReldNoAuto,
    ReldNoDeployLibs,
    ReldNoDeploySharedLib,
    ReldPerfettoOut,
    ReldPrintAllocations,
    ReldReferenceLinker,
    ReldRuntimeDir,
    ReldSaveBase,
    ReldSaveDir,
    ReldSavePluginOutputs,
    ReldSaveSkipLinking,
    ReldSkipSframeBacktrace,
    ReldTestBuildDir,
    ReldTestConfig,
    ReldTestCross,
    ReldTestIgnoreFormat,
    ReldTestPrintTiming,
    ReldTestRecord,
    ReldUnsupported,
    ReldValidateOutput,
    ReldVerifyAllocations,
    ReldWriteLayout,
    ReldWriteTrace,
    RunnerArch,
    RunnerEnvironment,
    RunnerName,
    RunnerOs,
    RunnerTemp,
    RustupToolchain,
    SoldrLinker,
    Term,
    VcToolsInstallDir,
}

impl EnvKey {
    /// Every registered environment key, in canonical `docs/env.json` sort order.
    pub const ALL: &'static [Self] = &[
        Self::ActionsIdTokenRequestToken,
        Self::ActionsIdTokenRequestUrl,
        Self::BaselineSha,
        Self::CargoCommand,
        Self::CargoFeaturePlugins,
        Self::CargoManifestDir,
        Self::CargoTargetAarch64AppleDarwinLinker,
        Self::CargoTargetAarch64AppleDarwinRustflags,
        Self::CargoTargetDir,
        Self::CargoTargetX8664PcWindowsMsvcLinker,
        Self::CargoTermColor,
        Self::Cc,
        Self::Ci,
        Self::Clang,
        Self::ClicolorForce,
        Self::CollectGcc,
        Self::CollectGccOptions,
        Self::DyldFallbackLibraryPath,
        Self::ForgeArtifactCacheUrl,
        Self::ForgeArtifactDaemonUrl,
        Self::ForgeArtifactDownloadToken,
        Self::ForgeArtifactPurgeToken,
        Self::ForgeArtifactUploaderUrl,
        Self::ForgeArtifactUploadToken,
        Self::ForgeArtifactUseOidc,
        Self::GhToken,
        Self::GithubActions,
        Self::GithubPath,
        Self::GithubRef,
        Self::GithubRepository,
        Self::GithubRunAttempt,
        Self::GithubRunId,
        Self::GithubSha,
        Self::GithubStepSummary,
        Self::GithubWorkspace,
        Self::InSoldrPid,
        Self::InSoldrRole,
        Self::ImageOs,
        Self::ImageVersion,
        Self::LdLibraryPath,
        Self::LibraryPath,
        Self::LinkerDiffFocusFunction,
        Self::LldVersion,
        Self::MsvcLinkVersion,
        Self::Nextest,
        Self::NixDontSetRpath,
        Self::NixLdflags,
        Self::NixStore,
        Self::NoColor,
        Self::OutDir,
        Self::Path,
        Self::Phase1NextestArchive,
        Self::ProgramFiles,
        Self::ReldBenchmarkPagesUrl,
        Self::ReldBenchmarkPublishOutcome,
        Self::ReldBenchmarkRawBaseUrl,
        Self::ReldBridgeLinker,
        Self::ReldDhatOutput,
        Self::ReldDifftestInjectBug,
        Self::ReldDifftestReld,
        Self::ReldEngine,
        Self::ReldExternalLinker,
        Self::ReldExternalTests,
        Self::ReldFilesPerGroup,
        Self::ReldForceSframeBacktrace,
        Self::ReldIgnoreSkip,
        Self::ReldInvocationLog,
        Self::ReldLibDeployVerbose,
        Self::ReldLlvmLd,
        Self::ReldLog,
        Self::ReldLogEngine,
        Self::ReldMalfunction,
        Self::ReldNoAuto,
        Self::ReldNoDeployLibs,
        Self::ReldNoDeploySharedLib,
        Self::ReldPerfettoOut,
        Self::ReldPrintAllocations,
        Self::ReldReferenceLinker,
        Self::ReldRuntimeDir,
        Self::ReldSaveBase,
        Self::ReldSaveDir,
        Self::ReldSavePluginOutputs,
        Self::ReldSaveSkipLinking,
        Self::ReldSkipSframeBacktrace,
        Self::ReldTestBuildDir,
        Self::ReldTestConfig,
        Self::ReldTestCross,
        Self::ReldTestIgnoreFormat,
        Self::ReldTestPrintTiming,
        Self::ReldTestRecord,
        Self::ReldUnsupported,
        Self::ReldValidateOutput,
        Self::ReldVerifyAllocations,
        Self::ReldWriteLayout,
        Self::ReldWriteTrace,
        Self::RunnerArch,
        Self::RunnerEnvironment,
        Self::RunnerName,
        Self::RunnerOs,
        Self::RunnerTemp,
        Self::RustupToolchain,
        Self::SoldrLinker,
        Self::Term,
        Self::VcToolsInstallDir,
    ];

    /// The exact environment variable name as read from the OS.
    #[must_use]
    #[expect(clippy::too_many_lines, reason = "over the limit before #272")]
    pub const fn name(self) -> &'static str {
        match self {
            Self::ActionsIdTokenRequestToken => "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
            Self::ActionsIdTokenRequestUrl => "ACTIONS_ID_TOKEN_REQUEST_URL",
            Self::BaselineSha => "BASELINE_SHA",
            Self::CargoCommand => "CARGO_COMMAND",
            Self::CargoFeaturePlugins => "CARGO_FEATURE_PLUGINS",
            Self::CargoManifestDir => "CARGO_MANIFEST_DIR",
            Self::CargoTargetAarch64AppleDarwinLinker => "CARGO_TARGET_AARCH64_APPLE_DARWIN_LINKER",
            Self::CargoTargetAarch64AppleDarwinRustflags => {
                "CARGO_TARGET_AARCH64_APPLE_DARWIN_RUSTFLAGS"
            }
            Self::CargoTargetDir => "CARGO_TARGET_DIR",
            Self::CargoTargetX8664PcWindowsMsvcLinker => {
                "CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_LINKER"
            }
            Self::CargoTermColor => "CARGO_TERM_COLOR",
            Self::Cc => "CC",
            Self::Ci => "CI",
            Self::Clang => "CLANG",
            Self::ClicolorForce => "CLICOLOR_FORCE",
            Self::CollectGcc => "COLLECT_GCC",
            Self::CollectGccOptions => "COLLECT_GCC_OPTIONS",
            Self::DyldFallbackLibraryPath => "DYLD_FALLBACK_LIBRARY_PATH",
            Self::ForgeArtifactCacheUrl => "FORGE_ARTIFACT_CACHE_URL",
            Self::ForgeArtifactDaemonUrl => "FORGE_ARTIFACT_DAEMON_URL",
            Self::ForgeArtifactDownloadToken => "FORGE_ARTIFACT_DOWNLOAD_TOKEN",
            Self::ForgeArtifactPurgeToken => "FORGE_ARTIFACT_PURGE_TOKEN",
            Self::ForgeArtifactUploaderUrl => "FORGE_ARTIFACT_UPLOADER_URL",
            Self::ForgeArtifactUploadToken => "FORGE_ARTIFACT_UPLOAD_TOKEN",
            Self::ForgeArtifactUseOidc => "FORGE_ARTIFACT_USE_OIDC",
            Self::GhToken => "GH_TOKEN",
            Self::GithubActions => "GITHUB_ACTIONS",
            Self::GithubPath => "GITHUB_PATH",
            Self::GithubRef => "GITHUB_REF",
            Self::GithubRepository => "GITHUB_REPOSITORY",
            Self::GithubRunAttempt => "GITHUB_RUN_ATTEMPT",
            Self::GithubRunId => "GITHUB_RUN_ID",
            Self::GithubSha => "GITHUB_SHA",
            Self::GithubStepSummary => "GITHUB_STEP_SUMMARY",
            Self::GithubWorkspace => "GITHUB_WORKSPACE",
            Self::InSoldrPid => "IN_SOLDR_PID",
            Self::InSoldrRole => "IN_SOLDR_ROLE",
            Self::ImageOs => "ImageOS",
            Self::ImageVersion => "ImageVersion",
            Self::LdLibraryPath => "LD_LIBRARY_PATH",
            Self::LibraryPath => "LIBRARY_PATH",
            Self::LinkerDiffFocusFunction => "LINKER_DIFF_FOCUS_FUNCTION",
            Self::LldVersion => "LLD_VERSION",
            Self::MsvcLinkVersion => "MSVC_LINK_VERSION",
            Self::Nextest => "NEXTEST",
            Self::NixDontSetRpath => "NIX_DONT_SET_RPATH",
            Self::NixLdflags => "NIX_LDFLAGS",
            Self::NixStore => "NIX_STORE",
            Self::NoColor => "NO_COLOR",
            Self::OutDir => "OUT_DIR",
            Self::Path => "PATH",
            Self::Phase1NextestArchive => "PHASE1_NEXTEST_ARCHIVE",
            Self::ProgramFiles => "ProgramFiles",
            Self::ReldBenchmarkPagesUrl => "RELD_BENCHMARK_PAGES_URL",
            Self::ReldBenchmarkPublishOutcome => "RELD_BENCHMARK_PUBLISH_OUTCOME",
            Self::ReldBenchmarkRawBaseUrl => "RELD_BENCHMARK_RAW_BASE_URL",
            Self::ReldBridgeLinker => "RELD_BRIDGE_LINKER",
            Self::ReldDhatOutput => "RELD_DHAT_OUTPUT",
            Self::ReldDifftestInjectBug => "RELD_DIFFTEST_INJECT_BUG",
            Self::ReldDifftestReld => "RELD_DIFFTEST_RELD",
            Self::ReldEngine => "RELD_ENGINE",
            Self::ReldExternalLinker => "RELD_EXTERNAL_LINKER",
            Self::ReldExternalTests => "RELD_EXTERNAL_TESTS",
            Self::ReldFilesPerGroup => "RELD_FILES_PER_GROUP",
            Self::ReldForceSframeBacktrace => "RELD_FORCE_SFRAME_BACKTRACE",
            Self::ReldIgnoreSkip => "RELD_IGNORE_SKIP",
            Self::ReldInvocationLog => "RELD_INVOCATION_LOG",
            Self::ReldLibDeployVerbose => "RELD_LIB_DEPLOY_VERBOSE",
            Self::ReldLlvmLd => "RELD_LLVM_LD",
            Self::ReldLog => "RELD_LOG",
            Self::ReldLogEngine => "RELD_LOG_ENGINE",
            Self::ReldMalfunction => "RELD_MALFUNCTION",
            Self::ReldNoAuto => "RELD_NO_AUTO",
            Self::ReldNoDeployLibs => "RELD_NO_DEPLOY_LIBS",
            Self::ReldNoDeploySharedLib => "RELD_NO_DEPLOY_SHARED_LIB",
            Self::ReldPerfettoOut => "RELD_PERFETTO_OUT",
            Self::ReldPrintAllocations => "RELD_PRINT_ALLOCATIONS",
            Self::ReldReferenceLinker => "RELD_REFERENCE_LINKER",
            Self::ReldRuntimeDir => "RELD_RUNTIME_DIR",
            Self::ReldSaveBase => "RELD_SAVE_BASE",
            Self::ReldSaveDir => "RELD_SAVE_DIR",
            Self::ReldSavePluginOutputs => "RELD_SAVE_PLUGIN_OUTPUTS",
            Self::ReldSaveSkipLinking => "RELD_SAVE_SKIP_LINKING",
            Self::ReldSkipSframeBacktrace => "RELD_SKIP_SFRAME_BACKTRACE",
            Self::ReldTestBuildDir => "RELD_TEST_BUILD_DIR",
            Self::ReldTestConfig => "RELD_TEST_CONFIG",
            Self::ReldTestCross => "RELD_TEST_CROSS",
            Self::ReldTestIgnoreFormat => "RELD_TEST_IGNORE_FORMAT",
            Self::ReldTestPrintTiming => "RELD_TEST_PRINT_TIMING",
            Self::ReldTestRecord => "RELD_TEST_RECORD",
            Self::ReldUnsupported => "RELD_UNSUPPORTED",
            Self::ReldValidateOutput => "RELD_VALIDATE_OUTPUT",
            Self::ReldVerifyAllocations => "RELD_VERIFY_ALLOCATIONS",
            Self::ReldWriteLayout => "RELD_WRITE_LAYOUT",
            Self::ReldWriteTrace => "RELD_WRITE_TRACE",
            Self::RunnerArch => "RUNNER_ARCH",
            Self::RunnerEnvironment => "RUNNER_ENVIRONMENT",
            Self::RunnerName => "RUNNER_NAME",
            Self::RunnerOs => "RUNNER_OS",
            Self::RunnerTemp => "RUNNER_TEMP",
            Self::RustupToolchain => "RUSTUP_TOOLCHAIN",
            Self::SoldrLinker => "SOLDR_LINKER",
            Self::Term => "TERM",
            Self::VcToolsInstallDir => "VCToolsInstallDir",
        }
    }

    /// The canonical PascalCase symbol name matching `docs/env.json`.
    #[must_use]
    #[expect(clippy::too_many_lines, reason = "over the limit before #272")]
    pub const fn symbol(self) -> &'static str {
        match self {
            Self::ActionsIdTokenRequestToken => "ActionsIdTokenRequestToken",
            Self::ActionsIdTokenRequestUrl => "ActionsIdTokenRequestUrl",
            Self::BaselineSha => "BaselineSha",
            Self::CargoCommand => "CargoCommand",
            Self::CargoFeaturePlugins => "CargoFeaturePlugins",
            Self::CargoManifestDir => "CargoManifestDir",
            Self::CargoTargetAarch64AppleDarwinLinker => "CargoTargetAarch64AppleDarwinLinker",
            Self::CargoTargetAarch64AppleDarwinRustflags => {
                "CargoTargetAarch64AppleDarwinRustflags"
            }
            Self::CargoTargetDir => "CargoTargetDir",
            Self::CargoTargetX8664PcWindowsMsvcLinker => "CargoTargetX8664PcWindowsMsvcLinker",
            Self::CargoTermColor => "CargoTermColor",
            Self::Cc => "Cc",
            Self::Ci => "Ci",
            Self::Clang => "Clang",
            Self::ClicolorForce => "ClicolorForce",
            Self::CollectGcc => "CollectGcc",
            Self::CollectGccOptions => "CollectGccOptions",
            Self::DyldFallbackLibraryPath => "DyldFallbackLibraryPath",
            Self::ForgeArtifactCacheUrl => "ForgeArtifactCacheUrl",
            Self::ForgeArtifactDaemonUrl => "ForgeArtifactDaemonUrl",
            Self::ForgeArtifactDownloadToken => "ForgeArtifactDownloadToken",
            Self::ForgeArtifactPurgeToken => "ForgeArtifactPurgeToken",
            Self::ForgeArtifactUploaderUrl => "ForgeArtifactUploaderUrl",
            Self::ForgeArtifactUploadToken => "ForgeArtifactUploadToken",
            Self::ForgeArtifactUseOidc => "ForgeArtifactUseOidc",
            Self::GhToken => "GhToken",
            Self::GithubActions => "GithubActions",
            Self::GithubPath => "GithubPath",
            Self::GithubRef => "GithubRef",
            Self::GithubRepository => "GithubRepository",
            Self::GithubRunAttempt => "GithubRunAttempt",
            Self::GithubRunId => "GithubRunId",
            Self::GithubSha => "GithubSha",
            Self::GithubStepSummary => "GithubStepSummary",
            Self::GithubWorkspace => "GithubWorkspace",
            Self::InSoldrPid => "InSoldrPid",
            Self::InSoldrRole => "InSoldrRole",
            Self::ImageOs => "ImageOs",
            Self::ImageVersion => "ImageVersion",
            Self::LdLibraryPath => "LdLibraryPath",
            Self::LibraryPath => "LibraryPath",
            Self::LinkerDiffFocusFunction => "LinkerDiffFocusFunction",
            Self::LldVersion => "LldVersion",
            Self::MsvcLinkVersion => "MsvcLinkVersion",
            Self::Nextest => "Nextest",
            Self::NixDontSetRpath => "NixDontSetRpath",
            Self::NixLdflags => "NixLdflags",
            Self::NixStore => "NixStore",
            Self::NoColor => "NoColor",
            Self::OutDir => "OutDir",
            Self::Path => "Path",
            Self::Phase1NextestArchive => "Phase1NextestArchive",
            Self::ProgramFiles => "ProgramFiles",
            Self::ReldBenchmarkPagesUrl => "ReldBenchmarkPagesUrl",
            Self::ReldBenchmarkPublishOutcome => "ReldBenchmarkPublishOutcome",
            Self::ReldBenchmarkRawBaseUrl => "ReldBenchmarkRawBaseUrl",
            Self::ReldBridgeLinker => "ReldBridgeLinker",
            Self::ReldDhatOutput => "ReldDhatOutput",
            Self::ReldDifftestInjectBug => "ReldDifftestInjectBug",
            Self::ReldDifftestReld => "ReldDifftestReld",
            Self::ReldEngine => "ReldEngine",
            Self::ReldExternalLinker => "ReldExternalLinker",
            Self::ReldExternalTests => "ReldExternalTests",
            Self::ReldFilesPerGroup => "ReldFilesPerGroup",
            Self::ReldForceSframeBacktrace => "ReldForceSframeBacktrace",
            Self::ReldIgnoreSkip => "ReldIgnoreSkip",
            Self::ReldInvocationLog => "ReldInvocationLog",
            Self::ReldLibDeployVerbose => "ReldLibDeployVerbose",
            Self::ReldLlvmLd => "ReldLlvmLd",
            Self::ReldLog => "ReldLog",
            Self::ReldLogEngine => "ReldLogEngine",
            Self::ReldMalfunction => "ReldMalfunction",
            Self::ReldNoAuto => "ReldNoAuto",
            Self::ReldNoDeployLibs => "ReldNoDeployLibs",
            Self::ReldNoDeploySharedLib => "ReldNoDeploySharedLib",
            Self::ReldPerfettoOut => "ReldPerfettoOut",
            Self::ReldPrintAllocations => "ReldPrintAllocations",
            Self::ReldReferenceLinker => "ReldReferenceLinker",
            Self::ReldRuntimeDir => "ReldRuntimeDir",
            Self::ReldSaveBase => "ReldSaveBase",
            Self::ReldSaveDir => "ReldSaveDir",
            Self::ReldSavePluginOutputs => "ReldSavePluginOutputs",
            Self::ReldSaveSkipLinking => "ReldSaveSkipLinking",
            Self::ReldSkipSframeBacktrace => "ReldSkipSframeBacktrace",
            Self::ReldTestBuildDir => "ReldTestBuildDir",
            Self::ReldTestConfig => "ReldTestConfig",
            Self::ReldTestCross => "ReldTestCross",
            Self::ReldTestIgnoreFormat => "ReldTestIgnoreFormat",
            Self::ReldTestPrintTiming => "ReldTestPrintTiming",
            Self::ReldTestRecord => "ReldTestRecord",
            Self::ReldUnsupported => "ReldUnsupported",
            Self::ReldValidateOutput => "ReldValidateOutput",
            Self::ReldVerifyAllocations => "ReldVerifyAllocations",
            Self::ReldWriteLayout => "ReldWriteLayout",
            Self::ReldWriteTrace => "ReldWriteTrace",
            Self::RunnerArch => "RunnerArch",
            Self::RunnerEnvironment => "RunnerEnvironment",
            Self::RunnerName => "RunnerName",
            Self::RunnerOs => "RunnerOs",
            Self::RunnerTemp => "RunnerTemp",
            Self::RustupToolchain => "RustupToolchain",
            Self::SoldrLinker => "SoldrLinker",
            Self::Term => "Term",
            Self::VcToolsInstallDir => "VcToolsInstallDir",
        }
    }

    /// Whether this key is owned by reld or belongs to an external system.
    #[must_use]
    pub const fn scope(self) -> KeyScope {
        match self {
            Self::LinkerDiffFocusFunction
            | Self::ReldBenchmarkPagesUrl
            | Self::ReldBenchmarkPublishOutcome
            | Self::ReldBenchmarkRawBaseUrl
            | Self::ReldBridgeLinker
            | Self::ReldDhatOutput
            | Self::ReldDifftestInjectBug
            | Self::ReldDifftestReld
            | Self::ReldEngine
            | Self::ReldExternalLinker
            | Self::ReldExternalTests
            | Self::ReldFilesPerGroup
            | Self::ReldForceSframeBacktrace
            | Self::ReldIgnoreSkip
            | Self::ReldInvocationLog
            | Self::ReldLibDeployVerbose
            | Self::ReldLlvmLd
            | Self::ReldLog
            | Self::ReldLogEngine
            | Self::ReldMalfunction
            | Self::ReldNoAuto
            | Self::ReldNoDeployLibs
            | Self::ReldNoDeploySharedLib
            | Self::ReldPerfettoOut
            | Self::ReldPrintAllocations
            | Self::ReldReferenceLinker
            | Self::ReldRuntimeDir
            | Self::ReldSaveBase
            | Self::ReldSaveDir
            | Self::ReldSavePluginOutputs
            | Self::ReldSaveSkipLinking
            | Self::ReldSkipSframeBacktrace
            | Self::ReldTestBuildDir
            | Self::ReldTestConfig
            | Self::ReldTestCross
            | Self::ReldTestIgnoreFormat
            | Self::ReldTestPrintTiming
            | Self::ReldTestRecord
            | Self::ReldUnsupported
            | Self::ReldValidateOutput
            | Self::ReldVerifyAllocations
            | Self::ReldWriteLayout
            | Self::ReldWriteTrace => KeyScope::Owned,
            _ => KeyScope::External,
        }
    }

    /// Resolve a registered environment variable name to its typed [`EnvKey`].
    #[must_use]
    pub fn from_name(name: &str) -> Option<Self> {
        Self::ALL.iter().copied().find(|key| key.name() == name)
    }
}

/// Canonical boolean environment-flag parser (ENV-05).
///
/// Trims ASCII whitespace and matches case-insensitively:
/// - `1` / `true` / `yes` / `on` -> `Some(true)`
/// - `0` / `false` / `no` / `off` -> `Some(false)`
/// - Anything else (including empty strings) -> `None`.
#[must_use]
pub fn parse_env_flag(raw: &str) -> Option<bool> {
    let trimmed = raw.trim();
    if trimmed.eq_ignore_ascii_case("1")
        || trimmed.eq_ignore_ascii_case("true")
        || trimmed.eq_ignore_ascii_case("yes")
        || trimmed.eq_ignore_ascii_case("on")
    {
        Some(true)
    } else if trimmed.eq_ignore_ascii_case("0")
        || trimmed.eq_ignore_ascii_case("false")
        || trimmed.eq_ignore_ascii_case("no")
        || trimmed.eq_ignore_ascii_case("off")
    {
        Some(false)
    } else {
        None
    }
}

/// Read a typed environment key as an `OsString`.
#[must_use]
pub fn get_os(key: EnvKey) -> Option<OsString> {
    std::env::var_os(key.name())
}

/// Read a typed environment key as a UTF-8 `String` (preserving empty strings).
#[must_use]
pub fn get_string(key: EnvKey) -> Option<String> {
    std::env::var(key.name()).ok()
}

/// Read a typed environment key as a non-empty UTF-8 `String` (zkVM-safe).
#[must_use]
pub fn get_non_empty(key: EnvKey) -> Option<String> {
    let value = std::env::var(key.name()).ok()?;
    if value.is_empty() { None } else { Some(value) }
}

/// Read a typed environment key as a non-empty `PathBuf`.
#[must_use]
pub fn get_path(key: EnvKey) -> Option<PathBuf> {
    let value = std::env::var_os(key.name())?;
    if value.is_empty() {
        None
    } else {
        Some(PathBuf::from(value))
    }
}

/// Return whether a typed environment key is present in the process environment.
#[must_use]
pub fn is_present(key: EnvKey) -> bool {
    std::env::var_os(key.name()).is_some()
}

/// Parse a typed environment key as a boolean flag using [`parse_env_flag`].
/// Unset, empty, or unrecognized values return `None`.
#[must_use]
pub fn env_flag_opt(key: EnvKey) -> Option<bool> {
    let value = std::env::var(key.name()).ok()?;
    parse_env_flag(&value)
}

/// Parse a typed environment key as a boolean flag, defaulting to `false` when unset or invalid.
#[must_use]
pub fn env_flag(key: EnvKey) -> bool {
    env_flag_opt(key).unwrap_or(false)
}

/// Lookup an environment variable by registered name only; returns `None` for unregistered keys.
#[must_use]
pub fn get_os_registered(name: &str) -> Option<OsString> {
    EnvKey::from_name(name).and_then(get_os)
}

/// Extension trait for setting and removing typed [`EnvKey`] entries on [`Command`].
pub trait CommandEnvExt {
    /// Set a registered environment key on this child command.
    fn env_key(&mut self, key: EnvKey, value: impl AsRef<OsStr>) -> &mut Self;

    /// Remove a registered environment key from this child command.
    fn env_key_remove(&mut self, key: EnvKey) -> &mut Self;
}

impl CommandEnvExt for Command {
    fn env_key(&mut self, key: EnvKey, value: impl AsRef<OsStr>) -> &mut Self {
        self.env(key.name(), value)
    }

    fn env_key_remove(&mut self, key: EnvKey) -> &mut Self {
        self.env_remove(key.name())
    }
}

/// Immutable, typed environment snapshot captured from the OS or injected in tests.
#[derive(Debug, Clone, Default)]
pub struct Snapshot {
    known: BTreeMap<EnvKey, OsString>,
}

impl Snapshot {
    /// Capture the current process environment once.
    #[must_use]
    pub fn capture() -> Self {
        Self::from_pairs(std::env::vars_os())
    }

    /// Construct a snapshot from injected `(key, value)` pairs without touching global state.
    #[must_use]
    pub fn from_pairs<K, V>(pairs: impl IntoIterator<Item = (K, V)>) -> Self
    where
        K: Into<OsString>,
        V: Into<OsString>,
    {
        Self::from_pairs_for(
            pairs,
            matches!(crate::platforms::host::os(), HostOs::Windows),
        )
    }

    /// Construct a snapshot using explicit platform case-sensitivity rules.
    #[must_use]
    pub fn from_pairs_for<K, V>(pairs: impl IntoIterator<Item = (K, V)>, windows: bool) -> Self
    where
        K: Into<OsString>,
        V: Into<OsString>,
    {
        let mut known = BTreeMap::new();
        for (raw_key, raw_val) in pairs {
            let k: OsString = raw_key.into();
            let v: OsString = raw_val.into();
            if let Some(name) = k.to_str()
                && let Some(&key) = EnvKey::ALL.iter().find(|candidate| {
                    name == candidate.name()
                        || (windows && name.eq_ignore_ascii_case(candidate.name()))
                })
            {
                known.insert(key, v);
            }
        }
        Self { known }
    }

    /// Raw native value for a known typed key.
    #[must_use]
    pub fn get_os(&self, key: EnvKey) -> Option<&OsStr> {
        self.known.get(&key).map(OsString::as_os_str)
    }

    /// UTF-8 value for a known typed key.
    #[must_use]
    pub fn get_str(&self, key: EnvKey) -> Option<&str> {
        self.get_os(key)?.to_str()
    }

    /// Non-empty UTF-8 value for a known typed key.
    #[must_use]
    pub fn get_non_empty(&self, key: EnvKey) -> Option<&str> {
        let value = self.get_str(key)?;
        if value.is_empty() { None } else { Some(value) }
    }

    /// Return whether a typed key is present in this snapshot.
    #[must_use]
    pub fn is_present(&self, key: EnvKey) -> bool {
        self.known.contains_key(&key)
    }

    /// Parse a typed key as a boolean flag using [`parse_env_flag`].
    #[must_use]
    pub fn flag_opt(&self, key: EnvKey) -> Option<bool> {
        parse_env_flag(self.get_str(key)?)
    }

    /// Parse a typed key as a boolean flag, defaulting to `false`.
    #[must_use]
    pub fn flag(&self, key: EnvKey) -> bool {
        self.flag_opt(key).unwrap_or(false)
    }
}

/// Allowlisted child-process environment overrides built from [`EnvKey`].
#[derive(Debug, Default, Clone)]
pub struct ChildEnv {
    set: BTreeMap<EnvKey, OsString>,
    remove: Vec<EnvKey>,
}

impl ChildEnv {
    #[must_use]
    pub fn new() -> Self {
        Self::default()
    }

    #[must_use]
    pub fn set(mut self, key: EnvKey, value: impl Into<OsString>) -> Self {
        self.remove.retain(|k| *k != key);
        self.set.insert(key, value.into());
        self
    }

    #[must_use]
    pub fn remove(mut self, key: EnvKey) -> Self {
        self.set.remove(&key);
        if !self.remove.contains(&key) {
            self.remove.push(key);
        }
        self
    }

    /// Apply only the allowlisted mutations to a child `Command`.
    pub fn apply(&self, command: &mut Command) {
        for &key in &self.remove {
            command.env_key_remove(key);
        }
        for (&key, value) in &self.set {
            command.env_key(key, value);
        }
    }
}

/// Test-only scoped environment mutation guard using typed [`EnvKey`].
#[cfg(test)]
pub(crate) struct EnvVarGuard {
    key: EnvKey,
    previous: Option<OsString>,
}

#[cfg(test)]
impl EnvVarGuard {
    /// Sets `key` to `value`. Callers must hold a process-wide test lock for the guard's lifetime.
    pub(crate) fn set(key: EnvKey, value: impl AsRef<OsStr>) -> Self {
        let previous = std::env::var_os(key.name());
        // SAFETY: Callers serialize tests that mutate process environment via a shared mutex.
        unsafe { std::env::set_var(key.name(), value) };
        Self { key, previous }
    }
}

#[cfg(test)]
impl Drop for EnvVarGuard {
    fn drop(&mut self) {
        // SAFETY: See `set`.
        unsafe {
            match &self.previous {
                Some(value) => std::env::set_var(self.key.name(), value),
                None => std::env::remove_var(self.key.name()),
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashSet;

    #[derive(serde::Deserialize)]
    struct EnvRegistryDoc {
        keys: Vec<EnvRegistryEntry>,
    }

    #[derive(serde::Deserialize)]
    struct EnvRegistryEntry {
        name: String,
        symbol: String,
        #[serde(rename = "type")]
        kind: String,
        owner: String,
        visibility: String,
        #[allow(dead_code)]
        default: Option<String>,
        help: String,
    }

    #[test]
    fn env_key_all_matches_docs_env_json_exactly() {
        let manifest = std::env::var_os("CARGO_MANIFEST_DIR")
            .map(PathBuf::from)
            .filter(|dir| dir.is_dir())
            .unwrap_or_else(|| PathBuf::from(env!("CARGO_MANIFEST_DIR")));
        let registry_path = manifest
            .parent()
            .unwrap()
            .parent()
            .unwrap()
            .join("docs")
            .join("env.json");
        let raw = std::fs::read_to_string(&registry_path)
            .unwrap_or_else(|e| panic!("failed to read {}: {e}", registry_path.display()));
        let doc: EnvRegistryDoc = serde_yaml::from_str(&raw)
            .unwrap_or_else(|e| panic!("failed to parse {}: {e}", registry_path.display()));

        let mut seen_names = HashSet::new();
        let mut seen_symbols = HashSet::new();
        for entry in &doc.keys {
            assert!(
                seen_names.insert(entry.name.as_str()),
                "duplicate name in docs/env.json: {}",
                entry.name
            );
            assert!(
                seen_symbols.insert(entry.symbol.as_str()),
                "duplicate symbol in docs/env.json: {}",
                entry.symbol
            );
            assert!(
                matches!(entry.kind.as_str(), "string" | "bool" | "int" | "path"),
                "unexpected type {} for {}",
                entry.kind,
                entry.name
            );
            assert!(
                matches!(entry.owner.as_str(), "reld" | "foreign"),
                "unexpected owner {} for {}",
                entry.owner,
                entry.name
            );
            assert!(
                matches!(entry.visibility.as_str(), "public" | "internal"),
                "unexpected visibility {} for {}",
                entry.visibility,
                entry.name
            );
            assert!(
                !entry.help.trim().is_empty(),
                "empty help for {}",
                entry.name
            );
        }

        let mut sorted_names: Vec<&str> = doc.keys.iter().map(|e| e.name.as_str()).collect();
        sorted_names.sort_unstable();
        let actual_names: Vec<&str> = doc.keys.iter().map(|e| e.name.as_str()).collect();
        assert_eq!(
            actual_names, sorted_names,
            "docs/env.json must be sorted by name"
        );

        let rust_pairs: Vec<(&str, &str)> =
            EnvKey::ALL.iter().map(|k| (k.name(), k.symbol())).collect();
        let doc_pairs: Vec<(&str, &str)> = doc
            .keys
            .iter()
            .map(|e| (e.name.as_str(), e.symbol.as_str()))
            .collect();
        assert_eq!(
            rust_pairs, doc_pairs,
            "EnvKey::ALL and docs/env.json drifted out of sync"
        );
    }

    #[test]
    fn parse_env_flag_handles_truthy_falsy_and_invalid_values() {
        for truthy in ["1", "true", "TRUE", "Yes", "on", " ON ", "\ttrue\n"] {
            assert_eq!(parse_env_flag(truthy), Some(true), "{truthy:?}");
        }
        for falsy in ["0", "false", "FALSE", "No", "off", " OFF ", " 0 "] {
            assert_eq!(parse_env_flag(falsy), Some(false), "{falsy:?}");
        }
        for invalid in ["", "   ", "maybe", "2", "/opt/llvm_ld.so", "enabled"] {
            assert_eq!(parse_env_flag(invalid), None, "{invalid:?}");
        }
    }

    #[test]
    fn snapshot_respects_platform_case_rules_and_flag_parsing() {
        let pairs = [
            ("reld_validate_output", "true"),
            ("reld_llvm_ld", "OFF"),
            ("RELD_ENGINE", ""),
        ];
        let win = Snapshot::from_pairs_for(pairs, true);
        assert!(win.flag(EnvKey::ReldValidateOutput));
        assert_eq!(win.flag_opt(EnvKey::ReldLlvmLd), Some(false));
        assert!(win.is_present(EnvKey::ReldEngine));
        assert!(win.get_non_empty(EnvKey::ReldEngine).is_none());

        let unix = Snapshot::from_pairs_for(pairs, false);
        assert!(!unix.flag(EnvKey::ReldValidateOutput));
        assert_eq!(unix.flag_opt(EnvKey::ReldLlvmLd), None);
        assert!(unix.is_present(EnvKey::ReldEngine));
    }

    #[test]
    fn child_env_set_and_remove_are_mutually_exclusive() {
        let env = ChildEnv::new()
            .set(EnvKey::ReldLogEngine, "1")
            .remove(EnvKey::ReldLogEngine)
            .set(EnvKey::ReldLlvmLd, "off");
        assert!(!env.set.contains_key(&EnvKey::ReldLogEngine));
        assert!(env.remove.contains(&EnvKey::ReldLogEngine));
        assert_eq!(
            env.set.get(&EnvKey::ReldLlvmLd),
            Some(&OsString::from("off"))
        );
    }
}
