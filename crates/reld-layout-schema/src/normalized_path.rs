#![allow(
    clippy::disallowed_types,
    clippy::disallowed_methods,
    reason = "NormalizedPath boundary"
)]

use serde::Deserialize;
use serde::Deserializer;
use serde::Serialize;
use serde::Serializer;
use std::borrow::Cow;
use std::cmp::Ordering;
use std::convert::Infallible;
use std::ffi::OsStr;
use std::ffi::OsString;
use std::hash::Hash;
use std::hash::Hasher;
use std::io;
use std::ops::Deref;
use std::path::Component;
use std::path::Path;
use std::path::PathBuf;
use std::path::StripPrefixError;
use std::str::FromStr;
use std::sync::Arc;

/// A normalized, platform-aware owned path representation backed by `Arc<Path>`
/// plus a cached comparison key and 64-bit key hash.
///
/// Intentionally does NOT implement `Borrow<Path>` because equality and hashing
/// operate on the normalized comparison key rather than raw `Path` bytes.
#[derive(Debug, Clone)]
pub struct NormalizedPath {
    path: Arc<Path>,
    key: Arc<str>,
    key_hash: u64,
}

impl Default for NormalizedPath {
    fn default() -> Self {
        Self::empty()
    }
}

impl PartialEq for NormalizedPath {
    fn eq(&self, other: &Self) -> bool {
        self.key_hash == other.key_hash && self.key == other.key
    }
}

impl Eq for NormalizedPath {}

impl PartialEq<Path> for NormalizedPath {
    fn eq(&self, other: &Path) -> bool {
        self == &Self::new(other)
    }
}

impl PartialEq<&Path> for NormalizedPath {
    fn eq(&self, other: &&Path) -> bool {
        self == *other
    }
}

impl PartialEq<NormalizedPath> for Path {
    fn eq(&self, other: &NormalizedPath) -> bool {
        other == self
    }
}

impl PartialEq<&NormalizedPath> for Path {
    fn eq(&self, other: &&NormalizedPath) -> bool {
        *other == self
    }
}

impl Hash for NormalizedPath {
    fn hash<H: Hasher>(&self, state: &mut H) {
        state.write_u64(self.key_hash);
    }
}

impl PartialOrd for NormalizedPath {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl Ord for NormalizedPath {
    fn cmp(&self, other: &Self) -> Ordering {
        self.key.cmp(&other.key)
    }
}

impl NormalizedPath {
    #[must_use]
    pub fn new(path: impl AsRef<Path>) -> Self {
        let normalized = normalize_lexical(path.as_ref());
        let key_str = normalize_for_key(&normalized);
        let key_hash = fnv1a_64(key_str.as_bytes());
        Self {
            path: Arc::from(normalized),
            key: Arc::from(key_str),
            key_hash,
        }
    }

    #[must_use]
    pub fn empty() -> Self {
        Self::new("")
    }

    #[must_use]
    pub fn as_path(&self) -> &Path {
        &self.path
    }

    #[must_use]
    pub fn as_arc_path(&self) -> Arc<Path> {
        Arc::clone(&self.path)
    }

    #[must_use]
    pub fn into_boxed_path(self) -> Box<Path> {
        Box::from(self.path.as_ref())
    }

    #[must_use]
    pub fn into_os_string(self) -> OsString {
        self.path.as_os_str().to_os_string()
    }

    #[must_use]
    pub fn key(&self) -> &str {
        &self.key
    }

    #[must_use]
    pub fn key_hash(&self) -> u64 {
        self.key_hash
    }

    #[must_use]
    pub fn join(&self, path: impl AsRef<Path>) -> Self {
        Self::new(self.path.join(path))
    }

    #[must_use]
    pub fn push_suffix(&self, suffix: impl AsRef<OsStr>) -> Self {
        let mut s = self.path.as_os_str().to_os_string();
        s.push(suffix);
        Self::new(s)
    }

    #[must_use]
    pub fn with_extension(&self, extension: impl AsRef<OsStr>) -> Self {
        Self::new(self.path.with_extension(extension))
    }

