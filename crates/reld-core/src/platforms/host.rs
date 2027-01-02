//! Facts about the host reld runs on.

use crate::arch::Architecture;

pub use super::platform_imp::host::{DRIVER_INSERTED_NOOP_SHORT_FLAGS, HAS_TEMP_DIR, libc, os};

/// The host operating system.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum HostOs {
    Linux,
    Android,
    MacOs,
    Windows,
    FreeBsd,
    Illumos,
    Wasi,
    OtherUnix,
}

/// The C library environment reld was built against.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum HostLibc {
    Gnu,
    Musl,
    Other,
}

pub(crate) const fn default_target_arch() -> Architecture {
    // We default to targeting the architecture that we're running on. We don't support running on
    // architectures that we can't target.
    #[cfg(target_arch = "x86_64")]
    {
        return Architecture::X86_64;
    }
    #[cfg(target_arch = "aarch64")]
    {
        return Architecture::AArch64;
    }
    #[cfg(target_arch = "riscv64")]
    {
        return Architecture::RiscV64;
    }
    #[cfg(target_arch = "loongarch64")]
    {
        return Architecture::LoongArch64;
    }
    #[cfg(all(target_arch = "powerpc64", target_endian = "little"))]
    {
        return Architecture::Ppc64;
    }

    #[allow(unreachable_code)]
    Architecture::Unsupported
}
