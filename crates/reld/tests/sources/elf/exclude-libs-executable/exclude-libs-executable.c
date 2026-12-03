// An executable linking both a static archive and a shared library that define a common
// symbol name (`dead_sibling`) must not promote the excluded archive symbol to `.dynsym`
// when `--exclude-libs` covers that archive (refs #255). Under `--gc-sections`, the dead
// archive sibling must be discarded rather than pulling in `missing_private_seam`.

//#Config:exclude-all
//#SkipArch: ppc64le
//#Object:runtime.c
//#Mode:dynamic
//#CompArgs:-ffunction-sections -fdata-sections
//#LinkArgs:--gc-sections --exclude-libs ALL
//#Archive:exclude-libs-executable-archive.c
//#Shared:exclude-libs-executable-dso.c
//#ReferenceLinkers:lld
//#NoDynSym:dead_sibling
//#NoSym:dead_sibling
//#DiffIgnore:.dynamic.DT_NEEDED #13
//#DiffIgnore:.dynamic.DT_FLAGS_1.NOW #13
//#DiffIgnore:.dynamic.DT_RELA* #13
//#DiffIgnore:section.got.plt.entsize #13

//#Config:exclude-selective:exclude-all
//#LinkArgs:--gc-sections --exclude-libs exclude-libs-executable-archive.a

//#Config:export-dynamic:exclude-all
//#LinkArgs:--gc-sections --export-dynamic --exclude-libs ALL

#include "../common/runtime.h"

int live_entry(void);
int dso_only(void);

void _start(void) {
  runtime_init();

  if (live_entry() + dso_only() != 42) {
    exit_syscall(1);
  }

  exit_syscall(42);
}
