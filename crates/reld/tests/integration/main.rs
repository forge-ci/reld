//! Consolidated integration test binary for `reld` (RUST-037).
//!
//! Combines the standard-harness integration suites (`acceptance_policy_tests`,
//! `bridge_route`, `color_diagnostics`, `external_runner`, and `nix_rpath`) into
//! a single integration test binary to eliminate redundant static links.

#[path = "../acceptance_policy.rs"]
mod acceptance_policy;
#[path = "../external_process.rs"]
mod external_process;

#[path = "../acceptance_policy_tests.rs"]
mod acceptance_policy_tests;
#[path = "../bridge_route.rs"]
mod bridge_route;
#[path = "../color_diagnostics.rs"]
mod color_diagnostics;
#[path = "../external_runner.rs"]
mod external_runner;
#[path = "../nix_rpath.rs"]
mod nix_rpath;
