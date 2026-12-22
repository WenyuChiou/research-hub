"""Read-only R1 -> R2 revision impact analyzer (`revision_impact.v1`).

Compares current workspace files against `.research/analysis_audit.json`
(`inputs_manifest` + `discovery`) and `.paper/{claims,figures}.yml` with
fixed-point transitive propagation through chained runs, figures, claims,
and supporting-information sentinels.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
from pathlib import Path
from typing import Any

from research_hub.context_cli import _is_linked_or_escaped, _load_yaml_checked

SCHEMA_VERSION = "revision_impact.v1"
_HASH_CHUNK_BYTES = 1024 * 1024
_SUPP_SENTINEL = "embedded-in-supporting-information"


def _stream_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(_HASH_CHUNK_BYTES)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _norm_rel(rel: str) -> str:
    norm = posixpath.normpath(rel.replace("\\", "/").strip())
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _safe_rel_path(root: Path, rel: str) -> Path | None:
    if not isinstance(rel, str) or not rel or "\x00" in rel:
        return None
    norm = _norm_rel(rel)
    if not norm or norm == "." or norm.startswith("/") or ".." in norm.split("/"):
        return None
    if ":" in norm.split("/", 1)[0]:
        return None
    p = root / norm
    if _is_linked_or_escaped(p, root):
        return None
    try:
        rp = p.resolve()
    except OSError:
        return None
    return rp if rp.is_relative_to(root) else None


def compute_revision_impact(project_root: Path, *, audit_path: Path | None = None) -> dict[str, Any]:
    """Return a deterministic read-only impact report (`revision_impact.v1`)."""
    root = project_root.expanduser().resolve()
    raw_audit = audit_path.expanduser() if audit_path is not None else (root / ".research" / "analysis_audit.json")

    errors: list[str] = []
    warnings: list[str] = []
    stale_inputs: set[str] = set()
    missing_inputs: set[str] = set()
    added_untracked_inputs: set[str] = set()
    recorded_paths: set[str] = set()
    audit_loaded = False

    if _is_linked_or_escaped(raw_audit, root):
        errors.append(f"analysis_audit path is linked or escapes project root: {raw_audit}")
    elif not raw_audit.is_file():
        errors.append(f"analysis_audit.json not found: {raw_audit}")
    else:
        try:
            audit_doc = json.loads(raw_audit.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            errors.append(f"unable to read analysis_audit.json: {exc}")
            audit_doc = None
        if isinstance(audit_doc, dict):
            audit_loaded = True
            for item in audit_doc.get("inputs_manifest", []) or []:
                if not isinstance(item, dict):
                    continue
                rel_raw = item.get("path")
                expected_sha = item.get("sha256")
                if not isinstance(rel_raw, str) or not isinstance(expected_sha, str):
                    continue
                rel = _norm_rel(rel_raw)
                recorded_paths.add(rel)
                target = _safe_rel_path(root, rel)
                if target is None or not target.is_file():
                    missing_inputs.add(rel)
                    stale_inputs.add(rel)
                    continue
                try:
                    actual_sha = _stream_sha256(target)
                except OSError as exc:
                    errors.append(f"unable to hash audited input {rel}: {exc}")
                    stale_inputs.add(rel)
                    continue
                if actual_sha != expected_sha.lower():
                    stale_inputs.add(rel)

            for rule in audit_doc.get("discovery", []) or []:
                if not isinstance(rule, dict):
                    continue
                base_rel = rule.get("root")
                pat = rule.get("pattern")
                if not isinstance(base_rel, str) or not isinstance(pat, str):
                    warnings.append(f"malformed discovery rule: {rule!r}")
                    continue
                if not pat or "\\" in pat or pat.startswith("/") or ".." in pat.split("/") or ":" in pat:
                    warnings.append(f"skipped unsafe discovery pattern: {pat!r}")
                    continue
                base_dir = root if _norm_rel(base_rel) == "." else _safe_rel_path(root, base_rel)
                if base_dir is None or not base_dir.is_dir():
                    continue
                try:
                    matches = sorted(base_dir.glob(pat))
                except (OSError, ValueError) as exc:
                    warnings.append(f"discovery glob failed for {base_rel!r}/{pat!r}: {exc}")
                    continue
                for match in matches:
                    if not match.is_file() or _is_linked_or_escaped(match, root):
                        continue
                    try:
                        rel_m = _norm_rel(match.resolve().relative_to(root).as_posix())
                    except (OSError, ValueError):
                        continue
                    if rel_m == ".research/analysis_audit.json":
                        continue
                    if rel_m not in recorded_paths:
                        added_untracked_inputs.add(rel_m)
        elif audit_doc is not None:
            errors.append("analysis_audit.json root must be a JSON object")

    # Load run manifests once (reporting corrupt files instead of silently skipping)
    run_records: list[tuple[str, str, set[str], set[str]]] = []
    runs_dir = root / ".research" / "runs"
    if runs_dir.is_dir() and not _is_linked_or_escaped(runs_dir, root):
        for rfile in sorted(runs_dir.glob("*.json")):
            if _is_linked_or_escaped(rfile, root):
                warnings.append(f"skipped linked run receipt: {rfile.name}")
                continue
            try:
                rdoc = json.loads(rfile.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                warnings.append(f"unreadable run receipt {rfile.name}: {exc}")
                continue
            if not isinstance(rdoc, dict):
                warnings.append(f"run receipt {rfile.name} root is not a JSON object")
                continue
            run_id = str(rdoc.get("run_id") or rfile.stem)
            rel_rfile = _norm_rel(f".research/runs/{rfile.name}")
            inputs = {
                _norm_rel(e["path"]) for e in (rdoc.get("inputs") or [])
                if isinstance(e, dict) and isinstance(e.get("path"), str)
            }
            outputs = {
                _norm_rel(e["path"]) for e in (rdoc.get("outputs") or [])
                if isinstance(e, dict) and isinstance(e.get("path"), str)
            }
            run_records.append((run_id, rel_rfile, inputs, outputs))

    # Fixed-point transitive propagation across chained runs:
    # if a run manifest changed OR any of its inputs/outputs is stale, mark the run
    # affected and propagate all of its outputs into stale_set for downstream runs/figures.
    stale_set = set(stale_inputs) | set(added_untracked_inputs)
    affected_runs: set[str] = set()
    changed = True
    while changed:
        changed = False
        for run_id, rel_rfile, inputs, outputs in run_records:
            if run_id in affected_runs:
                continue
            if (rel_rfile in stale_set) or bool(inputs & stale_set) or bool(outputs & stale_set):
                affected_runs.add(run_id)
                before_n = len(stale_set)
                stale_set.update(outputs)
                if len(stale_set) > before_n:
                    changed = True

    # Trace affected claims
    affected_claims: set[str] = set()
    claims_path = root / ".paper" / "claims.yml"
    if claims_path.is_file() and not _is_linked_or_escaped(claims_path, root):
        try:
            cdoc, cerr = _load_yaml_checked(claims_path)
        except Exception as exc:
            cdoc, cerr = None, str(exc)
        if cerr:
            warnings.append(f"unreadable .paper/claims.yml: {cerr}")
        elif isinstance(cdoc, dict):
            for c in cdoc.get("claims", []) or []:
                if not isinstance(c, dict):
                    continue
                cid = str(c.get("id") or "").strip()
                rids = {str(r) for r in (c.get("run_ids") or [])}
                if cid and (rids & affected_runs):
                    affected_claims.add(cid)

    # Trace affected figures (via supports_claims, source_data, generating_script, or file path)
    affected_figures: set[str] = set()
    unhashed_supp_sentinels: set[str] = set()
    figures_path = root / ".paper" / "figures.yml"
    if figures_path.is_file() and not _is_linked_or_escaped(figures_path, root):
        try:
            fdoc, ferr = _load_yaml_checked(figures_path)
        except Exception as exc:
            fdoc, ferr = None, str(exc)
        if ferr:
            warnings.append(f"unreadable .paper/figures.yml: {ferr}")
        elif isinstance(fdoc, dict):
            for fig in fdoc.get("figures", []) or []:
                if not isinstance(fig, dict):
                    continue
                fid = str(fig.get("id") or "").strip()
                if not fid:
                    continue
                fpath_raw = str(fig.get("file") or fig.get("path") or "").strip()
                fpath = _norm_rel(fpath_raw) if fpath_raw else ""
                if fpath_raw == _SUPP_SENTINEL:
                    supp_file = str(fig.get("supp_file") or "").strip()
                    doc_path = str(fig.get("document_path") or "").strip()
                    has_digest = bool(
                        (supp_file and str(fig.get("figure_sha256") or "").strip())
                        or (doc_path and str(fig.get("document_sha256") or "").strip())
                    )
                    if not has_digest:
                        unhashed_supp_sentinels.add(fid)
                sup = {str(x) for x in (fig.get("supports_claims") or [])}
                src_paths = {
                    _norm_rel(d["path"]) for d in (fig.get("source_data") or [])
                    if isinstance(d, dict) and isinstance(d.get("path"), str)
                }
                gen_spec = fig.get("generating_script")
                gen_path = _norm_rel(gen_spec["path"]) if (isinstance(gen_spec, dict) and isinstance(gen_spec.get("path"), str)) else ""
                if (sup & affected_claims) or (src_paths & stale_set) or (fpath and fpath in stale_set) or (gen_path and gen_path in stale_set):
                    affected_figures.add(fid)

    rebuttal_sync_actions: list[str] = []
    if affected_runs:
        rebuttal_sync_actions.append(f"Re-run check-analysis after verifying runs: {', '.join(sorted(affected_runs))}")
    if affected_figures:
        rebuttal_sync_actions.append(f"Regenerate/re-hash affected figures & captions: {', '.join(sorted(affected_figures))}")
    if affected_claims:
        rebuttal_sync_actions.append(f"Update claims.yml, manuscript anchors, and Response-to-Reviewers for: {', '.join(sorted(affected_claims))}")
    if unhashed_supp_sentinels:
        rebuttal_sync_actions.append(f"Attach verifiable supp_file + figure_sha256 for: {', '.join(sorted(unhashed_supp_sentinels))}")

    return {
        "schema_version": SCHEMA_VERSION,
        "ok": audit_loaded and not errors,
        "audit_loaded": audit_loaded,
        "errors": errors,
        "warnings": warnings,
        "stale_inputs": sorted(stale_inputs),
        "missing_inputs": sorted(missing_inputs),
        "added_untracked_inputs": sorted(added_untracked_inputs),
        "affected_runs": sorted(affected_runs),
        "affected_claims": sorted(affected_claims),
        "affected_figures": sorted(affected_figures),
        "unhashed_supp_sentinels": sorted(unhashed_supp_sentinels),
        "rebuttal_sync_actions": rebuttal_sync_actions,
    }


def context_revision_impact(args, cfg) -> int:
    """CLI handler for `research-hub context revision-impact`."""
    explicit = getattr(args, "project", None) or getattr(args, "vault", None)
    if explicit:
        root = Path(explicit)
    elif cfg is not None and getattr(cfg, "research_hub_dir", None):
        root = Path(cfg.research_hub_dir).parent
    else:
        root = Path(".")
    audit_arg = Path(args.audit) if getattr(args, "audit", None) else None
    report = compute_revision_impact(root, audit_path=audit_arg)
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        status = "OK" if report["ok"] else "ERROR"
        print(f"revision-impact ({report['schema_version']}): {status}, audit_loaded={report['audit_loaded']}")
        for err in report["errors"]:
            print(f"  ERROR: {err}")
        for warn in report["warnings"]:
            print(f"  WARN: {warn}")
        print(f"  stale_inputs: {report['stale_inputs'] or 'none'}")
        print(f"  added_untracked_inputs: {report['added_untracked_inputs'] or 'none'}")
        print(f"  affected_runs: {report['affected_runs'] or 'none'}")
        print(f"  affected_claims: {report['affected_claims'] or 'none'}")
        print(f"  affected_figures: {report['affected_figures'] or 'none'}")
        if report["unhashed_supp_sentinels"]:
            print(f"  WARN unhashed_supp_sentinels: {report['unhashed_supp_sentinels']}")
        for act in report["rebuttal_sync_actions"]:
            print(f"  next: {act}")
    return 0 if report["ok"] else 1