    #[must_use]
    pub fn with_file_name(&self, file_name: impl AsRef<OsStr>) -> Self {
        Self::new(self.path.with_file_name(file_name))
    }

    #[must_use]
    pub fn parent_normalized(&self) -> Option<Self> {
        self.path.parent().map(Self::new)
    }

    #[must_use]
    pub fn starts_with(&self, base: impl AsRef<Path>) -> bool {
        let base = Self::new(base);
        Path::new(self.key.as_ref()).starts_with(Path::new(base.key.as_ref()))
    }

    pub fn strip_prefix(&self, base: impl AsRef<Path>) -> Result<&Path, StripPrefixError> {
        let base = Self::new(base);
        Path::new(self.key.as_ref()).strip_prefix(Path::new(base.key.as_ref()))
    }

    pub fn current_dir() -> io::Result<Self> {
        std::env::current_dir().map(Self::new)
    }

    pub fn current_exe() -> io::Result<Self> {
        std::env::current_exe().map(Self::new)
    }

    #[must_use]
    pub fn temp_dir() -> Self {
        Self::new(std::env::temp_dir())
    }

    pub fn canonicalize(path: impl AsRef<Path>) -> io::Result<Self> {
        std::fs::canonicalize(path).map(Self::new)
    }

    pub fn canonicalized(&self) -> io::Result<Self> {
        Self::canonicalize(&self.path)
    }

    pub fn read_link(path: impl AsRef<Path>) -> io::Result<Self> {
        std::fs::read_link(path).map(Self::new)
    }

    pub fn absolute(path: impl AsRef<Path>) -> io::Result<Self> {
        std::path::absolute(path).map(Self::new)
    }

    #[must_use]
    pub fn from_dir_entry(entry: &std::fs::DirEntry) -> Self {
        Self::new(entry.path())
    }

    #[must_use]
    pub fn split_paths<T: AsRef<OsStr> + ?Sized>(unparsed: &T) -> Vec<Self> {
        std::env::split_paths(unparsed).map(Self::new).collect()
    }

    #[must_use]
    pub fn from_components<'a>(iter: impl IntoIterator<Item = Component<'a>>) -> Self {
        let mut buf = PathBuf::new();
        for comp in iter {
            buf.push(comp.as_os_str());
        }
        Self::new(buf)
    }

    #[must_use]
    pub fn from_os_parts<'a>(iter: impl IntoIterator<Item = &'a OsStr>) -> Self {
        let mut buf = PathBuf::new();
        for part in iter {
            buf.push(part);
        }
        Self::new(buf)
    }
}

impl Deref for NormalizedPath {
    type Target = Path;

    fn deref(&self) -> &Self::Target {
        self.as_path()
    }
}

impl AsRef<Path> for NormalizedPath {
    fn as_ref(&self) -> &Path {
        self.as_path()
    }
}

impl AsRef<OsStr> for NormalizedPath {
    fn as_ref(&self) -> &OsStr {
        self.as_path().as_os_str()
    }
}

impl FromStr for NormalizedPath {
    type Err = Infallible;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        Ok(Self::new(s))
    }
}

impl From<&Path> for NormalizedPath {
    fn from(path: &Path) -> Self {
        Self::new(path)
    }
}

impl From<PathBuf> for NormalizedPath {
    fn from(path: PathBuf) -> Self {
        Self::new(path)
    }
}

impl From<&PathBuf> for NormalizedPath {
    fn from(path: &PathBuf) -> Self {
        Self::new(path)
    }
}

impl From<String> for NormalizedPath {
    fn from(path: String) -> Self {
        Self::new(path)
    }
}

impl From<&str> for NormalizedPath {
    fn from(path: &str) -> Self {
        Self::new(path)
    }
}

impl From<&String> for NormalizedPath {
    fn from(path: &String) -> Self {
        Self::new(path)
    }
}

impl From<OsString> for NormalizedPath {
    fn from(path: OsString) -> Self {
        Self::new(path)
    }
}

