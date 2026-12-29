#![feature(rustc_private, default_field_values)]

extern crate rustc_errors;
extern crate rustc_hir;
extern crate rustc_middle;
extern crate rustc_span;

use rustc_errors::DiagDecorator;
use rustc_hir::def::Res;
use rustc_hir::{AmbigArg, Expr, ExprKind, LetStmt, Pat, Ty, TyKind};
use rustc_lint::{LateContext, LateLintPass, LintContext};
use rustc_middle::ty;
use rustc_span::symbol::Symbol;
use rustc_span::{FileName, RemapPathScopeComponents, Span};

dylint_linting::declare_late_lint! {
    /// ### What it does
    ///
    /// Bans explicit, aliased, and inferred `std::path::PathBuf` outside
    /// `NormalizedPath` and `reld-core`'s concrete OS platform adapters.
    pub BAN_STD_PATHBUF,
    Deny,
    "ban explicit, aliased, and inferred std::path::PathBuf outside NormalizedPath and OS adapters"
}

const PATHBUF_DEF_PATH: &[&str] = &["std", "path", "PathBuf"];

impl<'tcx> LateLintPass<'tcx> for BanStdPathbuf {
    fn check_ty(&mut self, cx: &LateContext<'tcx>, ty: &'tcx Ty<'tcx, AmbigArg>) {
        if is_allowlisted(cx, ty.span) {
            return;
        }
        if let TyKind::Path(qpath) = ty.kind {
            let res = cx.qpath_res(&qpath, ty.hir_id);
            if res_is_pathbuf(cx, res) {
                emit_lint(cx, ty.span);
            }
        }
    }

    fn check_local(&mut self, cx: &LateContext<'tcx>, local: &'tcx LetStmt<'tcx>) {
        if is_allowlisted(cx, local.span) {
            return;
        }
        if cx.enclosing_body.is_some() {
            let pat_ty = cx.typeck_results().pat_ty(local.pat);
            if ty_contains_pathbuf(cx, pat_ty) {
                emit_lint(cx, local.span);
            }
        }
    }

    fn check_pat(&mut self, cx: &LateContext<'tcx>, pat: &'tcx Pat<'tcx>) {
        if is_allowlisted(cx, pat.span) {
            return;
        }
        if cx.enclosing_body.is_some() {
            let pat_ty = cx.typeck_results().pat_ty(pat);
            if ty_contains_pathbuf(cx, pat_ty) {
                emit_lint(cx, pat.span);
            }
        }
    }

    fn check_expr(&mut self, cx: &LateContext<'tcx>, expr: &'tcx Expr<'tcx>) {
        if is_allowlisted(cx, expr.span) {
            return;
        }
        if let ExprKind::Path(qpath) = expr.kind {
            let res = cx.qpath_res(&qpath, expr.hir_id);
            if res_is_pathbuf_assoc(cx, res) {
                emit_lint(cx, expr.span);
                return;
            }
        }
        if matches!(expr.kind, ExprKind::Block(..) | ExprKind::DropTemps(..)) {
            return;
        }
        if cx.enclosing_body.is_some() {
            let expr_ty = cx.typeck_results().expr_ty(expr);
            if ty_contains_pathbuf(cx, expr_ty) {
                emit_lint(cx, expr.span);
            }
        }
    }
}

fn emit_lint(cx: &LateContext<'_>, span: Span) {
    cx.opt_span_lint(
        BAN_STD_PATHBUF,
        Some(span),
        DiagDecorator(|diag| {
            diag.primary_message(
                "use reld_layout_schema::NormalizedPath instead of std::path::PathBuf",
            );
        }),
    );
}

fn is_allowlisted(cx: &LateContext<'_>, span: Span) -> bool {
    if cx.sess().is_test_crate() {
        return true;
    }
    let callsite = span.source_callsite();
    let filename = match cx.sess().source_map().span_to_filename(callsite) {
        FileName::Real(real_filename) => real_filename
            .local_path()
            .map(|path| path.to_string_lossy().into_owned())
            .unwrap_or_else(|| {
                real_filename
                    .path(RemapPathScopeComponents::DIAGNOSTICS)
                    .to_string_lossy()
                    .into_owned()
            }),
        filename => filename
            .display(RemapPathScopeComponents::DIAGNOSTICS)
            .to_string(),
    };
    let normalized = filename.replace('\\', "/");
    is_exempt_source(&normalized)
}

fn is_exempt_source(normalized: &str) -> bool {
    if normalized.contains("/tests/")
        || normalized.starts_with("tests/")
        || normalized.contains("crates/reld-testkit/")
    {
        return true;
    }
    if normalized == "crates/reld-layout-schema/src/normalized_path.rs"
        || normalized.ends_with("/crates/reld-layout-schema/src/normalized_path.rs")
    {
        return true;
    }
    // Concrete OS platform adapters in reld-core/src/platforms/platform_<tree>*
    if let Some(idx) = normalized.find("crates/reld-core/src/platforms/platform_") {
        if idx == 0 || normalized.as_bytes()[idx - 1] == b'/' {
            return true;
        }
    }
    false
}

fn ty_contains_pathbuf<'tcx>(cx: &LateContext<'tcx>, ty: ty::Ty<'tcx>) -> bool {
    ty.walk().any(|arg| {
        arg.as_type().is_some_and(|inner| {
            matches!(
                inner.kind(),
                ty::TyKind::Adt(adt_def, _) if def_path_is_pathbuf(cx, adt_def.did())
            )
        })
    })
}

fn res_is_pathbuf(cx: &LateContext<'_>, res: Res) -> bool {
    match res {
        Res::Def(_, def_id) => def_path_is_pathbuf(cx, def_id),
        _ => false,
    }
}

fn res_is_pathbuf_assoc(cx: &LateContext<'_>, res: Res) -> bool {
    match res {
        Res::Def(_, def_id) => {
            let def_path = cx.get_def_path(def_id);
            def_path.len() >= PATHBUF_DEF_PATH.len()
                && def_path
                    .iter()
                    .take(PATHBUF_DEF_PATH.len())
                    .zip(PATHBUF_DEF_PATH.iter())
                    .all(|(actual, expected)| *actual == Symbol::intern(expected))
        }
        _ => false,
    }
}

fn def_path_is_pathbuf(cx: &LateContext<'_>, def_id: rustc_hir::def_id::DefId) -> bool {
    let def_path = cx.get_def_path(def_id);
    def_path.len() == PATHBUF_DEF_PATH.len()
        && def_path
            .iter()
            .zip(PATHBUF_DEF_PATH.iter())
            .all(|(actual, expected)| *actual == Symbol::intern(expected))
}
