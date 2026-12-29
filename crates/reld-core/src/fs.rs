//! Filesystem abstraction used by the linker.
//!
//! The main output is exposed as a sized random-access byte buffer because linker writers fill
//! disjoint regions in parallel. Auxiliary outputs are written as complete byte slices.

use crate::error::Context as _;
use crate::error::Result;
use crate::platforms::fs::FilesystemKind;
use memmap2::Mmap;
use memmap2::MmapOptions;
use reld_layout_schema::NormalizedPath;
use std::fs::File;
use std::io::ErrorKind;
use std::io::Write as _;
use std::ops::Deref;
use std::path::Path;
use std::sync::Arc;

pub(crate) use crate::platforms::path::path_from_bytes;

const LARGE_EXT4_BUFFERED_OUTPUT_MIN: u64 = 256 * 1024 * 1024;
const LARGE_EXT4_BUFFERED_OUTPUT_MAX: u64 = 512 * 1024 * 1024;
const PARALLEL_OUTPUT_WRITE_MIN: usize = 64 * 1024 * 1024;
const PARALLEL_OUTPUT_WRITE_CHUNK_SIZE: usize = 4 * 1024 * 1024;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FileReplacementMode {
    /// The existing output file, if any, will be unlinked (deleted) and a new file with the same
    /// name put in its place. Any hard links to the file will not be affected.
    UnlinkAndReplace,

    /// The existing output file, if any, will be edited in-place. Any hard links to the file will
    /// update accordingly. If the file is locked due to currently being executed, then our write
    /// will fail.
    UpdateInPlace,

    /// As for `UpdateInPlace`, but if we get an error opening the file for write, fallback to
    /// unlinking and replacing.
    UpdateInPlaceWithFallback,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FileWriteMode {
    Mmap,
    BufferThenWrite,
}

#[derive(Debug, Clone, Copy)]
pub struct OutputOptions {
    pub size: u64,
    pub file_replacement_mode: FileReplacementMode,
    pub write_mode: Option<FileWriteMode>,
    pub fallocate_output_file: Option<bool>,
    pub madvise_huge_pages: Option<bool>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FileType {
    File,
    Directory,
    Other,
}

/// An opened linker input. Implementations own the storage returned by [`InputFile::bytes`].
pub trait InputFileData: Send + Sync + std::fmt::Debug {
    fn bytes(&self) -> &[u8];

    /// Returns whether the input still has the same identity as when it was opened.
    fn verify_unchanged(&self) -> std::io::Result<bool> {
        Ok(true)
    }
}

/// A sized, random-access linker output.
pub trait OutputFileData: Send {
    /// Returns the complete output buffer for reading.
    fn bytes(&self) -> &[u8];

    /// Returns the output buffer for random-access writing.
    fn bytes_mut(&mut self) -> &mut [u8];

    /// Persist the bytes and apply final file attributes.
    fn finish(self) -> Result;

    /// Invalidate any OS caches that may have observed partially written output.
    fn invalidate(&mut self, _len: usize) {}
}

/// Filesystem services needed by the core linker.
///
/// # Examples
///
/// ```
/// use reld_core::{FileSystem, FileType, InputFileData, Linker, OutputFileData, OutputOptions};
/// use object::write::{Object, StandardSection, Symbol, SymbolSection};
/// use object::{Architecture, BinaryFormat, Endianness, SymbolFlags, SymbolKind, SymbolScope};
/// use reld_core::NormalizedPath;
/// use std::collections::HashMap;
/// use std::fs::File;
/// use std::mem;
/// use std::path::Path;
/// use std::sync::{Arc, Mutex};
///
/// // A small in-memory filesystem backed by a dictionary of path -> contents.
/// #[derive(Clone, Default)]
/// pub(crate) struct InMemoryFileSystem {
///     pub(crate) files: Arc<Mutex<HashMap<NormalizedPath, Vec<u8>>>>,
/// }
///
/// #[derive(Debug)]
/// struct Input(Vec<u8>);
///
/// impl InputFileData for Input {
///     fn bytes(&self) -> &[u8] {
///         &self.0
///     }
/// }
///
/// struct Output {
///     path: NormalizedPath,
///     bytes: Vec<u8>,
///     files: Arc<Mutex<HashMap<NormalizedPath, Vec<u8>>>>,
/// }
///
/// impl OutputFileData for Output {
///     fn bytes(&self) -> &[u8] {
///         &self.bytes
///     }
///
///     fn bytes_mut(&mut self) -> &mut [u8] {
///         &mut self.bytes
///     }
///
///     fn finish(mut self) -> reld_core::error::Result {
///         let data = mem::take(&mut self.bytes);
///         self.files.lock().unwrap().insert(self.path.clone(), data);
///         Ok(())
///     }
/// }
///
/// impl FileSystem for InMemoryFileSystem {
///     type Input = Input;
///     type Output = Output;
///
///     fn open_input(
///         &self,
///         path: &Path,
///         _prepopulate_maps: bool,
///     ) -> reld_core::error::Result<(Self::Input, Option<Arc<File>>)> {
///         let bytes = self
///             .files
///             .lock()
///             .unwrap()
///             .get(&NormalizedPath::new(path))
///             .cloned()
///             .ok_or_else(|| reld_core::error!("No such in-memory file: {}", path.display()))?;
///         Ok((Input(bytes), None))
///     }
///
///     fn file_type(&self, path: &Path) -> std::io::Result<FileType> {
///         if self.files.lock().unwrap().contains_key(&NormalizedPath::new(path)) {
///             Ok(FileType::File)
///         } else {
///             Err(std::io::Error::new(
///                 std::io::ErrorKind::NotFound,
///                 "no such in-memory file",
///             ))
///         }
///     }
///
///     fn canonicalize(&self, path: &Path) -> std::io::Result<NormalizedPath> {
///         Ok(NormalizedPath::new(path))
///     }
///
///     fn rename_file(&self, path: &Path, new_path: &Path) -> std::io::Result<()> {
///         let mut guard = self.files.lock().unwrap();
///         let Some(data) = guard.remove(&NormalizedPath::new(path)) else {
///             return Err(std::io::Error::new(
///                 std::io::ErrorKind::NotFound,
///                 "no such in-memory file",
///             ));
///         };
///         guard.insert(NormalizedPath::new(new_path), data);
///
///         Ok(())
///     }
///
///     fn remove_file(&self, path: &Path) -> std::io::Result<()> {
///         self.files
///             .lock()
///             .unwrap()
///             .remove(&NormalizedPath::new(path))
///             .map(|_| ())
///             .ok_or_else(|| {
///                 std::io::Error::new(std::io::ErrorKind::NotFound, "no such in-memory file")
///             })
///     }
///
///     fn create_output(
///         &self,
///         path: Arc<Path>,
///         options: OutputOptions,
///     ) -> reld_core::error::Result<Self::Output> {
///         let size = usize::try_from(options.size)
///             .map_err(|_| reld_core::error!("output is too large for this platform"))?;
///         Ok(Output {
///             path: NormalizedPath::new(path),
///             bytes: vec![0; size],
///             files: Arc::clone(&self.files),
///         })
///     }
///
///     fn write_auxiliary(&self, path: &Path, bytes: &[u8]) -> reld_core::error::Result {
///         self.files
///             .lock()
///             .unwrap()
///             .insert(NormalizedPath::new(path), bytes.to_vec());
///         Ok(())
///     }
/// }
///
/// fn create_main_object() -> object::write::Result<Vec<u8>> {
///     let mut object = Object::new(BinaryFormat::Elf, Architecture::X86_64, Endianness::Little);
///     let data = object.section_id(StandardSection::Data);
///     let symbol = object.add_symbol(Symbol {
///         name: b"foo".to_vec(),
///         value: 0,
///         size: 0,
///         kind: SymbolKind::Data,
///         scope: SymbolScope::Dynamic,
///         weak: false,
///         section: SymbolSection::Undefined,
///         flags: SymbolFlags::None,
///     });
///     object.add_symbol_data(symbol, data, &42_u32.to_le_bytes(), 4);
///     object.write()
/// }
///
/// fn run() -> reld_core::error::Result {
///     let fs = InMemoryFileSystem::default();
///
///     fs.files
///         .lock()
///         .unwrap()
///         .insert(NormalizedPath::new("main.o"), create_main_object()?);
///
///     let arguments = [
///         "reld",
///         "-m",
///         "elf_x86_64",
///         "-shared",
///         "main.o",
///         "-o",
///         "libx.so",
///     ];
///     let get_arguments = || arguments.into_iter();
///     let mut args = reld_core::Args::new(get_arguments)?;
///     args.parse(get_arguments)?;
///
///     let linker = Linker::with_file_system(fs.clone());
///     linker.run(&args)?;
///
///     let output = fs
///         .files
///         .lock()
///         .unwrap()
///         .get(Path::new("libx.so"))
///         .cloned()
///         .ok_or_else(|| reld_core::error!("linker did not create libx.so"))?;
///     // std::fs::write("libx.so", &output)?;
///     Ok(())
/// }
/// ```
pub trait FileSystem: Send + Sync + 'static {
    type Input: InputFileData;
    type Output: OutputFileData;

    /// Opens an input and optionally requests that its pages be populated in advance.
    fn open_input(
        &self,
        path: &Path,
        prepopulate_maps: bool,
    ) -> Result<(Self::Input, Option<Arc<File>>)>;

    /// Returns the type of the file at `path`.
    fn file_type(&self, path: &Path) -> std::io::Result<FileType>;

    /// Resolves symbolic links and returns the canonical absolute path.
    fn canonicalize(&self, path: &Path) -> std::io::Result<NormalizedPath>;

    /// Removes a file.
    fn remove_file(&self, path: &Path) -> std::io::Result<()>;

    /// Rename an existing file to a new path.
    fn rename_file(&self, path: &Path, new_path: &Path) -> std::io::Result<()>;

    /// Creates the sized random-access output.
    fn create_output(&self, path: Arc<Path>, options: OutputOptions) -> Result<Self::Output>;

    /// Writes a complete auxiliary output.
    fn write_auxiliary(&self, path: &Path, bytes: &[u8]) -> Result;
}

/// The normal host operating-system filesystem.
#[derive(Debug, Default, Clone, Copy)]
pub struct OsFileSystem;

impl OsFileSystem {
    #[must_use]
    pub const fn new() -> Self {
        Self
    }
}

#[derive(Debug)]
struct OsInputBytes(Mmap);

#[derive(Debug)]
pub struct OsInputFile {
    bytes: OsInputBytes,
    path: NormalizedPath,
    /// The modification timestamp of the input file just before we opened it. We expect our input
    /// files not to change while we're running.
    modification_time: std::time::SystemTime,
}

impl Deref for OsInputBytes {
    type Target = [u8];

    fn deref(&self) -> &Self::Target {
        &self.0
    }
}

impl InputFileData for OsInputFile {
    fn bytes(&self) -> &[u8] {
        &self.bytes
    }

    fn verify_unchanged(&self) -> std::io::Result<bool> {
        Ok(std::fs::metadata(&self.path)?.modified()? == self.modification_time)
    }
}

enum OsOutputBuffer {
    Mmap(memmap2::MmapMut),
    InMemory(Vec<u8>),
}

pub struct OsOutputFile {
    file: File,
    buffer: OsOutputBuffer,
    path: Arc<Path>,
    parallel_buffer_write: bool,
}

impl OutputFileData for OsOutputFile {
    fn bytes(&self) -> &[u8] {
        match &self.buffer {
            OsOutputBuffer::Mmap(mmap) => mmap,
            OsOutputBuffer::InMemory(bytes) => bytes,
        }
    }

    fn bytes_mut(&mut self) -> &mut [u8] {
        match &mut self.buffer {
            OsOutputBuffer::Mmap(mmap) => mmap,
            OsOutputBuffer::InMemory(bytes) => bytes,
        }
    }

    fn finish(self) -> Result {
        if let OsOutputBuffer::InMemory(bytes) = &self.buffer {
            write_output_buffer(&self.file, bytes, self.parallel_buffer_write)
                .with_context(|| format!("Failed to write to {}", self.path.display()))?;
        }

        // Making the file executable is best-effort only. For example if we're writing to a pipe or
        // something, it isn't going to work and that's OK.
        let _ = make_executable(&self.file);

        Ok(())
    }

    fn invalidate(&mut self, len: usize) {
        if let OsOutputBuffer::Mmap(output) = &mut self.buffer {
            crate::platforms::fs::invalidate_mapped_output(output, len);
        }
    }
}

fn write_output_buffer(file: &File, bytes: &[u8], parallel: bool) -> std::io::Result<()> {
    if parallel && bytes.len() >= PARALLEL_OUTPUT_WRITE_MIN && file.metadata()?.is_file() {
        return write_output_buffer_parallel(file, bytes, PARALLEL_OUTPUT_WRITE_CHUNK_SIZE);
    }

    let mut file = file;
    file.write_all(bytes)
}

fn write_output_buffer_parallel(
    file: &File,
    bytes: &[u8],
    chunk_size: usize,
) -> std::io::Result<()> {
    use rayon::iter::IndexedParallelIterator as _;
    use rayon::iter::ParallelIterator as _;
    use rayon::slice::ParallelSlice as _;

    debug_assert!(chunk_size > 0);
    bytes
        .par_chunks(chunk_size)
        .enumerate()
        .try_for_each(|(chunk_index, chunk)| {
            crate::platforms::fs::write_all_at(file, chunk, (chunk_index * chunk_size) as u64)
        })
}

impl FileSystem for OsFileSystem {
    type Input = OsInputFile;
    type Output = OsOutputFile;

    fn open_input(
        &self,
        path: &Path,
        #[allow(unused_variables)] prepopulate_maps: bool,
    ) -> Result<(Self::Input, Option<Arc<File>>)> {
        let file = File::open(path)
            .with_context(|| format!("Failed to open input file `{}`", path.display()))?;

        let modification_time = file
            .metadata()
            .and_then(|meta| meta.modified())
            .with_context(|| {
                format!("Failed to read file modification time `{}`", path.display())
            })?;

        let bytes = {
            // Safety: Unfortunately, this is a bit of a compromise. Basically this is only safe if
            // our users manage to avoid editing the input files while we've got them
            // mapped. It'd be great if there were a way to protect against unsoundness
            // when the input files were modified externally, but there isn't - at least
            // on Linux. Not only could the bytes change without notice, but the mapped
            // file could be truncated causing any access to result in a SIGBUS.
            //
            // For our use case, mmap just has too many advantages. There are likely large parts of
            // our input files that we don't need to read, so reading all our input
            // files up front isn't really an option. Reading just the parts we need
            // might be an option, but would add substantial complexity. Also, using
            // mmap means that if the system needs to reclaim memory, it can just
            // release some of our pages.

            let mut mmap_options = memmap2::MmapOptions::new();

            // Prepopulating maps generally slows things down, so is off by default, however it's
            // useful when profiling, since it means that you don't see false positive
            // slowness in the parts of the code that first read a bit of memory.
            if prepopulate_maps {
                mmap_options.populate();
            }

            let bytes = unsafe { mmap_options.map(&file) }
                .with_context(|| format!("Failed to mmap input file `{}`", path.display()))?;

            OsInputBytes(bytes)
        };

        Ok((
            OsInputFile {
                bytes,
                path: NormalizedPath::new(path),
                modification_time,
            },
            Some(Arc::new(file)),
        ))
    }

    fn file_type(&self, path: &Path) -> std::io::Result<FileType> {
        let ty = std::fs::metadata(path)?.file_type();
        Ok(if ty.is_file() {
            FileType::File
        } else if ty.is_dir() {
            FileType::Directory
        } else {
            FileType::Other
        })
    }

    fn canonicalize(&self, path: &Path) -> std::io::Result<NormalizedPath> {
        NormalizedPath::canonicalize(path)
    }

    fn remove_file(&self, path: &Path) -> std::io::Result<()> {
        std::fs::remove_file(path)
    }

    fn rename_file(&self, path: &Path, new_path: &Path) -> std::io::Result<()> {
        std::fs::rename(path, new_path)
    }

    fn create_output(&self, path: Arc<Path>, options: OutputOptions) -> Result<Self::Output> {
        let mut open_options = std::fs::OpenOptions::new();

        match options.file_replacement_mode {
            FileReplacementMode::UnlinkAndReplace => {
                open_options.truncate(true);
            }
            FileReplacementMode::UpdateInPlace | FileReplacementMode::UpdateInPlaceWithFallback => {
                open_options.truncate(false);
            }
        }

        let file = match open_options.read(true).write(true).create(true).open(&path) {
            Ok(file) => file,
            Err(error) => {
                // Retry open operation with UnlinkAndReplace if it's an ETXTBSY error and
                // falllback is permitted.
                if error.kind() == ErrorKind::ExecutableFileBusy
                    && matches!(
                        options.file_replacement_mode,
                        FileReplacementMode::UpdateInPlaceWithFallback
                    )
                {
                    // If the file is being executed, we can't modify it, but we can delete it.
                    std::fs::remove_file(&path)?;
                    open_options.create(true).open(&path)?
                } else {
                    return Err(error)
                        .with_context(|| format!("Failed to open `{}`", path.display()));
                }
            }
        };

        let file_write_mode = options
            .write_mode
            .unwrap_or_else(|| default_file_write_mode_for_file(&file));
        let (default_fallocate, default_madvise_huge_pages) =
            default_mmap_setup_for_file(&file, file_write_mode, options.file_replacement_mode);
        let (fallocate_output_file, madvise_huge_pages) = resolve_mmap_setup(
            (default_fallocate, default_madvise_huge_pages),
            options.fallocate_output_file,
            options.madvise_huge_pages,
        );
        let huge_pages_required = options.madvise_huge_pages == Some(true);

        if huge_pages_required && file_write_mode == FileWriteMode::BufferThenWrite {
            return Err(crate::error!(
                "--madvise-huge-pages requires mmapped output file"
            ));
        }

        let set_len_result = file.set_len(options.size);

        if fallocate_output_file
            && let Err(error) = preallocate_output_file(&file, options.size)
            && options.fallocate_output_file.is_some()
        {
            return Err(error).with_context(|| format!("Failed to fallocate `{}`", path.display()));
        }
        let parallel_buffer_write = should_parallel_buffer_write(&file, options.size);

        let buffer = match file_write_mode {
            FileWriteMode::Mmap => {
                // For some types of output file (e.g. character devices) we can't mmap, so we try
                // to mmap the file and if it fails, fall back to non-mmapped output.
                match set_len_result {
                    Ok(()) => match unsafe { MmapOptions::new().map_mut(&file) } {
                        Ok(mmap) => {
                            if let Err(error) =
                                advise_huge_pages_if_requested(&mmap, madvise_huge_pages)
                                && huge_pages_required
                            {
                                return Err(error).with_context(|| {
                                    format!("madvise huge pages failed for `{}`", path.display())
                                });
                            }
                            OsOutputBuffer::Mmap(mmap)
                        }
                        Err(error) if huge_pages_required => {
                            return Err(error).with_context(|| {
                                format!(
                                    "--madvise-huge-pages requires mmap, but mmap of `{}` failed",
                                    path.display()
                                )
                            });
                        }
                        Err(_) => OsOutputBuffer::InMemory(vec![0; options.size as usize]),
                    },
                    Err(error) if huge_pages_required => {
                        return Err(error).with_context(|| {
                            format!("Failed to set size `{}` for mmap", path.display())
                        });
                    }
                    Err(_) => OsOutputBuffer::InMemory(vec![0; options.size as usize]),
                }
            }
            FileWriteMode::BufferThenWrite => {
                // Try to set the length of the file. We ignore failures here because it's expected
                // to fail for some types of files, e.g. /dev/null. If there's actually a problem
                // writing to the file, we'll discover that when we go to write the content later
                // on.
                let _ = set_len_result;
                OsOutputBuffer::InMemory(vec![0; options.size as usize])
            }
        };
        Ok(OsOutputFile {
            file,
            buffer,
            path,
            parallel_buffer_write,
        })
    }

    fn write_auxiliary(&self, path: &Path, bytes: &[u8]) -> Result {
        let file = File::create(path)?;
        (&file).write_all(bytes)?;
        Ok(())
    }
}

fn preallocate_output_file(file: &File, size: u64) -> Result {
    crate::platforms::fs::preallocate(file, size)?;
    Ok(())
}

fn advise_huge_pages_if_requested(mmap: &memmap2::MmapMut, requested: bool) -> Result {
    if requested {
        crate::platforms::fs::advise_huge_pages(mmap)?;
    }
    Ok(())
}

fn default_mmap_setup_for_file(
    file: &File,
    write_mode: FileWriteMode,
    file_replacement_mode: FileReplacementMode,
) -> (bool, bool) {
    if write_mode != FileWriteMode::Mmap {
        return (false, false);
    }
    default_mmap_setup_for_filesystem_type(
        crate::platforms::fs::filesystem_kind(file),
        file_replacement_mode,
    )
}

fn resolve_mmap_setup(
    defaults: (bool, bool),
    fallocate_output_file: Option<bool>,
    madvise_huge_pages: Option<bool>,
) -> (bool, bool) {
    (
        fallocate_output_file.unwrap_or(defaults.0),
        madvise_huge_pages.unwrap_or(defaults.1),
    )
}

fn default_mmap_setup_for_filesystem_type(
    filesystem_kind: Option<FilesystemKind>,
    file_replacement_mode: FileReplacementMode,
) -> (bool, bool) {
    if file_replacement_mode != FileReplacementMode::UnlinkAndReplace {
        return (false, false);
    }

    let is_ext4_or_xfs = matches!(
        filesystem_kind,
        Some(FilesystemKind::Ext4 | FilesystemKind::Xfs)
    );
    (is_ext4_or_xfs, false)
}

fn should_parallel_buffer_write(file: &File, output_size: u64) -> bool {
    should_parallel_buffer_write_for_filesystem_type(
        crate::platforms::fs::filesystem_kind(file),
        output_size,
    )
}

fn should_parallel_buffer_write_for_filesystem_type(
    filesystem_kind: Option<FilesystemKind>,
    output_size: u64,
) -> bool {
    filesystem_kind == Some(FilesystemKind::Ext4)
        && (LARGE_EXT4_BUFFERED_OUTPUT_MIN..=LARGE_EXT4_BUFFERED_OUTPUT_MAX).contains(&output_size)
}

fn default_file_write_mode_for_file(file: &std::fs::File) -> FileWriteMode {
    default_file_write_mode_for_filesystem_type(crate::platforms::fs::filesystem_kind(file))
}

fn default_file_write_mode_for_filesystem_type(
    filesystem_kind: Option<FilesystemKind>,
) -> FileWriteMode {
    // Preserve the existing Btrfs/vfat policy at every size.
    if let Some(FilesystemKind::Btrfs | FilesystemKind::Vfat) = filesystem_kind {
        return FileWriteMode::BufferThenWrite;
    }

    // Large ext4 outputs also use mmap: buffering adds an allocation and a second full-output
    // copy during finish, which regressed the paired final-link gate (the #78 policy).
    FileWriteMode::Mmap
}

/// Make the the supplied file executable by adding execute permissions for all users that have read
/// permissions. On non-Unix platforms, this is a no-op.
pub fn make_executable(file: &File) -> Result {
    crate::platforms::fs::make_executable(file)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parallel_output_write_preserves_chunk_boundaries_and_tail() {
        use std::io::Read as _;

        if !crate::platforms::host::HAS_TEMP_DIR {
            eprintln!("skipping: host has no temp dir");
            return;
        }

        let directory = tempfile::tempdir().unwrap();
        let path = NormalizedPath::new(directory.path()).join("parallel-output");
        let mut file = File::create(&path).unwrap();
        let expected = (0_u8..=255).cycle().take(4096 + 17).collect::<Vec<_>>();
        file.set_len(expected.len() as u64).unwrap();

        write_output_buffer_parallel(&file, &expected, 1024).unwrap();

        let mut actual = Vec::new();
        file = File::open(path).unwrap();
        file.read_to_end(&mut actual).unwrap();
        assert_eq!(actual, expected);
    }

    #[test]
    fn large_ext4_outputs_avoid_the_buffered_flush_regression() {
        for (kind, expected) in [
            (Some(FilesystemKind::Ext4), FileWriteMode::Mmap),
            (Some(FilesystemKind::Xfs), FileWriteMode::Mmap),
            (Some(FilesystemKind::Other), FileWriteMode::Mmap),
            (None, FileWriteMode::Mmap),
            (Some(FilesystemKind::Btrfs), FileWriteMode::BufferThenWrite),
            (Some(FilesystemKind::Vfat), FileWriteMode::BufferThenWrite),
        ] {
            assert_eq!(
                default_file_write_mode_for_filesystem_type(kind),
                expected,
                "default output mode for {kind:?}",
            );
        }
        // Explicit buffered output still uses the existing bounded parallel flush policy.
        assert!(should_parallel_buffer_write_for_filesystem_type(
            Some(FilesystemKind::Ext4),
            LARGE_EXT4_BUFFERED_OUTPUT_MIN,
        ));
        assert!(should_parallel_buffer_write_for_filesystem_type(
            Some(FilesystemKind::Ext4),
            LARGE_EXT4_BUFFERED_OUTPUT_MAX,
        ));
        assert!(!should_parallel_buffer_write_for_filesystem_type(
            Some(FilesystemKind::Ext4),
            LARGE_EXT4_BUFFERED_OUTPUT_MAX + 1,
        ));
        for kind in [
            Some(FilesystemKind::Btrfs),
            Some(FilesystemKind::Vfat),
            Some(FilesystemKind::Xfs),
            Some(FilesystemKind::Other),
            None,
        ] {
            assert!(!should_parallel_buffer_write_for_filesystem_type(
                kind,
                LARGE_EXT4_BUFFERED_OUTPUT_MIN,
            ));
        }
    }

    #[test]
    fn fresh_ext4_mmap_outputs_default_to_preallocation_but_not_huge_pages() {
        assert_eq!(
            default_mmap_setup_for_filesystem_type(
                Some(FilesystemKind::Ext4),
                FileReplacementMode::UnlinkAndReplace,
            ),
            (true, false)
        );
        assert_eq!(
            default_mmap_setup_for_filesystem_type(
                Some(FilesystemKind::Xfs),
                FileReplacementMode::UnlinkAndReplace,
            ),
            (true, false)
        );
        assert_eq!(
            default_mmap_setup_for_filesystem_type(
                Some(FilesystemKind::Ext4),
                FileReplacementMode::UpdateInPlaceWithFallback,
            ),
            (false, false)
        );

        assert_eq!(resolve_mmap_setup((true, false), None, None), (true, false));
        assert_eq!(
            resolve_mmap_setup((true, false), Some(false), Some(true)),
            (false, true)
        );
        assert_eq!(
            default_mmap_setup_for_filesystem_type(
                Some(FilesystemKind::Btrfs),
                FileReplacementMode::UnlinkAndReplace,
            ),
            (false, false)
        );
        for kind in [
            Some(FilesystemKind::Vfat),
            Some(FilesystemKind::Other),
            None,
        ] {
            assert_eq!(
                default_mmap_setup_for_filesystem_type(kind, FileReplacementMode::UnlinkAndReplace),
                (false, false)
            );
        }
    }

    #[test]
    fn explicitly_requested_huge_pages_reject_buffered_output() {
        if !crate::platforms::host::HAS_TEMP_DIR {
            eprintln!("skipping: host has no temp dir");
            return;
        }

        let directory = tempfile::tempdir().unwrap();
        let path = NormalizedPath::new(directory.path())
            .join("output")
            .as_arc_path()
            .clone();
        let Err(error) = OsFileSystem.create_output(
            path,
            OutputOptions {
                size: 1,
                file_replacement_mode: FileReplacementMode::UnlinkAndReplace,
                write_mode: Some(FileWriteMode::BufferThenWrite),
                fallocate_output_file: None,
                madvise_huge_pages: Some(true),
            },
        ) else {
            panic!("explicit huge pages with buffered output must fail");
        };

        assert_eq!(
            error.to_string(),
            "--madvise-huge-pages requires mmapped output file"
        );
    }
}