impl From<&OsString> for NormalizedPath {
    fn from(path: &OsString) -> Self {
        Self::new(path)
    }
}

impl From<&OsStr> for NormalizedPath {
    fn from(path: &OsStr) -> Self {
        Self::new(path)
    }
}

impl From<Cow<'_, Path>> for NormalizedPath {
    fn from(path: Cow<'_, Path>) -> Self {
        Self::new(path.as_ref())
    }
}

impl From<Box<Path>> for NormalizedPath {
    fn from(path: Box<Path>) -> Self {
        Self::new(path.as_ref())
    }
}

impl From<&Box<Path>> for NormalizedPath {
    fn from(path: &Box<Path>) -> Self {
        Self::new(path.as_ref())
    }
}

impl From<Arc<Path>> for NormalizedPath {
    fn from(path: Arc<Path>) -> Self {
        Self::new(path.as_ref())
    }
}

impl Serialize for NormalizedPath {
    fn serialize<S>(&self, serializer: S) -> Result<S::Ok, S::Error>
    where
        S: Serializer,
    {
        self.path.serialize(serializer)
    }
}

impl<'de> Deserialize<'de> for NormalizedPath {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: Deserializer<'de>,
    {
        PathBuf::deserialize(deserializer).map(Self::new)
    }
}

fn normalize_lexical(path: &Path) -> PathBuf {
    if path.as_os_str().is_empty() {
        return PathBuf::new();
    }
    let mut components = Vec::new();
    for component in path.components() {
        match component {
            Component::CurDir => {}
            Component::ParentDir => match components.last() {
                Some(Component::Normal(_)) => {
                    components.pop();
                }
                Some(Component::RootDir) => {}
                _ => components.push(component),
            },
            other => components.push(other),
        }
    }
    if components.is_empty() {
        PathBuf::from(".")
    } else {
        components.iter().collect()
    }
}

fn normalize_for_key(path: &Path) -> String {
    match std::env::consts::OS {
        "windows" => {
            let text = path.to_string_lossy();
            let stripped = if let Some(rest) = text.strip_prefix(r"\\?\") {
                if let Some(unc) = rest.strip_prefix("UNC\\") {
                    Cow::Owned(format!(r"\\{unc}"))
                } else {
                    Cow::Borrowed(rest)
                }
            } else {
                text
            };
            stripped.replace('\\', "/").to_ascii_lowercase()
        }
        "macos" => path.to_string_lossy().to_lowercase(),
        _ => path.to_string_lossy().into_owned(),
    }
}

const fn fnv1a_64(bytes: &[u8]) -> u64 {
    const OFFSET: u64 = 0xcbf2_9ce4_8422_2325;
    const PRIME: u64 = 0x0000_0100_0000_01b3;
    let mut hash = OFFSET;
    let mut i = 0;
    while i < bytes.len() {
        hash ^= bytes[i] as u64;
        hash = hash.wrapping_mul(PRIME);
        i += 1;
    }
    hash
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn normalizes_dot_and_dotdot_segments() {
        let a = NormalizedPath::new("/usr/./lib/../lib/crt1.o");
        let b = NormalizedPath::new("/usr/lib/crt1.o");
        assert_eq!(a, b);
        assert_eq!(a.key_hash(), b.key_hash());
        assert_eq!(a.as_path(), Path::new("/usr/lib/crt1.o"));
    }

    #[test]
    fn preserves_curdir_and_empty_distinction() {
        assert_eq!(NormalizedPath::empty().as_path(), Path::new(""));
        assert_eq!(NormalizedPath::new(".").as_path(), Path::new("."));
        assert_eq!(NormalizedPath::new("a/..").as_path(), Path::new("."));
    }

    #[test]
    fn push_suffix_preserves_existing_extensions() {
        let p = NormalizedPath::new("/out/app.exe").push_suffix(".layout");
        assert_eq!(p.as_path(), Path::new("/out/app.exe.layout"));
    }
}
