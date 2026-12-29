use crate::arch::ArchKind;
use anyhow::Context;
use anyhow::Result;
use itertools::Itertools;
use reld_layout_schema::NormalizedPath;
use std::io::Write;
use std::process::Command;
use std::process::Stdio;
use tempfile::NamedTempFile;

fn objdump_config(arch: ArchKind) -> (&'static str, [&'static str; 2]) {
    match arch {
        ArchKind::Aarch64 => ("aarch64", ["aarch64-linux-gnu-objdump", "objdump"]),
        ArchKind::RiscV64 => ("riscv:rv64", ["riscv64-linux-gnu-objdump", "objdump"]),
        ArchKind::X86_64 => todo!(), // x86_64 objdump is not used in linker-diff currently
        ArchKind::LoongArch64 => ("Loongarch64", ["loongarch64-linux-gnu-objdump", "objdump"]),
        ArchKind::Ppc64 => (
            "powerpc:common64",
            ["powerpc64le-linux-gnu-objdump", "objdump"],
        ),
    }
}

fn binary_on_path(bin: &str) -> bool {
    let Some(path_var) = std::env::var_os("PATH") else {
        return false;
    };
    let exe_name = format!("{bin}{}", std::env::consts::EXE_SUFFIX);
    NormalizedPath::split_paths(&path_var)
        .into_iter()
        .any(|dir| dir.join(&exe_name).is_file())
}

fn find_objdump(arch: ArchKind) -> Option<&'static str> {
    let (_, candidates) = objdump_config(arch);
    candidates.into_iter().find(|bin| binary_on_path(bin))
}

pub fn decode_insn_with_objdump(insn: &[u8], address: u64, arch: ArchKind) -> Result<String> {
    // TODO: seems objdump cannot read from stdin
    let mut tmpfile = NamedTempFile::new()?;
    tmpfile.write_all(insn)?;
    tmpfile.flush()?;

    let (objdump_arch, _) = objdump_config(arch);
    let objdump = find_objdump(arch).unwrap();

    let command = Command::new(objdump)
        .arg("-b")
        .arg("binary")
        // Every target we support is little-endian. Be explicit, since some machines (e.g. the
        // generic `powerpc:common64`) default to big-endian and would otherwise disassemble the
        // raw bytes as garbage on a big-endian-defaulting host.
        .arg("--endian=little")
        .arg(format!("--adjust-vma=0x{address:x}"))
        .arg("-m")
        .arg(objdump_arch)
        .arg("-D")
        .arg(tmpfile.path())
        .stdout(Stdio::piped())
        .spawn()
        .context("Failed to spawn objdump")?;

    let output = command.wait_with_output().expect("Failed to read stdout");
    let insn_line = String::from_utf8_lossy(&output.stdout)
        .lines()
        .last()
        .context("No objdump output")?
        .to_owned();

    Ok(insn_line
        .split_whitespace()
        .skip(2)
        .join(" ")
        .replacen(' ', "\t", 1))
}

/// Whether the objdump `decode_insn_with_objdump` would run for `arch` is GNU binutils objdump,
/// the only one whose disassembly text these expectations match.
#[cfg(test)]
fn gnu_objdump_available(arch: ArchKind) -> bool {
    let Some(objdump) = find_objdump(arch) else {
        eprintln!("skipping {arch:?} objdump check: no objdump found on PATH");
        return false;
    };
    match Command::new(objdump).arg("--version").output() {
        Ok(output) if String::from_utf8_lossy(&output.stdout).contains("GNU objdump") => true,
        Ok(_) => {
            eprintln!("skipping {arch:?} objdump check: `{objdump}` is not GNU objdump");
            false
        }
        Err(error) => {
            eprintln!("skipping {arch:?} objdump check: `{objdump} --version` failed: {error}");
            false
        }
    }
}

#[cfg(test)]
#[derive(Debug, Clone, PartialEq, Eq)]
enum CrossArchFilter {
    All,
    Selected(Vec<ArchKind>),
}

#[cfg(test)]
impl CrossArchFilter {
    fn parse(raw: &str) -> Self {
        if raw.trim().eq_ignore_ascii_case("all") {
            return Self::All;
        }
        let selected = raw
            .split(',')
            .filter_map(|token| match token.trim() {
                "aarch64" => Some(ArchKind::Aarch64),
                "riscv64" => Some(ArchKind::RiscV64),
                "x86_64" => Some(ArchKind::X86_64),
                "loongarch64" => Some(ArchKind::LoongArch64),
                "ppc64" | "powerpc64le" => Some(ArchKind::Ppc64),
                _ => None,
            })
            .collect();
        Self::Selected(selected)
    }

    fn includes(&self, arch: ArchKind) -> bool {
        match self {
            Self::All => true,
            Self::Selected(arches) => arches.contains(&arch),
        }
    }
}

#[cfg(test)]
fn host_arch() -> Option<ArchKind> {
    if cfg!(target_arch = "aarch64") {
        Some(ArchKind::Aarch64)
    } else if cfg!(target_arch = "riscv64") {
        Some(ArchKind::RiscV64)
    } else if cfg!(target_arch = "x86_64") {
        Some(ArchKind::X86_64)
    } else if cfg!(target_arch = "loongarch64") {
        Some(ArchKind::LoongArch64)
    } else if cfg!(target_arch = "powerpc64") {
        Some(ArchKind::Ppc64)
    } else {
        None
    }
}

#[cfg(test)]
fn arch_test_enabled(arch: ArchKind) -> bool {
    host_arch() == Some(arch)
        || std::env::var("RELD_TEST_CROSS")
            .is_ok_and(|raw| CrossArchFilter::parse(&raw).includes(arch))
}

#[test]
fn test_align_up() {
    // Some distributions don't enable the features in objdump required for disassembly of aarch64,
    // so we only check that we can disassemble if we're running on aarch64 or if test
    // cross-compilation is enabled.
    if arch_test_enabled(ArchKind::Aarch64) && gnu_objdump_available(ArchKind::Aarch64) {
        assert_eq!(
            decode_insn_with_objdump(&[0xe3, 0x93, 0x44, 0xa9], 0x1000, ArchKind::Aarch64).unwrap(),
            "ldp\tx3, x4, [sp, #72]"
        );
    }

    if arch_test_enabled(ArchKind::RiscV64) && gnu_objdump_available(ArchKind::RiscV64) {
        assert_eq!(
            decode_insn_with_objdump(&[0x00, 0x20, 0xb0, 0x23], 0x1000, ArchKind::RiscV64).unwrap(),
            "fld\tfa2,64(a5)"
        );
    }
}
